from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_session
from app.database import get_db
from app.models import PlatformAdmin, School, SchoolMembership, User, UserSession
from app.routers.devices import get_school_admin
from app.services.audit import record_audit

router = APIRouter(prefix="/school/users", tags=["School Ordinary Users"])


class OrdinaryUserUpdate(BaseModel):
    display_name: str = Field(min_length=1, max_length=100)

    @field_validator("display_name")
    @classmethod
    def clean_display_name(cls, value: str) -> str:
        value = value.strip()
        if not value or any(ord(char) < 32 for char in value):
            raise ValueError("显示名称不能为空或包含非法字符")
        return value


def _ordinary_query(school_id: int):
    platform_admin_ids = select(PlatformAdmin.user_id).where(PlatformAdmin.is_active.is_(True))
    return (
        select(User, SchoolMembership)
        .join(SchoolMembership, SchoolMembership.user_id == User.id)
        .where(
            SchoolMembership.school_id == school_id,
            SchoolMembership.status == "active",
            SchoolMembership.role.not_in(("owner", "admin")),
            User.status != "deleted",
            User.id.not_in(platform_admin_ids),
        )
    )


def _get_ordinary(db: Session, school_id: int, user_id: int):
    row = db.execute(_ordinary_query(school_id).where(User.id == user_id)).first()
    if row is None:
        raise HTTPException(status_code=404, detail="未找到本校普通用户")
    return row


@router.get("")
def list_school_ordinary_users(
    query: str = Query(default="", max_length=100),
    current=Depends(get_current_session),
    db: Session = Depends(get_db),
):
    _, school_id = get_school_admin(current, db)
    statement = _ordinary_query(school_id).order_by(User.created_at.desc(), User.id.desc())
    keyword = query.strip()
    if keyword:
        pattern = f"%{keyword}%"
        statement = statement.where(or_(User.username.ilike(pattern), User.display_name.ilike(pattern)))
    rows = db.execute(statement).all()
    return {
        "status": "ok",
        "total": len(rows),
        "users": [
            {
                "id": user.id,
                "username": user.username,
                "display_name": user.display_name,
                "status": user.status,
                "membership_role": membership.role,
                "created_at": user.created_at,
            }
            for user, membership in rows
        ],
    }


@router.patch("/{user_id}/display-name")
def update_school_ordinary_user_display_name(
    user_id: int,
    data: OrdinaryUserUpdate,
    current=Depends(get_current_session),
    db: Session = Depends(get_db),
):
    admin_user, school_id = get_school_admin(current, db)
    user, _membership = _get_ordinary(db, school_id, user_id)
    old_name = user.display_name
    user.display_name = data.display_name
    school_name = db.scalar(select(School.name).where(School.id == school_id))
    record_audit(db, admin_user, "账号", "修改显示名称", f"将普通用户 @{user.username} 的显示名称「{old_name}」改为「{user.display_name}」", school_id=school_id, school_name=school_name)
    db.commit()
    return {"status": "ok", "user_id": user.id, "display_name": user.display_name}


@router.delete("/{user_id}")
def remove_school_ordinary_user(
    user_id: int,
    current=Depends(get_current_session),
    db: Session = Depends(get_db),
):
    admin_user, school_id = get_school_admin(current, db)
    user, membership = _get_ordinary(db, school_id, user_id)
    if user.id == admin_user.id:
        raise HTTPException(status_code=400, detail="不能删除当前登录的账号")
    now = datetime.now(timezone.utc)
    membership.status = "inactive"
    sessions = db.scalars(select(UserSession).where(UserSession.user_id == user.id, UserSession.revoked_at.is_(None))).all()
    for session in sessions:
        session.revoked_at = now
    school_name = db.scalar(select(School.name).where(School.id == school_id))
    record_audit(db, admin_user, "账号", "删除", f"从学校「{school_name or school_id}」删除普通用户「{user.display_name}」(@{user.username})", school_id=school_id, school_name=school_name)
    db.commit()
    return {"status": "ok", "message": "普通用户已从本校移除"}
