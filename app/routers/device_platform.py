import secrets
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_session
from app.auth.device import (
    authenticate_device_token,
    device_secret_from_authorization,
    hash_device_secret,
)
from app.database import get_db
from app.models import (
    Classroom,
    Device,
    DeviceBinding,
    DevicePolicy,
    DeviceTelemetry,
    School,
    SchoolAutoEnrollmentToken,
)
from app.routers.devices import (
    device_belongs_to_school,
    get_school_admin,
    telemetry_to_dict,
)
from app.schemas.devices import (
    AutoEnrollmentTokenCreate,
    AutoProvisionRequest,
    DevicePolicyUpdate,
    DeviceTelemetryCreate,
)
from app.services.audit import record_audit
from app.services.device_enrollment import (
    AUTO_ENROLLMENT_TOKEN_DAILY_LIMIT,
    AUTO_ENROLLMENT_TOKEN_TTL_DAYS,
    check_enrollment_rate_limit,
    clear_enrollment_failures,
    generate_auto_enrollment_token,
    hash_auto_enrollment_token,
    record_enrollment_failure,
    utc_now,
)
from app.websocket.manager import is_device_online, notify_device

router = APIRouter(tags=["Device Platform"])

BEIJING_TZ = timezone(timedelta(hours=8))


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _authenticate_device(device_id: int, request: Request, db: Session) -> Device:
    token = device_secret_from_authorization(request.headers.get("authorization"))
    return authenticate_device_token(device_id, token, db)


def _beijing_day_bounds(now: datetime) -> tuple[datetime, datetime]:
    local = now.astimezone(BEIJING_TZ)
    start_local = local.replace(hour=0, minute=0, second=0, microsecond=0)
    end_local = start_local + timedelta(days=1)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def _policy_row(device_id: int, db: Session) -> DevicePolicy | None:
    return db.scalar(select(DevicePolicy).where(DevicePolicy.device_id == device_id))


def _policy_payload(policy: DevicePolicy | None) -> tuple[int, dict]:
    if policy is None:
        return 0, {}
    return policy.revision, policy.policy or {}


def _admin_policy_response(device: Device, policy: DevicePolicy | None) -> dict:
    revision, payload = _policy_payload(policy)
    return {
        "status": "ok",
        "device_id": device.id,
        "revision": revision,
        "policy": payload,
        "updated_by_user_id": policy.updated_by_user_id if policy is not None else None,
        "updated_at": policy.updated_at if policy is not None else None,
    }


def _auto_enrollment_failure(db: Session, key: str, now: datetime) -> HTTPException:
    record_enrollment_failure(db, key, now)
    db.commit()
    return HTTPException(status_code=400, detail="自动接入令牌无效、已过期或已吊销")


@router.post("/devices/{device_id}/telemetry")
def upload_device_telemetry(
    device_id: int,
    data: DeviceTelemetryCreate,
    request: Request,
    db: Session = Depends(get_db),
):
    device = _authenticate_device(device_id, request, db)
    report = DeviceTelemetry(
        device_id=device.id,
        app_version=data.app_version,
        os_version=data.os_version,
        uptime_seconds=data.uptime_seconds,
        ws_connected=data.ws_connected,
        notifications_received=data.notifications_received,
        notifications_failed=data.notifications_failed,
        update_status=data.update_status,
        pending_version=data.pending_version,
        policy_revision=data.policy_revision,
        reported_at=utc_now(),
    )
    db.add(report)
    db.commit()
    db.refresh(report)
    return {"status": "ok", "report": telemetry_to_dict(report)}


@router.get("/school/device-telemetry")
def list_device_telemetry(
    limit: int = Query(default=100, ge=1, le=200),
    current=Depends(get_current_session),
    db: Session = Depends(get_db),
):
    _user, school_id = get_school_admin(current, db)
    school_device_ids = (
        select(DeviceBinding.device_id)
        .join(Classroom, Classroom.id == DeviceBinding.classroom_id)
        .where(Classroom.school_id == school_id)
    )
    owned_device_ids = select(Device.id).where(
        or_(
            Device.id.in_(school_device_ids),
            and_(
                Device.enrollment_school_id == school_id,
                Device.registration_source == "auto",
            ),
        )
    )
    rows = db.execute(
        select(DeviceTelemetry, Device)
        .join(Device, Device.id == DeviceTelemetry.device_id)
        .where(Device.id.in_(owned_device_ids))
        .order_by(DeviceTelemetry.reported_at.desc(), DeviceTelemetry.id.desc())
        .limit(limit)
    ).all()
    reports = []
    for report, device in rows:
        binding = db.scalar(
            select(DeviceBinding)
            .join(Classroom, Classroom.id == DeviceBinding.classroom_id)
            .where(
                DeviceBinding.device_id == device.id,
                DeviceBinding.unbound_at.is_(None),
                Classroom.school_id == school_id,
            )
            .limit(1)
        )
        classroom = db.get(Classroom, binding.classroom_id) if binding is not None else None
        item = telemetry_to_dict(report)
        item.update(
            {
                "device_name": device.name,
                "classroom_name": classroom.name if classroom is not None else None,
                "online": is_device_online(device.id),
            }
        )
        reports.append(item)
    return {"status": "ok", "total": len(reports), "reports": reports}


