from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.auth.dependencies import (
    SESSION_COOKIE_NAME,
    get_current_session,
    is_active_platform_admin,
    is_active_super_admin,
)
from app.auth.security import (
    PASSWORD_MIN_LENGTH,
    create_session_token,
    hash_password,
    hash_session_token,
    validate_password_strength,
    verify_password,
)
from app.database import get_db
from app.models import School, SchoolMembership, User, UserSession
from app.schemas.auth import ChangePasswordRequest, LoginRequest, SelectSchoolRequest
from app.services.audit import record_audit
from app.services.turnstile import verify_turnstile

router = APIRouter(prefix="/auth", tags=["Authentication"])

SESSION_HOURS = 14 * 24
SESSION_SECONDS = SESSION_HOURS * 60 * 60


def _active_schools(db: Session, user_id: int) -> list[dict]:
    rows = db.execute(
        select(SchoolMembership, School)
        .join(School, School.id == SchoolMembership.school_id)
        .where(
            SchoolMembership.user_id == user_id,
            SchoolMembership.status == "active",
            School.status == "active",
        )
        .order_by(School.id)
    ).all()

    return [
        {
            "school_id": school.id,
            "school_name": school.name,
            "school_code": school.code,
            "role": membership.role,
        }
        for membership, school in rows
    ]


@router.post("/login")
def login(
    payload: LoginRequest,
    response: Response,
    request: Request,
    db: Session = Depends(get_db),
):
    verify_turnstile(payload.turnstile_token)
    username = payload.username.strip().lower()
    user = db.scalar(select(User).where(User.username == username))

    if (
        user is None
        or user.status != "active"
        or not verify_password(payload.password, user.password_hash)
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid username or password",
        )

    is_platform_admin = is_active_platform_admin(db, user.id)
    is_super_admin = is_active_super_admin(db, user.id)

    schools = _active_schools(db, user.id)
    if not is_platform_admin and not schools:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No active school membership",
        )

    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(hours=SESSION_HOURS)
    token = create_session_token()

    db.add(
        UserSession(
            session_id=f"ses_{uuid4().hex}",
            user_id=user.id,
            token_hash=hash_session_token(token),
            created_at=now,
            expires_at=expires_at,
            active_school_id=schools[0]["school_id"] if schools else None,
        )
    )
    db.commit()

    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_SECONDS,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/",
    )

    return {
        "status": "ok",
        "message": "Login successful",
        "user": {
            "user_id": user.id,
            "username": user.username,
            "display_name": user.display_name,
        },
        "is_platform_admin": is_platform_admin,
        "is_super_admin": is_super_admin,
        "session_token": token,
        "expires_at": expires_at,
    }


@router.post("/password")
def change_password(
    payload: ChangePasswordRequest,
    current: dict = Depends(get_current_session),
    db: Session = Depends(get_db),
):
    """已登录用户修改自己的密码：验证原密码 → 校验强度 → 其他设备登录失效。"""
    user = current["user"]
    session = current["session"]

    if not verify_password(payload.current_password, user.password_hash):
        raise HTTPException(status_code=400, detail="原密码不正确")

    if payload.new_password == payload.current_password:
        raise HTTPException(status_code=400, detail="新密码不能和原密码相同")

    problem = validate_password_strength(payload.new_password, user.username)
    if problem is not None:
        raise HTTPException(status_code=400, detail=problem)

    revoked = 0
    try:
        user.password_hash = hash_password(payload.new_password)
        if payload.logout_other_sessions:
            result = db.execute(
                update(UserSession)
                .where(
                    UserSession.user_id == user.id,
                    UserSession.session_id != session.session_id,
                    UserSession.revoked_at.is_(None),
                )
                .values(revoked_at=datetime.now(timezone.utc))
            )
            revoked = getattr(result, "rowcount", 0) or 0
        record_audit(
            db,
            user,
            "账号",
            "修改密码",
            "修改自己的登录密码"
            + (f"，其他 {revoked} 个会话已失效" if revoked else "，其他设备登录已失效"),
        )
        db.commit()
    except HTTPException:
        db.rollback()
        raise

    return {
        "status": "ok",
        "message": (
            "密码已更新，其他设备上的登录已失效"
            if payload.logout_other_sessions
            else "密码已更新"
        ),
        "revoked_sessions": revoked,
        "min_length": PASSWORD_MIN_LENGTH,
    }

@router.get("/me")
def get_me(
    current: dict = Depends(get_current_session),
    db: Session = Depends(get_db),
):
    user = current["user"]
    session = current["session"]
    schools = _active_schools(db, user.id)
    is_platform_admin = is_active_platform_admin(db, user.id)
    is_super_admin = is_active_super_admin(db, user.id)

    active_school = next(
        (
            school for school in schools
            if school["school_id"] == session.active_school_id
        ),
        None,
    )
    # 平台管理员可以进入任意启用学校的学校视图，不要求学校成员关系。
    if active_school is None and is_platform_admin and session.active_school_id is not None:
        school = db.scalar(
            select(School).where(
                School.id == session.active_school_id,
                School.status == "active",
            )
        )
        if school is not None:
            active_school = {
                "school_id": school.id,
                "school_name": school.name,
                "school_code": school.code,
                "role": "platform_admin",
            }

    return {
        "status": "ok",
        "user": {
            "user_id": user.id,
            "username": user.username,
            "display_name": user.display_name,
        },
        "schools": schools,
        "active_school": active_school,
        "is_platform_admin": is_platform_admin,
        "is_super_admin": is_super_admin,
        "session": {"expires_at": session.expires_at},
    }


@router.post("/select-school")
def select_school(
    payload: SelectSchoolRequest,
    current: dict = Depends(get_current_session),
    db: Session = Depends(get_db),
):
    user = current["user"]
    session = current["session"]

    row = db.execute(
        select(SchoolMembership, School)
        .join(School, School.id == SchoolMembership.school_id)
        .where(
            SchoolMembership.user_id == user.id,
            SchoolMembership.school_id == payload.school_id,
            SchoolMembership.status == "active",
            School.status == "active",
        )
    ).first()

    if row is None:
        if is_active_platform_admin(db, user.id):
            school = db.scalar(
                select(School).where(
                    School.id == payload.school_id,
                    School.status == "active",
                )
            )
            if school is not None:
                session.active_school_id = school.id
                db.commit()
                return {
                    "status": "ok",
                    "active_school": {
                        "school_id": school.id,
                        "school_name": school.name,
                        "school_code": school.code,
                        "role": "platform_admin",
                    },
                }
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No active membership in this school",
        )

    membership, school = row
    session.active_school_id = school.id
    db.commit()

    return {
        "status": "ok",
        "active_school": {
            "school_id": school.id,
            "school_name": school.name,
            "school_code": school.code,
            "role": membership.role,
        },
    }


@router.post("/logout")
def logout(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
):
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        authorization = request.headers.get("Authorization", "")
        if authorization.lower().startswith("bearer "):
            token = authorization[7:].strip()
    if token:
        session = db.scalar(
            select(UserSession).where(
                UserSession.token_hash == hash_session_token(token)
            )
        )
        if session is not None and session.revoked_at is None:
            session.revoked_at = datetime.now(timezone.utc)
            db.commit()

    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )
    return {"status": "ok", "message": "Logged out"}