import re
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from app.password_policy import validate_password
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.dependencies import require_platform_admin
from app.auth.security import hash_password
from app.database import get_db
from app.models import School, SchoolMembership, User, UserSession
from app.services.audit import record_audit

router = APIRouter(prefix="/platform/school-admins", tags=["School Administrators"])
ADMIN_ROLES = ("owner", "admin")


def _normalize_username(value: str) -> str:
    value = value.strip().lower()
    if not re.fullmatch(r"[a-z0-9._-]{3,32}", value):
        raise ValueError("账号格式不正确")
    return value


class SchoolAdminCreate(BaseModel):
    school_id: int = Field(gt=0)
    username: str = Field(min_length=3, max_length=32)
    display_name: str | None = Field(default=None, max_length=100)
    password: str | None = Field(default=None, min_length=6, max_length=256)

    @field_validator("password")
    @classmethod
    def check_password_policy(cls, value: str | None) -> str | None:
        return validate_password(value) if value is not None else None

    @field_validator("username")
    @classmethod
    def clean_username(cls, value: str) -> str:
        return _normalize_username(value)

    @field_validator("display_name")
    @classmethod
    def clean_display_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value or any(ord(char) < 32 for char in value):
            raise ValueError("显示名称不能为空或包含非法字符")
        return value


class SchoolAdminUpdate(BaseModel):
    username: str | None = Field(default=None, min_length=3, max_length=32)
    display_name: str | None = Field(default=None, max_length=100)
    password: str | None = Field(default=None, min_length=6, max_length=256)

    @field_validator("password")
    @classmethod
    def check_password_policy(cls, value: str | None) -> str | None:
        return validate_password(value) if value is not None else None

    @field_validator("username")
    @classmethod
    def clean_username(cls, value: str | None) -> str | None:
        return _normalize_username(value) if value is not None else None

    @field_validator("display_name")
    @classmethod
    def clean_display_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value or any(ord(char) < 32 for char in value):
            raise ValueError("显示名称不能为空或包含非法字符")
        return value


def _serialize_admin(membership: SchoolMembership, user: User, school: School) -> dict:
    return {
        "membership_id": membership.id,
        "user_id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "user_status": user.status,
        "school_id": school.id,
        "school_name": school.name,
        "school_code": school.code,
        "school_status": school.status,
        "role": membership.role,
        "joined_at": membership.joined_at,
    }


@router.get("")
def list_school_admins(
    query: str = Query(default="", max_length=100),
    school_id: int | None = Query(default=None, gt=0),
    _admin=Depends(require_platform_admin),
    db: Session = Depends(get_db),
):
    statement = (
        select(SchoolMembership, User, School)
        .join(User, User.id == SchoolMembership.user_id)
        .join(School, School.id == SchoolMembership.school_id)
        .where(SchoolMembership.role.in_(ADMIN_ROLES), SchoolMembership.status == "active")
    )
    if school_id is not None:
        statement = statement.where(SchoolMembership.school_id == school_id)
    keyword = query.strip()
    if keyword:
        pattern = f"%{keyword}%"
        statement = statement.where(
            or_(
                User.username.ilike(pattern),
                User.display_name.ilike(pattern),
                School.name.ilike(pattern),
                School.code.ilike(pattern),
            )
        )
    rows = db.execute(
        statement.order_by(School.id, User.created_at, User.id)
    ).all()
    return {
        "status": "ok",
        "total": len(rows),
        "admins": [_serialize_admin(membership, user, school) for membership, user, school in rows],
    }


