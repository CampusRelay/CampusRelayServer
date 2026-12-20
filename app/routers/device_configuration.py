import hashlib
import hmac
import os
import secrets
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Classroom, Device, DeviceBinding, School
from app.schemas.devices import DeviceClassConfigUpdate

router = APIRouter(tags=["Device Configuration"])


def _setup_token(school_id: int) -> str:
    secret = os.getenv("JOIN_CODE_PEPPER")
    if not secret:
        raise RuntimeError("JOIN_CODE_PEPPER 未配置")
    return hmac.new(secret.encode(), f"school-setup:{school_id}".encode(), hashlib.sha256).hexdigest()[:32]


def _authenticate_device(device_id: int, serial_number: str, db: Session) -> Device:
    device = db.scalar(
        select(Device).where(
            Device.id == device_id,
            Device.serial_number == serial_number,
            Device.status == "active",
        )
    )
    if device is None:
        raise HTTPException(status_code=401, detail="设备认证失败")
    return device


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
        return {"device_id": device_id, "configured": False, "school_id": None, "school_token": None, "school_name": None, "school_address": None, "classroom_id": None, "classroom_name": None, "bound_at": None}
    binding, classroom, school = row
    return {"device_id": device_id, "configured": True, "school_id": school.id, "school_token": _setup_token(school.id), "school_name": school.name, "school_address": school.address, "classroom_id": classroom.id, "classroom_name": classroom.name, "bound_at": binding.bound_at}


@router.get("/devices/schools")
def list_device_setup_schools(db: Session = Depends(get_db)):
    schools = db.scalars(
        select(School).where(School.status == "active").order_by(School.id)
    ).all()
    return {"schools": [{"setup_token": _setup_token(school.id), "name": school.name, "address": school.address} for school in schools]}


@router.post("/devices/provision", status_code=201)
def provision_device(db: Session = Depends(get_db)):
    serial = ""
    while not serial or db.scalar(select(Device.id).where(Device.serial_number == serial)) is not None:
        serial = "AUTO-" + secrets.token_urlsafe(18)
    device = Device(
        serial_number=serial,
        name="教室终端 " + serial[-6:],
        device_type="display",
        status="active",
    )
    db.add(device)
    db.commit()
    db.refresh(device)
    return {"device_id": device.id, "serial_number": device.serial_number, "name": device.name}


@router.get("/devices/{device_id}/configuration")
def get_device_configuration(
    device_id: int,
    serial_number: str = Query(min_length=1, max_length=100),
    db: Session = Depends(get_db),
):
    device = _authenticate_device(device_id, serial_number, db)
    return _configuration_response(device.id, db)


@router.put("/devices/{device_id}/configuration")
def update_device_configuration(
    device_id: int,
    data: DeviceClassConfigUpdate,
    serial_number: str = Query(min_length=1, max_length=100),
    db: Session = Depends(get_db),
):
    device = _authenticate_device(device_id, serial_number, db)
    schools = db.scalars(
        select(School).where(School.status == "active").with_for_update()
    ).all()
    matches = [school for school in schools if hmac.compare_digest(_setup_token(school.id), data.setup_token)]
    if len(matches) != 1:
        raise HTTPException(status_code=404, detail="学校选择已失效，请重新拉取学校列表")
    school = matches[0]
    password_ok = hmac.compare_digest(data.password, str(school.id)) or hmac.compare_digest(
        data.password.casefold(), school.code.casefold()
    )
    if not password_ok:
        raise HTTPException(status_code=401, detail="学校密码不正确")
    classroom = db.scalar(
        select(Classroom).where(
            Classroom.school_id == school.id,
            Classroom.status == "active",
            func.lower(Classroom.name) == data.class_name.lower(),
        ).with_for_update()
    )
    if classroom is None:
        classroom = Classroom(
            school_id=school.id,
            name=data.class_name,
            code="cls_" + secrets.token_urlsafe(12),
            status="active",
        )
        db.add(classroom)
        db.flush()
    occupied = db.scalar(
        select(DeviceBinding.id).where(
            DeviceBinding.classroom_id == classroom.id,
            DeviceBinding.unbound_at.is_(None),
            DeviceBinding.device_id != device.id,
        ).limit(1)
    )
    if occupied is not None:
        raise HTTPException(status_code=409, detail="该班级已被占用")

    binding = db.scalar(
        select(DeviceBinding).where(
            DeviceBinding.device_id == device.id,
            DeviceBinding.unbound_at.is_(None),
        ).with_for_update()
    )
    if binding is None or binding.classroom_id != classroom.id:
        if binding is not None:
            binding.unbound_at = datetime.now(timezone.utc)
            db.flush()
        db.add(DeviceBinding(device_id=device.id, classroom_id=classroom.id, bound_by_user_id=None))
    try:
        db.commit()
    except IntegrityError as error:
        db.rollback()
        if "uq_device_one_active_classroom_binding" in str(error.orig):
            raise HTTPException(status_code=409, detail="该班级已被占用") from error
        raise HTTPException(status_code=409, detail="保存班级配置时发生冲突，请重试") from error
    return _configuration_response(device.id, db)