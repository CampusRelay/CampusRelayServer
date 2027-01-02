from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_session, is_active_platform_admin
from app.database import get_db
from app.models import (
    Classroom,
    Device,
    DeviceBinding,
    DevicePolicy,
    DeviceTelemetry,
    School,
    SchoolMembership,
)
from app.schemas.devices import DeviceCreate, DeviceBind
from app.services.audit import record_audit
from app.websocket.manager import close_device, is_device_online, notify_device

router = APIRouter(tags=["School Devices"])


def get_school_admin(current, db):
    user = current["user"]
    school_id = current["session"].active_school_id

    if school_id is None:
        raise HTTPException(status_code=403, detail="请先选择学校")

    school = db.scalar(
        select(School.id).where(School.id == school_id, School.status == "active")
    )
    if school is None:
        raise HTTPException(status_code=403, detail="当前学校不可用")

    if is_active_platform_admin(db, user.id):
        return user, school_id

    membership = db.scalar(
        select(SchoolMembership).where(
            SchoolMembership.user_id == user.id,
            SchoolMembership.school_id == school_id,
            SchoolMembership.status == "active",
            SchoolMembership.role.in_(("owner", "admin")),
        )
    )
    if membership is None:
        raise HTTPException(status_code=403, detail="需要学校管理员权限")

    return user, school_id



def get_school_member(current, db):
    user = current["user"]
    school_id = current["session"].active_school_id

    if school_id is None:
        raise HTTPException(status_code=403, detail="请先选择学校")

    school = db.scalar(
        select(School.id).where(School.id == school_id, School.status == "active")
    )
    if school is None:
        raise HTTPException(status_code=403, detail="当前学校不可用")

    if is_active_platform_admin(db, user.id):
        return user, school_id

    membership = db.scalar(
        select(SchoolMembership.id).where(
            SchoolMembership.user_id == user.id,
            SchoolMembership.school_id == school_id,
            SchoolMembership.status == "active",
        )
    )
    if membership is None:
        raise HTTPException(status_code=403, detail="当前账号不属于此学校")

    return user, school_id


def get_school_classroom(db, classroom_id, school_id):
    classroom = db.scalar(
        select(Classroom).where(
            Classroom.id == classroom_id,
            Classroom.school_id == school_id,
            Classroom.status == "active",
        ).with_for_update()
    )
    if classroom is None:
        raise HTTPException(status_code=404, detail="班级不存在或已停用")
    return classroom


def school_device_binding_link(db, device_id, school_id):
    return db.scalar(
        select(DeviceBinding.id)
        .join(Classroom, Classroom.id == DeviceBinding.classroom_id)
        .where(
            DeviceBinding.device_id == device_id,
            Classroom.school_id == school_id,
        )
        .limit(1)
    )


def device_belongs_to_school(db, device, school_id) -> bool:
    if device.enrollment_school_id == school_id:
        return True
    return school_device_binding_link(db, device.id, school_id) is not None


def telemetry_to_dict(report) -> dict:
    return {
        "id": report.id,
        "device_id": report.device_id,
        "app_version": report.app_version,
        "os_version": report.os_version,
        "uptime_seconds": report.uptime_seconds,
        "ws_connected": report.ws_connected,
        "notifications_received": report.notifications_received,
        "notifications_failed": report.notifications_failed,
        "update_status": report.update_status,
        "pending_version": report.pending_version,
        "policy_revision": report.policy_revision,
        "reported_at": report.reported_at,
    }


def _latest_telemetry_map(db, device_ids) -> dict:
    if not device_ids:
        return {}
    ranked = (
        select(
            DeviceTelemetry.id.label("telemetry_id"),
            func.row_number()
            .over(
                partition_by=DeviceTelemetry.device_id,
                order_by=(DeviceTelemetry.reported_at.desc(), DeviceTelemetry.id.desc()),
            )
            .label("rank"),
        )
        .where(DeviceTelemetry.device_id.in_(device_ids))
        .subquery()
    )
    latest_ids = select(ranked.c.telemetry_id).where(ranked.c.rank == 1)
    rows = db.scalars(
        select(DeviceTelemetry).where(DeviceTelemetry.id.in_(latest_ids))
    ).all()
    return {report.device_id: telemetry_to_dict(report) for report in rows}


def _policy_map(db, device_ids) -> dict:
    if not device_ids:
        return {}
    rows = db.scalars(
        select(DevicePolicy).where(DevicePolicy.device_id.in_(device_ids))
    ).all()
    return {row.device_id: row for row in rows}


