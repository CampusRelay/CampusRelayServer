from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_session
from app.database import get_db
from app.models import SchoolMembership, User
from app.routers.devices import get_school_admin

router = APIRouter(tags=["School Members"])


@router.get("/school/members")
def list_school_members(
    status: str = Query(default="active"),
    current=Depends(get_current_session),
    db: Session = Depends(get_db),
):
    _, school_id = get_school_admin(current, db)
    if status not in ("active", "inactive", "all"):
        raise HTTPException(status_code=422, detail="无效的成员状态筛选")
    query = (
        select(SchoolMembership, User)
        .join(User, User.id == SchoolMembership.user_id)
        .where(SchoolMembership.school_id == school_id)
        .order_by(SchoolMembership.joined_at.desc(), User.id.desc())
    )
    if status != "all":
        query = query.where(SchoolMembership.status == status)
    rows = db.execute(query).all()
    return {
        "status": "ok",
        "total": len(rows),
        "members": [
            {
                "user_id": membership.user_id,
                "username": user.username,
                "display_name": user.display_name,
                "role": membership.role,
                "status": membership.status,
                "joined_at": membership.joined_at,
            }
            for membership, user in rows
        ],
    }

