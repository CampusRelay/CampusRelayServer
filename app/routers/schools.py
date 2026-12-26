
import re

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.dependencies import require_platform_admin
from app.database import get_db
from app.models import Classroom, DeviceBinding, Message, School
from app.schemas.schools import (
    SchoolCreate,
    SchoolResponse,
    SchoolUpdate,
)
from app.services.audit import record_audit

TEST_SCHOOL_CODE_RE = re.compile(r"TEST-[A-Za-z0-9]{8}")

router = APIRouter(
    prefix="/api/schools",
    tags=["Schools"],
    dependencies=[Depends(require_platform_admin)],
)


def normalize_school_data(data: dict) -> dict:
    """清理学校文本字段。"""
    for field in ("name", "code", "address", "contact", "phone"):
        if field in data:
            if data[field] is None:
                raise HTTPException(
                    status_code=422,
                    detail=f"{field} 不能为 null",
                )
            data[field] = data[field].strip()

    if "name" in data and not data["name"]:
        raise HTTPException(status_code=422, detail="学校名称不能为空")

    if "code" in data and not data["code"]:
        raise HTTPException(status_code=422, detail="学校代码不能为空")

    if "code" in data:
        code = data["code"]
        if code[:5].upper() == "TEST-":
            code = "TEST-" + code[5:]
            if TEST_SCHOOL_CODE_RE.fullmatch(code) is None:
                raise HTTPException(
                    status_code=422,
                    detail="测试学校注册码格式应为 TEST-xxxxxxxx（8位字母或数字）",
                )
            data["code"] = code

    return data


def ensure_unique_code(
    db: Session,
    code: str,
    exclude_id: int | None = None,
) -> None:
    statement = select(School.id).where(
        func.lower(School.code) == code.lower()
    )

    if exclude_id is not None:
        statement = statement.where(School.id != exclude_id)

    if db.scalar(statement) is not None:
        raise HTTPException(
            status_code=409,
            detail="该学校代码已经存在",
        )


@router.get("", response_model=list[SchoolResponse])
def list_schools(db: Session = Depends(get_db)):
    statement = select(School).order_by(School.id.desc())
    return db.scalars(statement).all()


@router.get("/{school_id}", response_model=SchoolResponse)
def get_school(school_id: int, db: Session = Depends(get_db)):
    school = db.get(School, school_id)

    if school is None:
        raise HTTPException(status_code=404, detail="学校不存在")

    return school


@router.post(
    "",
    response_model=SchoolResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_school(
    payload: SchoolCreate,
    admin=Depends(require_platform_admin),
    db: Session = Depends(get_db),
):
    data = normalize_school_data(payload.model_dump())

    ensure_unique_code(db, data["code"])

    school = School(**data)
    db.add(school)
    db.flush()
    record_audit(db, admin["user"], "学校", "创建", f"创建学校「{school.name}」（{school.code}）", school_id=school.id, school_name=school.name)

    try:
        db.commit()
        db.refresh(school)
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="学校代码已存在或数据冲突",
        )

    return school


@router.patch("/{school_id}", response_model=SchoolResponse)
def update_school(
    school_id: int,
    payload: SchoolUpdate,
    admin=Depends(require_platform_admin),
    db: Session = Depends(get_db),
):
    school = db.get(School, school_id)

    if school is None:
        raise HTTPException(status_code=404, detail="学校不存在")

    data = normalize_school_data(
        payload.model_dump(exclude_unset=True)
    )

    if "code" in data:
        ensure_unique_code(db, data["code"], exclude_id=school_id)

    for field, value in data.items():
        setattr(school, field, value)

    record_audit(db, admin["user"], "学校", "修改", f"修改学校「{school.name}」：{'、'.join(sorted(data.keys()))}", school_id=school.id, school_name=school.name)
    try:
        db.commit()
        db.refresh(school)
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="学校信息更新失败，可能存在重复代码",
        )

    return school


@router.delete("/{school_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_school(
    school_id: int,
    admin=Depends(require_platform_admin),
    db: Session = Depends(get_db),
):
    school = db.get(School, school_id)

    if school is None:
        raise HTTPException(status_code=404, detail="学校不存在")

    school_name, school_code = school.name, school.code

    active_classroom_id = db.scalar(
        select(Classroom.id)
        .where(
            Classroom.school_id == school.id,
            Classroom.status != "deleted",
        )
        .limit(1)
    )
    if active_classroom_id is not None:
        raise HTTPException(
            status_code=409,
            detail="该学校仍有未删除的班级，请先删除全部班级后再删除学校",
        )

    deleted_classrooms = db.scalars(
        select(Classroom.id).where(Classroom.school_id == school.id)
    ).all()
    if deleted_classrooms:
        # 班级是软删除，相关行仍会因 RESTRICT 外键阻止学校删除。
        # 管理员已删除全部班级后再删除学校，此处清理这些已删除班级的残留关联。
        db.execute(delete(Message).where(Message.classroom_id.in_(deleted_classrooms)))
        db.execute(delete(DeviceBinding).where(DeviceBinding.classroom_id.in_(deleted_classrooms)))
        db.execute(delete(Classroom).where(Classroom.id.in_(deleted_classrooms)))
        db.flush()

    db.delete(school)
    record_audit(db, admin["user"], "学校", "删除", f"删除学校「{school_name}」（{school_code}）", school_id=school_id, school_name=school_name)

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="该学校仍有关联数据，无法删除，请刷新后重试",
        )

    return Response(status_code=status.HTTP_204_NO_CONTENT)