def _device_listing_item(device, classroom, binding, telemetry_map, policy_map) -> dict:
    policy = policy_map.get(device.id)
    return {
        "id": device.id,
        "serial_number": device.serial_number,
        "name": device.name,
        "device_type": device.device_type,
        "status": device.status,
        "online": is_device_online(device.id),
        "classroom_id": classroom.id if classroom is not None else None,
        "classroom_name": classroom.name if classroom is not None else None,
        "bound_at": binding.bound_at if binding is not None else None,
        "last_seen_at": device.last_seen_at,
        "client_type": device.client_type,
        "registration_source": device.registration_source,
        "auto_enrollment_token_id": device.auto_enrollment_token_id,
        "reported_name": device.reported_name,
        "claimed_at": device.claimed_at,
        "claimed_by_user_id": device.claimed_by_user_id,
        "pending_claim": device.registration_source == "auto" and binding is None,
        "latest_telemetry": telemetry_map.get(device.id),
        "policy": (policy.policy or {}) if policy is not None else {},
        "policy_revision": policy.revision if policy is not None else 0,
    }


@router.get("/school/devices")
def list_devices(
    current=Depends(get_current_session),
    db: Session = Depends(get_db),
):
    _, school_id = get_school_admin(current, db)

    rows = db.execute(
        select(Device, DeviceBinding, Classroom)
        .join(
            DeviceBinding,
            DeviceBinding.device_id == Device.id,
        )
        .join(
            Classroom,
            Classroom.id == DeviceBinding.classroom_id,
        )
        .where(
            Classroom.school_id == school_id,
            DeviceBinding.unbound_at.is_(None),
            Device.status != "deleted",
        )
        .order_by(Device.created_at.desc())
    ).all()

    # 解绑后的设备仍属于曾有绑定记录的学校；本校自动接入且从未绑定的设备也要出现。
    school_device_ids = (
        select(DeviceBinding.device_id)
        .join(Classroom, Classroom.id == DeviceBinding.classroom_id)
        .where(Classroom.school_id == school_id)
    )
    unbound_devices = db.scalars(
        select(Device)
        .where(
            or_(
                Device.id.in_(school_device_ids),
                (Device.enrollment_school_id == school_id)
                & (Device.registration_source == "auto"),
            ),
            Device.status != "deleted",
            ~Device.bindings.any(DeviceBinding.unbound_at.is_(None)),
        )
        .order_by(Device.created_at.desc())
    ).all()

    device_ids = [device.id for device, _, _ in rows] + [
        device.id for device in unbound_devices
    ]
    telemetry_map = _latest_telemetry_map(db, device_ids)
    policy_map = _policy_map(db, device_ids)

    devices = [
        _device_listing_item(device, classroom, binding, telemetry_map, policy_map)
        for device, binding, classroom in rows
    ]
    devices += [
        _device_listing_item(device, None, None, telemetry_map, policy_map)
        for device in unbound_devices
    ]

    return {"status": "ok", "total": len(devices), "devices": devices}


@router.post("/school/devices", status_code=201)
def register_device(
    data: DeviceCreate,
    current=Depends(get_current_session),
    db: Session = Depends(get_db),
):
    user, school_id = get_school_admin(current, db)

    classroom = get_school_classroom(db, data.classroom_id, school_id)
    school_name = db.scalar(select(School.name).where(School.id == school_id))

    occupied = db.scalar(
        select(DeviceBinding.id).where(
            DeviceBinding.classroom_id == data.classroom_id,
            DeviceBinding.unbound_at.is_(None),
        ).limit(1)
    )
    if occupied is not None:
        raise HTTPException(status_code=409, detail="该班级已被占用")

    existing = db.scalar(
        select(Device).where(Device.serial_number == data.serial_number)
    )
    if existing is not None:
        raise HTTPException(status_code=409, detail="设备序列号已存在")

    try:
        device = Device(
            serial_number=data.serial_number,
            name=data.name,
            device_type=data.device_type,
            status="active",
        )
        db.add(device)
        db.flush()

        db.add(
            DeviceBinding(
                device_id=device.id,
                classroom_id=data.classroom_id,
                bound_by_user_id=user.id,
            )
        )
        record_audit(db, user, "设备", "登记", f"登记设备「{device.name}」并绑定班级「{classroom.name}」", school_id=school_id, school_name=school_name)
        db.commit()
        db.refresh(device)

        return {
            "status": "ok",
            "device_id": device.id,
            "serial_number": device.serial_number,
            "classroom_id": data.classroom_id,
        }
    except IntegrityError as error:
        db.rollback()
        if "uq_device_one_active_classroom_binding" in str(error.orig):
            raise HTTPException(status_code=409, detail="该班级已被占用") from error
        raise HTTPException(status_code=409, detail="设备序列号已存在或绑定冲突") from error


