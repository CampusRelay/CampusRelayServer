import secrets
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.dependencies import (
    get_current_session,
    is_active_platform_admin,
)
from app.database import get_db
from app.models import (
    Device,
    DeviceBinding,
    Message,
    MessageDelivery,
    Classroom,
    ClassroomMembership,
    School,
    SchoolMembership,
)
from app.schemas.classrooms import ClassroomCreate, ClassroomUpdate
from app.services.audit import record_audit
from app.websocket.manager import is_device_online

router = APIRouter(tags=["Classrooms"])


def get_school_context(current, db):
    session = current["session"]
    user = current["user"]
    school_id = session.active_school_id

    if school_id is None:
        raise HTTPException(status_code=403, detail="请先选择学校")

    school = db.get(School, school_id)
    if school is None or school.status != "active":
        raise HTTPException(status_code=403, detail="当前学校不可用")

    if is_active_platform_admin(db, user.id):
        return user, school

    membership = db.scalar(
        select(SchoolMembership).where(
            SchoolMembership.user_id == user.id,
            SchoolMembership.school_id == school_id,
            SchoolMembership.status == "active",
        )
    )
    if membership is None or membership.role not in ("owner", "admin", "teacher"):
        raise HTTPException(status_code=403, detail="无权在当前学校创建班级")

    return user, school


def create_classroom(db, school_id, class_name, teacher_user_id):
    classroom = Classroom(
        school_id=school_id,
        name=class_name,
        code="cls_" + secrets.token_urlsafe(12),
        status="active",
    )
    db.add(classroom)
    db.flush()

    db.add(
        ClassroomMembership(
            classroom_id=classroom.id,
            user_id=teacher_user_id,
            role="teacher",
            status="active",
        )
    )
    db.flush()
    return classroom


@router.post("/school/classrooms")
def create_school_classroom(
    data: ClassroomCreate,
    current=Depends(get_current_session),
    db: Session = Depends(get_db),
):
    user, school = get_school_admin_context(current, db)

    duplicate = db.scalar(
        select(Classroom).where(
            Classroom.school_id == school.id,
            Classroom.status != "deleted",
            func.lower(Classroom.name) == data.class_name.lower(),
        )
    )
    if duplicate is not None:
        raise HTTPException(status_code=409, detail="该学校已存在同名班级")

    try:
        classroom = create_classroom(db, school.id, data.class_name, user.id)
        record_audit(db, user, "班级", "创建", f"创建班级「{classroom.name}」", school_id=school.id, school_name=school.name)
        db.commit()
        db.refresh(classroom)
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="创建班级时发生数据冲突")

    return {
        "status": "ok",
        "classroom_id": classroom.id,
        "message": "班级已创建",
    }


def get_school_admin_context(current, db):
    user, school = get_school_context(current, db)

    if is_active_platform_admin(db, user.id):
        return user, school

    membership = db.scalar(
        select(SchoolMembership).where(
            SchoolMembership.user_id == user.id,
            SchoolMembership.school_id == school.id,
            SchoolMembership.status == "active",
            SchoolMembership.role.in_(("owner", "admin")),
        )
    )
    if membership is None:
        raise HTTPException(status_code=403, detail="需要学校管理员权限")

    return user, school


@router.get("/school/classrooms")
def list_school_classrooms(
    include_inactive: bool = False,
    current=Depends(get_current_session),
    db: Session = Depends(get_db),
):
    _user, school = get_school_context(current, db)

    query = select(Classroom).where(Classroom.school_id == school.id, Classroom.status != "deleted")
    if not include_inactive:
        query = query.where(Classroom.status == "active")

    rows = db.scalars(
        query.order_by(Classroom.created_at.desc(), Classroom.id.desc())
    ).all()
    classroom_ids = [row.id for row in rows]
    devices_by_classroom = {}
    if classroom_ids:
        bindings = db.execute(
            select(DeviceBinding.classroom_id, Device)
            .join(Device, Device.id == DeviceBinding.device_id)
            .where(
                DeviceBinding.classroom_id.in_(classroom_ids),
                DeviceBinding.unbound_at.is_(None),
                Device.status != "deleted",
            )
        ).all()
        devices_by_classroom = {classroom_id: device for classroom_id, device in bindings}

    return {
        "status": "ok",
        "total": len(rows),
        "classrooms": [
            {
                "id": row.id,
                "name": row.name,
                "code": row.code,
                "grade": row.grade,
                "status": row.status,
                "device_status": ("unbound" if row.id not in devices_by_classroom else ("online" if is_device_online(devices_by_classroom[row.id].id) else "offline")),
                "device_name": devices_by_classroom[row.id].name if row.id in devices_by_classroom else None,
                "created_at": row.created_at,
            }
            for row in rows
        ],
    }


