from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.auth.dependencies import is_active_super_admin, require_platform_admin
from app.database import get_db
from app.models import PlatformAdmin, School, SchoolMembership, User
from app.services.audit import record_audit

router = APIRouter(prefix="/platform/users", tags=["Platform Users"])


UserCategory = Literal["all", "server_admin", "school_admin", "ordinary"]


class PlatformUserStatusUpdate(BaseModel):
    status: Literal["active", "inactive"]


@router.get("")
def list_platform_users(
    query: str = Query(default="", max_length=100),
    category: UserCategory = Query(default="all"),
    limit: int = Query(default=100, ge=1, le=200),
    _admin=Depends(require_platform_admin),
    db: Session = Depends(get_db),
):
    statement = select(User).order_by(User.created_at.desc(), User.id.desc()).limit(limit)
    platform_admin_candidates = select(PlatformAdmin.user_id).where(PlatformAdmin.is_active.is_(True))
    school_admin_candidates = select(SchoolMembership.user_id).where(
        SchoolMembership.status == "active",
        SchoolMembership.role == "admin",
    )
    school_owner_candidates = select(SchoolMembership.user_id).where(
        SchoolMembership.status == "active",
        SchoolMembership.role == "owner",
    )
    if category == "server_admin":
        super_admin_candidates = select(PlatformAdmin.user_id).where(
            PlatformAdmin.is_active.is_(True),
            PlatformAdmin.is_super_admin.is_(True),
        )
        statement = statement.where(
            User.id.in_(platform_admin_candidates), User.id.not_in(super_admin_candidates)
        )
    elif category == "school_admin":
        statement = statement.where(
            User.id.in_(school_admin_candidates), User.id.not_in(platform_admin_candidates)
        )
    elif category == "ordinary":
        statement = statement.where(
            User.id.not_in(platform_admin_candidates),
            User.id.not_in(school_admin_candidates),
            User.id.not_in(school_owner_candidates),
        )
    keyword = query.strip()
    if keyword:
        pattern = f"%{keyword}%"
        statement = statement.where(
            or_(User.username.ilike(pattern), User.display_name.ilike(pattern))
        )
    users = list(db.scalars(statement).all())
    ids = [user.id for user in users]
    admin_rows = db.execute(
        select(PlatformAdmin.user_id, PlatformAdmin.is_super_admin).where(
            PlatformAdmin.user_id.in_(ids),
            PlatformAdmin.is_active.is_(True),
        )
    ).all() if ids else []
    admin_ids = {user_id for user_id, _is_super in admin_rows}
    super_admin_ids = {
        user_id for user_id, is_super in admin_rows if is_super
    }
    membership_rows = db.execute(
        select(SchoolMembership, School.name)
        .join(School, School.id == SchoolMembership.school_id)
        .where(SchoolMembership.user_id.in_(ids))
        .order_by(School.name, School.id)
    ).all() if ids else []
    memberships: dict[int, list[dict]] = {}
    for membership, school_name in membership_rows:
        memberships.setdefault(membership.user_id, []).append({
            "school_id": membership.school_id,
            "school_name": school_name,
            "role": membership.role,
            "status": membership.status,
        })
    return {
        "status": "ok",
        "total": len(users),
        "users": [
            {
                "id": user.id,
                "username": user.username,
                "display_name": user.display_name,
                "status": user.status,
                "is_platform_admin": user.id in admin_ids,
                "is_super_admin": user.id in super_admin_ids,
                "created_at": user.created_at,
                "memberships": memberships.get(user.id, []),
            }
            for user in users
        ],
    }


@router.patch("/{user_id}/status")
def update_platform_user_status(
    user_id: int,
    data: PlatformUserStatusUpdate,
    admin=Depends(require_platform_admin),
    db: Session = Depends(get_db),
):
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="账号不存在")
    if user.id == admin["user"].id:
        raise HTTPException(status_code=400, detail="不能停用当前登录的账号")
    target_admin = db.scalar(
        select(PlatformAdmin).where(
            PlatformAdmin.user_id == user.id,
            PlatformAdmin.is_active.is_(True),
        )
    )
    if target_admin is not None:
        if not is_active_super_admin(db, admin["user"].id):
            raise HTTPException(
                status_code=403, detail="只有最高管理员可以管理服务器管理员账号"
            )
        if target_admin.is_super_admin:
            raise HTTPException(status_code=400, detail="不能停用最高管理员账号")
    user.status = data.status
    record_audit(db, admin["user"], "账号", "启用" if user.status == "active" else "停用", f"{'启用' if user.status == 'active' else '停用'}账号「{user.display_name}」（@{user.username}）")
    db.commit()
    return {
        "status": "ok",
        "user_id": user.id,
        "user_status": user.status,
        "message": "账号已启用" if user.status == "active" else "账号已停用",
    }