@router.get("/devices/{device_id}/policy")
def get_device_policy(device_id: int, request: Request, db: Session = Depends(get_db)):
    device = _authenticate_device(device_id, request, db)
    revision, payload = _policy_payload(_policy_row(device.id, db))
    return {"status": "ok", "revision": revision, "policy": payload}


@router.get("/school/devices/{device_id}/policy")
def get_school_device_policy(
    device_id: int,
    current=Depends(get_current_session),
    db: Session = Depends(get_db),
):
    _user, school_id = get_school_admin(current, db)
    device = db.get(Device, device_id)
    if (
        device is None
        or device.status == "deleted"
        or not device_belongs_to_school(db, device, school_id)
    ):
        raise HTTPException(status_code=404, detail="设备不存在")
    return _admin_policy_response(device, _policy_row(device.id, db))


@router.put("/school/devices/{device_id}/policy")
def update_school_device_policy(
    device_id: int,
    data: DevicePolicyUpdate,
    current=Depends(get_current_session),
    db: Session = Depends(get_db),
):
    user, school_id = get_school_admin(current, db)
    device = db.scalar(
        select(Device).where(Device.id == device_id).with_for_update()
    )
    if (
        device is None
        or device.status == "deleted"
        or not device_belongs_to_school(db, device, school_id)
    ):
        raise HTTPException(status_code=404, detail="设备不存在")
    school_name = db.scalar(select(School.name).where(School.id == school_id))
    policy_payload = data.policy.model_dump(exclude_unset=True)
    policy = db.scalar(
        select(DevicePolicy)
        .where(DevicePolicy.device_id == device.id)
        .with_for_update()
    )
    if policy is None:
        policy = DevicePolicy(device_id=device.id, revision=0, policy={})
        db.add(policy)
    policy.revision = (policy.revision or 0) + 1
    policy.policy = policy_payload
    policy.updated_by_user_id = user.id
    policy.updated_at = utc_now()
    record_audit(
        db,
        user,
        "设备",
        "更新策略",
        f"更新设备「{device.name}」策略，修订号 {policy.revision}",
        school_id=school_id,
        school_name=school_name,
    )
    db.commit()
    db.refresh(policy)
    revision = policy.revision
    notify_device(device.id, {"type": "policy_changed", "revision": revision})
    return _admin_policy_response(device, policy)


@router.post("/school/devices/auto-enrollment-tokens", status_code=201)
def create_auto_enrollment_token(
    data: AutoEnrollmentTokenCreate | None = None,
    current=Depends(get_current_session),
    db: Session = Depends(get_db),
):
    user, school_id = get_school_admin(current, db)
    payload = data or AutoEnrollmentTokenCreate()
    school_name = db.scalar(select(School.name).where(School.id == school_id))
    now = utc_now()
    raw_token = ""
    token_hash = ""
    for _ in range(20):
        candidate = generate_auto_enrollment_token()
        candidate_hash = hash_auto_enrollment_token(candidate)
        exists = db.scalar(
            select(SchoolAutoEnrollmentToken.id).where(
                SchoolAutoEnrollmentToken.token_hash == candidate_hash
            )
        )
        if exists is None:
            raw_token = candidate
            token_hash = candidate_hash
            break
    if not raw_token:
        raise HTTPException(status_code=503, detail="自动接入令牌生成冲突，请重试")
    row = SchoolAutoEnrollmentToken(
        school_id=school_id,
        token_hash=token_hash,
        name=payload.name or "自动接入令牌",
        daily_limit=payload.daily_limit or AUTO_ENROLLMENT_TOKEN_DAILY_LIMIT,
        expires_at=now + timedelta(days=payload.expires_in_days or AUTO_ENROLLMENT_TOKEN_TTL_DAYS),
        created_by_user_id=user.id,
        created_at=now,
    )
    db.add(row)
    record_audit(
        db,
        user,
        "设备",
        "生成自动接入令牌",
        f"生成自动接入令牌「{row.name}」，每天限 {row.daily_limit} 台，有效期至 {row.expires_at.isoformat()}",
        school_id=school_id,
        school_name=school_name,
    )
    db.commit()
    db.refresh(row)
    return {
        "status": "ok",
        "id": row.id,
        "token": raw_token,
        "school_id": row.school_id,
        "name": row.name,
        "daily_limit": row.daily_limit,
        "expires_at": row.expires_at,
        "created_at": row.created_at,
    }


