from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_session, is_active_platform_admin
from app.database import get_db
from app.models import AuditLog, SchoolMembership

router = APIRouter(tags=["Audit Logs"])


@router.get("/api/audit-logs")
def list_audit_logs(
    query: str = Query(default="", max_length=100),
    category: str = Query(default="", max_length=30),
    limit: int = Query(default=150, ge=1, le=200),
    current=Depends(get_current_session),
    db: Session = Depends(get_db),
):
    user = current["user"]
    statement = select(AuditLog).order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(limit)
    if not is_active_platform_admin(db, user.id):
        school_id = current["session"].active_school_id
        if school_id is None:
            raise HTTPException(status_code=403, detail="请先选择学校")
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
        statement = statement.where(AuditLog.school_id == school_id)
    if category:
        statement = statement.where(AuditLog.category == category)
    keyword = query.strip()
    if keyword:
        pattern = f"%{keyword}%"
        statement = statement.where(or_(
            AuditLog.actor_name.ilike(pattern),
            AuditLog.action.ilike(pattern),
            AuditLog.detail.ilike(pattern),
            AuditLog.school_name.ilike(pattern),
        ))
    rows = list(db.scalars(statement).all())
    return {
        "status": "ok",
        "total": len(rows),
        "logs": [
            {
                "id": row.id,
                "actor_name": row.actor_name,
                "school_id": row.school_id,
                "school_name": row.school_name,
                "category": row.category,
                "action": row.action,
                "detail": row.detail,
                "created_at": row.created_at,
            }
            for row in rows
        ],
    }