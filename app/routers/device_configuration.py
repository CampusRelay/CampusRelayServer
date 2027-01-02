import hashlib
import secrets
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_session
from app.auth.device import (
    authenticate_device_token,
    device_secret_from_authorization,
    hash_device_secret,
)
from app.database import get_db
from app.models import Classroom, Device, DeviceBinding, DeviceEnrollmentCode, School
from app.routers.devices import get_school_member
from app.schemas.devices import DeviceClassConfigUpdate, DeviceEnrollmentRequest
from app.services.audit import record_audit
from app.services.device_enrollment import (
    ENROLLMENT_CODE_TTL,
    check_enrollment_rate_limit,
    clear_enrollment_failures,
    generate_enrollment_code,
    hash_enrollment_code,
    record_enrollment_failure,
    utc_now,
)

router = APIRouter(tags=["Device Configuration"])


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _authenticate_device(device_id: int, request: Request, db: Session) -> Device:
    token = device_secret_from_authorization(request.headers.get("authorization"))
    return authenticate_device_token(device_id, token, db)


def _configuration_response(device_id: int, db: Session) -> dict:
    row = db.execute(
        select(DeviceBinding, Classroom, School)
        .join(Classroom, Classroom.id == DeviceBinding.classroom_id)
        .join(School, School.id == Classroom.school_id)
        .where(
            DeviceBinding.device_id == device_id,
            DeviceBinding.unbound_at.is_(None),
        )
    ).first()
    if row is None:
        return {
            "device_id": device_id,
            "configured": False,
            "school_id": None,
            "school_name": None,
            "school_address": None,
            "classroom_id": None,
            "classroom_name": None,
            "bound_at": None,
        }
    binding, classroom, school = row
    return {
        "device_id": device_id,
        "configured": True,
        "school_id": school.id,
        "school_name": school.name,
        "school_address": school.address,
        "classroom_id": classroom.id,
        "classroom_name": classroom.name,
        "bound_at": binding.bound_at,
    }


def _resolve_classroom(
    db: Session, school_id: int, class_name: str, exclude_device_id: int | None = None
) -> Classroom:
    classroom = db.scalar(
        select(Classroom).where(
            Classroom.school_id == school_id,
            Classroom.status == "active",
            Classroom.name.ilike(class_name),
        ).with_for_update()
    )
    if classroom is None:
        classroom = Classroom(
            school_id=school_id,
            name=class_name,
            code="cls_" + secrets.token_urlsafe(12),
            status="active",
        )
        db.add(classroom)
        db.flush()
    occupied_query = select(DeviceBinding.id).where(
        DeviceBinding.classroom_id == classroom.id,
        DeviceBinding.unbound_at.is_(None),
    )
    if exclude_device_id is not None:
        occupied_query = occupied_query.where(DeviceBinding.device_id != exclude_device_id)
    occupied = db.scalar(occupied_query.limit(1))
    if occupied is not None:
        raise HTTPException(status_code=409, detail="该班级已被占用")
    return classroom


def _bind_device(db: Session, device: Device, classroom: Classroom) -> None:
    binding = db.scalar(
        select(DeviceBinding).where(
            DeviceBinding.device_id == device.id,
            DeviceBinding.unbound_at.is_(None),
        ).with_for_update()
    )
    if binding is None or binding.classroom_id != classroom.id:
        if binding is not None:
            binding.unbound_at = utc_now()
            db.flush()
        db.add(DeviceBinding(device_id=device.id, classroom_id=classroom.id, bound_by_user_id=None))


def _invalid_enrollment(db: Session, key: str, now: datetime) -> HTTPException:
    record_enrollment_failure(db, key, now)
    db.commit()
    return HTTPException(status_code=400, detail="设备安装码无效或已过期")


@router.post("/school/devices/enrollment-codes")
def create_device_enrollment_code(
    current=Depends(get_current_session),
    db: Session = Depends(get_db),
):
    user, school_id = get_school_member(current, db)
    school_name = db.scalar(select(School.name).where(School.id == school_id))
    raw_code = generate_enrollment_code()
    row = DeviceEnrollmentCode(
        school_id=school_id,
        code_hash=hash_enrollment_code(raw_code),
        created_by_user_id=user.id,
        expires_at=utc_now() + ENROLLMENT_CODE_TTL,
    )
    db.add(row)
    record_audit(
        db,
        user,
        "设备",
        "生成安装码",
        "生成一次性设备安装码（15 分钟内有效）",
        school_id=school_id,
        school_name=school_name,
    )
    db.commit()
    db.refresh(row)
    return {
        "code": raw_code,
        "expires_at": row.expires_at,
        "school_id": school_id,
        "school_name": school_name,
    }