@router.get("/school/devices/auto-enrollment-tokens")
def list_auto_enrollment_tokens(
    current=Depends(get_current_session),
    db: Session = Depends(get_db),
):
    _user, school_id = get_school_admin(current, db)
    now = utc_now()
    rows = db.scalars(
        select(SchoolAutoEnrollmentToken)
        .where(SchoolAutoEnrollmentToken.school_id == school_id)
        .order_by(
            SchoolAutoEnrollmentToken.created_at.desc(),
            SchoolAutoEnrollmentToken.id.desc(),
        )
    ).all()
    tokens = []
    for row in rows:
        revoked = row.revoked_at is not None
        expired = _utc(row.expires_at) <= now
        tokens.append(
            {
                "id": row.id,
                "school_id": row.school_id,
                "name": row.name,
                "daily_limit": row.daily_limit,
                "expires_at": row.expires_at,
                "revoked_at": row.revoked_at,
                "created_by_user_id": row.created_by_user_id,
                "created_at": row.created_at,
                "last_used_at": row.last_used_at,
                "expired": expired,
                "revoked": revoked,
                "status": "revoked" if revoked else ("expired" if expired else "active"),
            }
        )
    return {"status": "ok", "total": len(tokens), "tokens": tokens}


@router.delete("/school/devices/auto-enrollment-tokens/{token_id}")
def revoke_auto_enrollment_token(
    token_id: int,
    current=Depends(get_current_session),
    db: Session = Depends(get_db),
):
    user, school_id = get_school_admin(current, db)
    row = db.scalar(
        select(SchoolAutoEnrollmentToken)
        .where(
            SchoolAutoEnrollmentToken.id == token_id,
            SchoolAutoEnrollmentToken.school_id == school_id,
        )
        .with_for_update()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="自动接入令牌不存在")
    if row.revoked_at is None:
        row.revoked_at = utc_now()
        school_name = db.scalar(select(School.name).where(School.id == school_id))
        record_audit(
            db,
            user,
            "设备",
            "吊销自动接入令牌",
            f"吊销自动接入令牌「{row.name}」",
            school_id=school_id,
            school_name=school_name,
        )
        db.commit()
        db.refresh(row)
    return {
        "status": "ok",
        "message": "自动接入令牌已吊销",
        "id": row.id,
        "revoked_at": row.revoked_at,
    }


@router.post("/devices/auto-provision", status_code=201)
def auto_provision_device(
    data: AutoProvisionRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    now = utc_now()
    key = check_enrollment_rate_limit(db, request, now)
    token_hash = hash_auto_enrollment_token(data.enrollment_token)
    row = db.scalar(
        select(SchoolAutoEnrollmentToken)
        .where(SchoolAutoEnrollmentToken.token_hash == token_hash)
        .with_for_update()
    )
    if row is None or row.revoked_at is not None or _utc(row.expires_at) <= now:
        raise _auto_enrollment_failure(db, key, now)
    school = db.get(School, row.school_id)
    if school is None or school.status != "active":
        raise _auto_enrollment_failure(db, key, now)

    day_start, day_end = _beijing_day_bounds(now)
    used_today = db.scalar(
        select(func.count())
        .select_from(Device)
        .where(
            Device.enrollment_school_id == school.id,
            Device.registration_source == "auto",
            Device.created_at >= day_start,
            Device.created_at < day_end,
        )
    ) or 0
    if used_today >= row.daily_limit:
        db.rollback()
        retry_after = max(1, int((day_end - now).total_seconds()))
        raise HTTPException(
            status_code=429,
            detail="该自动接入令牌今日注册数量已达上限",
            headers={"Retry-After": str(retry_after)},
        )

    try:
        serial = ""
        while not serial or db.scalar(select(Device.id).where(Device.serial_number == serial)) is not None:
            serial = "AUTO-" + secrets.token_urlsafe(18)
        secret = "crdev_" + secrets.token_urlsafe(32)
        device = Device(
            serial_number=serial,
            name="待认领设备 " + serial[-6:],
            device_type="display",
            status="active",
            secret_hash=hash_device_secret(secret),
            enrollment_school_id=school.id,
            client_type=data.client_type or "campusrelay_client",
            registration_source="auto",
            auto_enrollment_token_id=row.id,
            reported_name=data.reported_name,
        )
        db.add(device)
        db.flush()
        row.last_used_at = now
        record_audit(
            db,
            None,
            "设备",
            "自动接入",
            f"设备「{device.name}」通过自动接入令牌注册，等待学校管理员认领绑定",
            school_id=school.id,
            school_name=school.name,
            actor_name="自动接入令牌",
        )
        clear_enrollment_failures(db, key)
        db.commit()
        db.refresh(device)
    except IntegrityError as error:
        db.rollback()
        raise HTTPException(status_code=409, detail="设备注册冲突，请重试") from error

    return {
        "status": "ok",
        "configured": False,
        "device_id": device.id,
        "serial_number": device.serial_number,
        "name": device.name,
        "device_secret": secret,
        "school_id": school.id,
        "school_name": school.name,
        "client_type": device.client_type,
        "registration_source": device.registration_source,
        "pending_claim": True,
    }