@router.post("", status_code=201)
def add_school_admin(
    data: SchoolAdminCreate,
    admin=Depends(require_platform_admin),
    db: Session = Depends(get_db),
):
    school = db.get(School, data.school_id)
    if school is None:
        raise HTTPException(status_code=404, detail="学校不存在")
    if school.status != "active":
        raise HTTPException(status_code=409, detail="该学校已停用，不能添加学校管理员")

    existing = db.scalar(select(User).where(func.lower(User.username) == data.username))
    try:
        if existing is not None:
            if existing.status != "active":
                raise HTTPException(status_code=409, detail="该账号已停用，请先启用账号")
            membership = db.scalar(
                select(SchoolMembership).where(
                    SchoolMembership.user_id == existing.id,
                    SchoolMembership.school_id == school.id,
                )
            )
            if membership is not None and membership.status == "active" and membership.role in ADMIN_ROLES:
                raise HTTPException(status_code=409, detail="该账号已经是这所学校的学校管理员")
            if membership is None:
                membership = SchoolMembership(
                    user_id=existing.id,
                    school_id=school.id,
                    role="admin",
                    status="active",
                )
                db.add(membership)
            else:
                if membership.role not in ADMIN_ROLES:
                    membership.role = "admin"
                membership.status = "active"
            record_audit(db, admin["user"], "学校管理员", "添加", f"将已有账号「{existing.display_name}」（@{existing.username}）设为学校管理员", school_id=school.id, school_name=school.name)
            db.commit()
            db.refresh(membership)
            return {
                "status": "ok",
                "message": "已有账号已设为该校的学校管理员",
                "admin": _serialize_admin(membership, existing, school),
                "created": False,
            }

        if not data.display_name or not data.password:
            raise HTTPException(status_code=422, detail="新账号需要填写显示名称和至少 6 位、同时包含英文字母和数字的密码")
        user = User(
            username=data.username,
            password_hash=hash_password(data.password),
            display_name=data.display_name,
            status="active",
        )
        db.add(user)
        db.flush()
        membership = SchoolMembership(
            user_id=user.id,
            school_id=school.id,
            role="admin",
            status="active",
        )
        db.add(membership)
        record_audit(db, admin["user"], "学校管理员", "添加", f"创建学校管理员账号「{user.display_name}」（@{user.username}）", school_id=school.id, school_name=school.name)
        db.commit()
        db.refresh(membership)
        db.refresh(user)
        return {
            "status": "ok",
            "message": "学校管理员账号已创建",
            "admin": _serialize_admin(membership, user, school),
            "created": True,
        }
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="账号或学校管理员信息发生冲突")


@router.patch("/{membership_id}")
def update_school_admin(
    membership_id: int,
    data: SchoolAdminUpdate,
    admin=Depends(require_platform_admin),
    db: Session = Depends(get_db),
):
    row = db.execute(
        select(SchoolMembership, User, School)
        .join(User, User.id == SchoolMembership.user_id)
        .join(School, School.id == SchoolMembership.school_id)
        .where(
            SchoolMembership.id == membership_id,
            SchoolMembership.role.in_(ADMIN_ROLES),
            SchoolMembership.status == "active",
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail="学校管理员不存在")
    membership, user, school = row
    changes = data.model_fields_set
    if not changes:
        raise HTTPException(status_code=422, detail="没有提供需要修改的内容")

    try:
        if "username" in changes and data.username is not None:
            conflict = db.scalar(
                select(User.id).where(func.lower(User.username) == data.username, User.id != user.id)
            )
            if conflict is not None:
                raise HTTPException(status_code=409, detail="该登录账号已经被使用")
            user.username = data.username
        if "display_name" in changes and data.display_name is not None:
            user.display_name = data.display_name
        if "password" in changes and data.password is not None:
            user.password_hash = hash_password(data.password)
            db.execute(
                update(UserSession)
                .where(UserSession.user_id == user.id, UserSession.revoked_at.is_(None))
                .values(revoked_at=datetime.now(timezone.utc))
            )
        record_audit(db, admin["user"], "学校管理员", "修改", f"修改学校管理员「{user.display_name}」（@{user.username}）：{'、'.join(sorted(changes))}", school_id=school.id, school_name=school.name)
        db.commit()
        db.refresh(user)
        return {
            "status": "ok",
            "message": "学校管理员信息已更新" + ("，原登录会话已失效" if data.password is not None else ""),
            "admin": _serialize_admin(membership, user, school),
        }
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="账号信息发生冲突")


@router.delete("/{membership_id}")
def remove_school_admin(
    membership_id: int,
    admin=Depends(require_platform_admin),
    db: Session = Depends(get_db),
):
    membership = db.scalar(
        select(SchoolMembership)
        .where(
            SchoolMembership.id == membership_id,
            SchoolMembership.role.in_(ADMIN_ROLES),
            SchoolMembership.status == "active",
        )
        .with_for_update()
    )
    if membership is None:
        raise HTTPException(status_code=404, detail="学校管理员不存在")

    remaining = db.scalar(
        select(func.count())
        .select_from(SchoolMembership)
        .join(User, User.id == SchoolMembership.user_id)
        .where(
            SchoolMembership.school_id == membership.school_id,
            SchoolMembership.id != membership.id,
            SchoolMembership.role.in_(ADMIN_ROLES),
            SchoolMembership.status == "active",
            User.status == "active",
        )
    ) or 0
    if remaining == 0:
        raise HTTPException(status_code=400, detail="每所学校至少需要保留一名学校管理员")

    target_user = db.get(User, membership.user_id)
    target_school = db.get(School, membership.school_id)
    detail_name = target_user.display_name if target_user else str(membership.user_id)
    db.delete(membership)
    record_audit(db, admin["user"], "学校管理员", "移除", f"移除学校管理员「{detail_name}」", school_id=membership.school_id, school_name=target_school.name if target_school else None)
    db.commit()
    return {"status": "ok", "message": "已删除学校管理员身份，账号本身仍然保留"}