@router.post("/school/devices/{device_id}/bind")
def bind_device(
    device_id: int,
    data: DeviceBind,
    current=Depends(get_current_session),
    db: Session = Depends(get_db),
):
    user, school_id = get_school_admin(current, db)

    classroom = get_school_classroom(db, data.classroom_id, school_id)
    school_name = db.scalar(select(School.name).where(School.id == school_id))

    device = db.scalar(
        select(Device).where(Device.id == device_id).with_for_update()
    )
    if device is None or device.status == "deleted":
        raise HTTPException(status_code=404, detail="设备不存在")
    if not device_belongs_to_school(db, device, school_id):
        raise HTTPException(status_code=404, detail="本校未找到该设备")

    active_binding = db.scalar(
        select(DeviceBinding).where(
            DeviceBinding.device_id == device_id,
            DeviceBinding.unbound_at.is_(None),
        )
    )
    if active_binding is not None:
        raise HTTPException(status_code=409, detail="设备已经绑定班级")

    occupied = db.scalar(
        select(DeviceBinding.id).where(
            DeviceBinding.classroom_id == data.classroom_id,
            DeviceBinding.unbound_at.is_(None),
        ).limit(1)
    )
    if occupied is not None:
        raise HTTPException(status_code=409, detail="该班级已被占用")

    db.add(
        DeviceBinding(
            device_id=device_id,
            classroom_id=data.classroom_id,
            bound_by_user_id=user.id,
        )
    )
    device.status = "active"
    device.claimed_at = datetime.now(timezone.utc)
    device.claimed_by_user_id = user.id
    record_audit(db, user, "设备", "绑定", f"将设备「{device.name}」绑定到班级「{classroom.name}」", school_id=school_id, school_name=school_name)

    try:
        db.commit()
    except IntegrityError as error:
        db.rollback()
        if "uq_device_one_active_classroom_binding" in str(error.orig):
            raise HTTPException(status_code=409, detail="该班级已被占用") from error
        raise HTTPException(status_code=409, detail="设备绑定冲突") from error

    notify_device(device_id, {"type": "configuration_changed"})
    return {"status": "ok", "device_id": device_id, "classroom_id": data.classroom_id}


@router.post("/school/devices/{device_id}/unbind")
def unbind_device(
    device_id: int,
    current=Depends(get_current_session),
    db: Session = Depends(get_db),
):
    user, school_id = get_school_admin(current, db)

    binding = db.scalar(
        select(DeviceBinding)
        .join(Classroom, Classroom.id == DeviceBinding.classroom_id)
        .where(
            DeviceBinding.device_id == device_id,
            DeviceBinding.unbound_at.is_(None),
            Classroom.school_id == school_id,
        )
        .with_for_update()
    )
    if binding is None:
        raise HTTPException(status_code=404, detail="本校未找到该设备的有效绑定")

    device_name = binding.device.name if binding.device else str(binding.device_id)
    classroom = db.get(Classroom, binding.classroom_id)
    school_name = db.scalar(select(School.name).where(School.id == school_id))
    binding.unbound_at = datetime.now(timezone.utc)
    record_audit(db, user, "设备", "解绑", f"解绑设备「{device_name}」与班级「{classroom.name if classroom else binding.classroom_id}」", school_id=school_id, school_name=school_name)
    db.commit()

    return {"status": "ok", "message": "设备已解除绑定"}

@router.delete("/school/devices/{device_id}")
def delete_device(
    device_id: int,
    current=Depends(get_current_session),
    db: Session = Depends(get_db),
):
    user, school_id = get_school_admin(current, db)
    device = db.get(Device, device_id)
    if device is None or device.status == "deleted":
        raise HTTPException(status_code=404, detail="设备不存在")
    school_link = school_device_binding_link(db, device_id, school_id)
    if school_link is None and device.enrollment_school_id != school_id:
        raise HTTPException(status_code=404, detail="本校未找到该设备")
    now = datetime.now(timezone.utc)
    bindings = db.scalars(
        select(DeviceBinding).where(
            DeviceBinding.device_id == device_id,
            DeviceBinding.unbound_at.is_(None),
        )
    ).all()
    for binding in bindings:
        binding.unbound_at = now
    device.status = "deleted"
    school_name = db.scalar(select(School.name).where(School.id == school_id))
    record_audit(db, user, "设备", "删除", f"删除设备「{device.name}」", school_id=school_id, school_name=school_name)
    db.commit()
    close_device(device_id, reason="设备已删除")
    return {"status": "ok", "message": "设备已删除"}
