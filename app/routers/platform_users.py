from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.auth.dependencies import require_platform_admin
from app.database import get_db
from app.models import PlatformAdmin, School, SchoolMembership, User

router = APIRouter(prefix="/platform/users", tags=["Platform Users"])


class PlatformUserStatusUpdate(BaseModel):
    status: Literal["active", "inactive"]


@router.get("")
def list_platform_users(
    query: str = Query(default="", max_length=100),
    limit: int = Query(default=100, ge=1, le=200),
    _admin=Depends(require_platform_admin),
    db: Session = Depends(get_db),
):
    statement = select(User).order_by(User.created_at.desc(), User.id.desc()).limit(limit)
    keyword = query.strip()
    if keyword:
        pattern = f"%{keyword}%"
        statement = statement.where(
            or_(User.username.ilike(pattern), User.display_name.ilike(pattern))
        )
    users = list(db.scalars(statement).all())
    ids = [user.id for user in users]
    admin_ids = set(
        db.scalars(
            select(PlatformAdmin.user_id).where(PlatformAdmin.user_id.in_(ids))
        ).all()
    ) if ids else set()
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
    user.status = data.status
    db.commit()
    return {
        "status": "ok",
        "user_id": user.id,
        "user_status": user.status,
        "message": "账号已启用" if user.status == "active" else "账号已停用",
    }