@router.post("/devices/provision", status_code=201)
def provision_device(
    data: DeviceEnrollmentRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    now = utc_now()
    key = check_enrollment_rate_limit(db, request, now)
    row = db.scalar(
        select(DeviceEnrollmentCode)
        .where(DeviceEnrollmentCode.code_hash == hash_enrollment_code(data.enrollment_code))
        .with_for_update()
    )
    if row is None or row.used_at is not None or _utc(row.expires_at) <= now:
        raise _invalid_enrollment(db, key, now)
    school = db.get(School, row.school_id)
    if school is None or school.status != "active":
        raise _invalid_enrollment(db, key, now)

    try:
        classroom = _resolve_classroom(db, school.id, data.class_name)
        serial = ""
        while not serial or db.scalar(select(Device.id).where(Device.serial_number == serial)) is not None:
            serial = "AUTO-" + secrets.token_urlsafe(18)
        secret = "crdev_" + secrets.token_urlsafe(32)
        device = Device(
            serial_number=serial,
            name="教室终端 " + serial[-6:],
            device_type="display",
            status="active",
            secret_hash=hash_device_secret(secret),
            enrollment_school_id=school.id,
            client_type=data.client_type or "campusrelay_client",
            registration_source="enrollment_code",
        )
        db.add(device)
        db.flush()
        _bind_device(db, device, classroom)
        row.used_at = now
        row.used_by_device_id = device.id
        row.used_ip_hash = hashlib.sha256((request.client.host if request.client else "unknown").encode("utf-8")).hexdigest()
        record_audit(
            db,
            None,
            "设备",
            "注册",
            f"设备「{device.name}」使用一次性安装码注册并绑定班级「{classroom.name}」",
            school_id=school.id,
            school_name=school.name,
            actor_name="设备安装码",
        )
        clear_enrollment_failures(db, key)
        db.commit()
    except IntegrityError as error:
        db.rollback()
        if "uq_device_one_active_classroom_binding" in str(error.orig):
            raise HTTPException(status_code=409, detail="该班级已被占用") from error
        raise HTTPException(status_code=409, detail="设备注册冲突，请重试") from error

    result = _configuration_response(device.id, db)
    result.update({
        "serial_number": device.serial_number,
        "name": device.name,
        "device_secret": secret,
        "client_type": device.client_type,
        "registration_source": device.registration_source,
    })
    return result


@router.get("/devices/{device_id}/configuration")
def get_device_configuration(device_id: int, request: Request, db: Session = Depends(get_db)):
    device = _authenticate_device(device_id, request, db)
    return _configuration_response(device.id, db)


@router.put("/devices/{device_id}/configuration")
def update_device_configuration(
    device_id: int,
    data: DeviceClassConfigUpdate,
    request: Request,
    db: Session = Depends(get_db),
):
    device = _authenticate_device(device_id, request, db)
    if device.registration_source == "auto":
        raise HTTPException(
            status_code=403,
            detail="自动接入设备只能由学校管理员在学校管理网页绑定班级，不能通过设备接口自行绑定或换班",
        )
    if device.enrollment_school_id is None:
        raise HTTPException(status_code=403, detail="设备尚未通过学校安装码授权，请重新使用设备安装码注册")
    school = db.get(School, device.enrollment_school_id)
    if school is None or school.status != "active":
        raise HTTPException(status_code=403, detail="设备所属学校不可用")
    classroom = _resolve_classroom(db, school.id, data.class_name, exclude_device_id=device.id)
    active_binding = db.scalar(
        select(DeviceBinding).where(
            DeviceBinding.device_id == device.id,
            DeviceBinding.unbound_at.is_(None),
        )
    )
    if active_binding is not None and active_binding.classroom_id == classroom.id:
        return _configuration_response(device.id, db)
    _bind_device(db, device, classroom)
    record_audit(
        db,
        None,
        "设备",
        "绑定",
        f"设备「{device.name}」使用设备密钥重新绑定班级「{classroom.name}」",
        school_id=school.id,
        school_name=school.name,
        actor_name="设备",
    )
    try:
        db.commit()
    except IntegrityError as error:
        db.rollback()
        if "uq_device_one_active_classroom_binding" in str(error.orig):
            raise HTTPException(status_code=409, detail="该班级已被占用") from error
        raise HTTPException(status_code=409, detail="保存班级配置时发生冲突，请重试") from error
    return _configuration_response(device.id, db)
