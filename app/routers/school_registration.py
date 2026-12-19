import secrets
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.dependencies import require_platform_admin
from app.auth.security import hash_password
from app.database import get_db
from app.models import (
    School,
    SchoolMembership,
    SchoolRegistrationRequest,
    TeacherRegistrationRequest,
    User,
)
from app.schemas.school_registration import (
    SchoolRegistrationCreate,
    SchoolRegistrationReject,
)
from app.services.turnstile import verify_turnstile

router = APIRouter(tags=["School Registration"])

SCHOOL_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def utc_now():
    return datetime.now(timezone.utc)


def generate_school_code(db: Session) -> str:
    for _attempt in range(20):
        code = "SCH-" + "".join(
            secrets.choice(SCHOOL_CODE_ALPHABET) for _ in range(8)
        )
        exists = db.scalar(
            select(School.id).where(func.lower(School.code) == code.lower())
        )
        if exists is None:
            return code
    raise HTTPException(status_code=500, detail="无法生成学校注册码，请稍后重试")


def serialize_request(
    row: SchoolRegistrationRequest,
    school: School | None = None,
) -> dict:
    return {
        "request_id": row.request_id,
        "school_name": row.school_name,
        "address": row.address,
        "contact": row.contact,
        "phone": row.phone,
        "username": row.username,
        "display_name": row.display_name,
        "status": row.status,
        "created_at": row.created_at,
        "reviewed_at": row.reviewed_at,
        "reviewed_by_user_id": row.reviewed_by_user_id,
        "review_note": row.review_note,
        "user_id": row.user_id,
        "school_id": row.school_id,
        "school_code": school.code if school is not None else None,
    }


@router.post("/auth/school-register", status_code=202)
def register_school(
    data: SchoolRegistrationCreate,
    request: Request,
    db: Session = Depends(get_db),
):
    verify_turnstile(data.turnstile_token)
    try:
        existing_user = db.scalar(
            select(User).where(func.lower(User.username) == data.username)
        )
        if existing_user is not None:
            raise HTTPException(status_code=409, detail="该登录账号已经被使用")
        pending = db.scalar(
            select(SchoolRegistrationRequest).where(
                func.lower(SchoolRegistrationRequest.username) == data.username,
                SchoolRegistrationRequest.status == "pending",
            )
        )
        if pending is not None:
            raise HTTPException(status_code=409, detail="该账号已有待审核的学校注册申请")

        teacher_pending = db.scalar(
            select(TeacherRegistrationRequest.request_id).where(
                func.lower(TeacherRegistrationRequest.username) == data.username,
                TeacherRegistrationRequest.status == "pending",
            )
        )
        if teacher_pending is not None:
            raise HTTPException(status_code=409, detail="该账号已有待审核的注册申请")

        row = SchoolRegistrationRequest(
            request_id="srq_" + secrets.token_urlsafe(24),
            school_name=data.school_name,
            address=data.address,
            contact=data.contact,
            phone=data.phone,
            username=data.username,
            display_name=data.display_name,
            password_hash=hash_password(data.password),
            status="pending",
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return {
            "status": "pending",
            "request_id": row.request_id,
            "school_name": row.school_name,
            "message": "学校注册申请已提交，等待服务器管理员审核",
        }
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="学校注册申请发生冲突，请重试")


@router.get("/auth/school-registration-status/{request_id}")
def get_school_registration_status(
    request_id: str,
    db: Session = Depends(get_db),
):
    row = db.scalar(
        select(SchoolRegistrationRequest).where(
            SchoolRegistrationRequest.request_id == request_id
        )
    )
    if row is None:
        raise HTTPException(status_code=404, detail="学校注册申请不存在")
    school = db.get(School, row.school_id) if row.school_id is not None else None
    return serialize_request(row, school)


@router.get("/platform/school-registration-requests")
def list_school_registration_requests(
    status: str = Query(default="pending"),
    limit: int = Query(default=100, ge=1, le=200),
    _admin=Depends(require_platform_admin),
    db: Session = Depends(get_db),
):
    if status not in ("pending", "approved", "rejected", "all"):
        raise HTTPException(status_code=422, detail="无效的申请状态")
    statement = (
        select(SchoolRegistrationRequest, School)
        .outerjoin(School, School.id == SchoolRegistrationRequest.school_id)
    )
    if status != "all":
        statement = statement.where(SchoolRegistrationRequest.status == status)
    rows = db.execute(
        statement.order_by(SchoolRegistrationRequest.created_at.desc()).limit(limit)
    ).all()
    return {
        "status": "ok",
        "total": len(rows),
        "requests": [serialize_request(row, school) for row, school in rows],
    }


@router.post("/platform/school-registration-requests/{request_id}/approve")
def approve_school_registration_request(
    request_id: str,
    admin=Depends(require_platform_admin),
    db: Session = Depends(get_db),
):
    try:
        row = db.scalar(
            select(SchoolRegistrationRequest)
            .where(SchoolRegistrationRequest.request_id == request_id)
            .with_for_update()
        )
        if row is None:
            raise HTTPException(status_code=404, detail="学校注册申请不存在")
        if row.status != "pending":
            raise HTTPException(status_code=409, detail="该申请已经处理")
        if not row.password_hash:
            raise HTTPException(status_code=409, detail="申请缺少有效的密码信息")
        duplicate = db.scalar(
            select(User).where(func.lower(User.username) == row.username)
        )
        if duplicate is not None:
            raise HTTPException(status_code=409, detail="该登录账号已经被其他用户使用")

        code = generate_school_code(db)
        user = User(
            username=row.username,
            password_hash=row.password_hash,
            display_name=row.display_name,
            status="active",
        )
        db.add(user)
        db.flush()
        school = School(
            name=row.school_name,
            code=code,
            address=row.address,
            contact=row.contact,
            phone=row.phone,
            status="active",
        )
        db.add(school)
        db.flush()
        db.add(
            SchoolMembership(
                user_id=user.id,
                school_id=school.id,
                role="admin",
                status="active",
            )
        )
        row.status = "approved"
        row.reviewed_at = utc_now()
        row.reviewed_by_user_id = admin["user"].id
        row.user_id = user.id
        row.school_id = school.id
        row.password_hash = None
        row.review_note = "服务器管理员批准"
        db.commit()
        return {
            "status": "ok",
            "message": "学校注册申请已通过，学校管理员账号已激活",
            "user_id": user.id,
            "school_id": school.id,
            "school_code": school.code,
        }
    except HTTPException:
        db.rollback()
        raise
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="创建学校或管理员时发生数据冲突")


@router.post("/platform/school-registration-requests/{request_id}/reject")
def reject_school_registration_request(
    request_id: str,
    data: SchoolRegistrationReject,
    admin=Depends(require_platform_admin),
    db: Session = Depends(get_db),
):
    row = db.scalar(
        select(SchoolRegistrationRequest)
        .where(SchoolRegistrationRequest.request_id == request_id)
        .with_for_update()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="学校注册申请不存在")
    if row.status != "pending":
        raise HTTPException(status_code=409, detail="该申请已经处理")
    row.status = "rejected"
    row.password_hash = None
    row.reviewed_at = utc_now()
    row.reviewed_by_user_id = admin["user"].id
    row.review_note = data.reason.strip() or "服务器管理员拒绝学校注册申请"
    db.commit()
    return {"status": "ok", "message": "学校注册申请已拒绝"}