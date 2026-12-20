from app.models import AuditLog, User


def record_audit(
    db,
    actor: User | None,
    category: str,
    action: str,
    detail: str,
    *,
    school_id: int | None = None,
    school_name: str | None = None,
    actor_name: str | None = None,
) -> AuditLog:
    name = actor_name or (actor.display_name if actor is not None else None) or (actor.username if actor is not None else None) or "系统"
    log = AuditLog(
        actor_user_id=actor.id if actor is not None else None,
        actor_name=name,
        school_id=school_id,
        school_name=school_name,
        category=category,
        action=action,
        detail=detail,
    )
    db.add(log)
    return log