@router.patch("/school/classrooms/{classroom_id}")
def update_school_classroom(
    classroom_id: int,
    data: ClassroomUpdate,
    current=Depends(get_current_session),
    db: Session = Depends(get_db),
):
    user, school = get_school_admin_context(current, db)

    classroom = db.scalar(
        select(Classroom)
        .where(
            Classroom.id == classroom_id,
            Classroom.school_id == school.id,
            Classroom.status == "active",
        )
        .with_for_update()
    )
    if classroom is None:
        raise HTTPException(status_code=404, detail="班级不存在")

    changes = data.model_fields_set
    if not changes:
        raise HTTPException(status_code=422, detail="没有提供需要修改的内容")

    if "name" in changes and data.name is not None:
        duplicate = db.scalar(
            select(Classroom).where(
                Classroom.school_id == school.id,
                Classroom.id != classroom.id,
                Classroom.status == "active",
                func.lower(Classroom.name) == data.name.lower(),
            )
        )
        if duplicate:
            raise HTTPException(status_code=409, detail="班级名称已存在")
        classroom.name = data.name

    if "grade" in changes:
        classroom.grade = data.grade

    record_audit(db, user, "班级", "修改", f"修改班级「{classroom.name}」：{'、'.join(sorted(changes))}", school_id=school.id, school_name=school.name)
    db.commit()
    db.refresh(classroom)

    return {
        "status": "ok",
        "classroom": {
            "id": classroom.id,
            "name": classroom.name,
            "code": classroom.code,
            "grade": classroom.grade,
            "status": classroom.status,
        },
    }


@router.post("/school/classrooms/{classroom_id}/delete")
def delete_school_classroom(
    classroom_id: int,
    current=Depends(get_current_session),
    db: Session = Depends(get_db),
):
    user, school = get_school_admin_context(current, db)

    classroom = db.scalar(
        select(Classroom)
        .where(
            Classroom.id == classroom_id,
            Classroom.school_id == school.id,
            Classroom.status.in_(("active", "inactive")),
        )
        .with_for_update()
    )
    if classroom is None:
        raise HTTPException(status_code=404, detail="班级不存在")

    now = datetime.now(timezone.utc)
    bindings = db.scalars(
        select(DeviceBinding)
        .where(DeviceBinding.classroom_id == classroom.id, DeviceBinding.unbound_at.is_(None))
        .with_for_update()
    ).all()
    for binding in bindings:
        binding.unbound_at = now

    deliveries = db.scalars(
        select(MessageDelivery)
        .join(Message, Message.id == MessageDelivery.message_id)
        .where(
            Message.classroom_id == classroom.id,
            MessageDelivery.status.in_(("pending", "delivered")),
        )
        .with_for_update()
    ).all()
    for delivery in deliveries:
        delivery.status = "expired"

    classroom.status = "deleted"
    record_audit(db, user, "班级", "删除", f"删除班级「{classroom.name}」，解绑 {len(bindings)} 台设备", school_id=school.id, school_name=school.name)
    db.commit()
    return {
        "status": "ok",
        "message": "班级已删除；已绑定的设备将保持在线但不再接收消息，重新提交班级信息后可恢复接收",
        "unbound_devices": len(bindings),
    }


@router.delete("/school/classrooms/{classroom_id}")
def deactivate_school_classroom(
    classroom_id: int,
    current=Depends(get_current_session),
    db: Session = Depends(get_db),
):
    user, school = get_school_admin_context(current, db)

    classroom = db.scalar(
        select(Classroom)
        .where(
            Classroom.id == classroom_id,
            Classroom.school_id == school.id,
            Classroom.status == "active",
        )
        .with_for_update()
    )
    if classroom is None:
        raise HTTPException(status_code=404, detail="班级不存在")

    classroom.status = "inactive"
    record_audit(db, user, "班级", "停用", f"停用班级「{classroom.name}」", school_id=school.id, school_name=school.name)
    db.commit()

    return {"status": "ok", "message": "班级已停用"}