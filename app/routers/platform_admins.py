import re

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator

from app.password_policy import validate_password
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.dependencies import require_super_admin
from app.auth.security import hash_password
from app.database import get_db
from app.models import PlatformAdmin, User
from app.services.audit import record_audit

router = APIRouter(prefix="/platform/admins", tags=["Server Administrators"])


class ServerAdminCreate(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    display_name: str | None = Field(default=None, max_length=100)
    password: str | None = Field(default=None, min_length=6, max_length=256)

    @field_validator("password")
    @classmethod
    def check_password_policy(cls, value: str | None) -> str | None:
        return validate_password(value) if value is not None else None

    @field_validator("username")
    @classmethod
    def normalize_username(cls, value: str) -> str:
        value = value.strip().lower()
        if not re.fullmatch(r"[a-z0-9._-]{3,32}", value):
            raise ValueError("账号格式不正确")
        return value

    @field_validator("display_name")
    @classmethod
    def clean_display_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value or any(ord(char) < 32 for char in value):
            raise ValueError("显示名称不能为空或包含非法字符")
        return value


def _admin_payload(user: User, is_super_admin: bool) -> dict:
    return {
        "user_id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "status": user.status,
        "is_super_admin": is_super_admin,
        "created_at": user.created_at,
    }


@router.get("")
def list_platform_admins(
    _admin=Depends(require_super_admin),
    db: Session = Depends(get_db),
):
    rows = db.execute(
        select(PlatformAdmin, User)
        .join(User, User.id == PlatformAdmin.user_id)
        .where(PlatformAdmin.is_active.is_(True))
        .order_by(PlatformAdmin.is_super_admin.desc(), User.created_at, User.id)
    ).all()
    return {
        "status": "ok",
        "total": len(rows),
        "admins": [_admin_payload(user, admin.is_super_admin) for admin, user in rows],
    }


@router.post("", status_code=201)
def add_platform_admin(
    data: ServerAdminCreate,
    _admin=Depends(require_super_admin),
    db: Session = Depends(get_db),
):
    existing = db.scalar(select(User).where(func.lower(User.username) == data.username))
    try:
        if existing is not None:
            if existing.status != "active":
                raise HTTPException(status_code=409, detail="该账号已停用，请先启用账号")
            admin_row = db.get(PlatformAdmin, existing.id)
            if admin_row is not None and admin_row.is_active:
                raise HTTPException(status_code=409, detail="该账号已经是服务器管理员")
            if admin_row is None:
                admin_row = PlatformAdmin(
                    user_id=existing.id, is_active=True, is_super_admin=False
                )
                db.add(admin_row)
            else:
                admin_row.is_active = True
                admin_row.is_super_admin = False
            record_audit(db, _admin["user"], "服务器管理员", "添加", f"将已有账号「{existing.display_name}」（@{existing.username}）设为服务器管理员")
            db.commit()
            return {
                "status": "ok",
                "message": "现有账号已设为服务器管理员",
                "admin": _admin_payload(existing, False),
                "created": False,
            }

        if not data.display_name or not data.password:
            raise HTTPException(
                status_code=422,
                detail="新账号需要填写显示名称和至少 6 位、同时包含英文字母和数字的密码",
            )
        user = User(
            username=data.username,
            password_hash=hash_password(data.password),
            display_name=data.display_name,
            status="active",
        )
        db.add(user)
        db.flush()
        db.add(PlatformAdmin(user_id=user.id, is_active=True, is_super_admin=False))
        record_audit(db, _admin["user"], "服务器管理员", "添加", f"创建服务器管理员账号「{user.display_name}」（@{user.username}）")
        db.commit()
        db.refresh(user)
        return {
            "status": "ok",
            "message": "服务器管理员账号已创建",
            "admin": _admin_payload(user, False),
            "created": True,
        }
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="账号或管理员信息发生冲突")


@router.delete("/{user_id}")
def remove_platform_admin(
    user_id: int,
    current=Depends(require_super_admin),
    db: Session = Depends(get_db),
):
    admin_row = db.get(PlatformAdmin, user_id)
    if admin_row is None or not admin_row.is_active:
        raise HTTPException(status_code=404, detail="服务器管理员不存在")
    if admin_row.is_super_admin or user_id == current["user"].id:
        raise HTTPException(status_code=400, detail="不能移除最高管理员")
    target_user = db.get(User, user_id)
    admin_row.is_active = False
    admin_row.is_super_admin = False
    record_audit(db, current["user"], "服务器管理员", "移除", f"移除服务器管理员「{(target_user.display_name if target_user else None) or user_id}」")
    db.commit()
    return {"status": "ok", "user_id": user_id, "message": "服务器管理员身份已移除"}