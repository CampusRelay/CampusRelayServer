import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, Request
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.models import RegistrationRateLimit
from app.services.registration import get_pepper

ENROLLMENT_CODE_TTL = timedelta(minutes=15)
ENROLLMENT_RATE_WINDOW = timedelta(minutes=15)
ENROLLMENT_MAX_ATTEMPTS = 5
ENROLLMENT_LOCK_DURATION = timedelta(minutes=15)
ENROLLMENT_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
AUTO_ENROLLMENT_TOKEN_TTL_DAYS = 7
AUTO_ENROLLMENT_TOKEN_DAILY_LIMIT = 10


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def generate_enrollment_code() -> str:
    while True:
        code = "".join(secrets.choice(ENROLLMENT_ALPHABET) for _ in range(6))
        if any(char.isalpha() for char in code) and any(char.isdigit() for char in code):
            return code


def hash_enrollment_code(code: str) -> str:
    payload = ('device-enrollment:' + code.strip().upper()).encode('utf-8')
    return hmac.new(get_pepper(), payload, hashlib.sha256).hexdigest()


def generate_auto_enrollment_token() -> str:
    """6 位、至少一个字母和一个数字，字符集与一次性设备安装码一致。"""
    return generate_enrollment_code()


def hash_auto_enrollment_token(token: str) -> str:
    payload = ("device-auto-enrollment:" + token.strip().upper()).encode("utf-8")
    return hmac.new(get_pepper(), payload, hashlib.sha256).hexdigest()


def _rate_key(request: Request) -> str:
    host = request.headers.get('cf-connecting-ip') or (request.client.host if request.client is not None else 'unknown')
    return hashlib.sha256(('device-enrollment:' + host).encode('utf-8')).hexdigest()


def check_enrollment_rate_limit(db: Session, request: Request, now: datetime) -> str:
    key = _rate_key(request)
    row = db.scalar(
        select(RegistrationRateLimit).where(RegistrationRateLimit.ip_hash == key).with_for_update()
    )
    if row is not None and row.locked_until is not None and row.locked_until > now:
        retry_seconds = max(1, int((row.locked_until - now).total_seconds()))
        raise HTTPException(
            status_code=429,
            detail='设备安装尝试过于频繁，请稍后再试',
            headers={'Retry-After': str(retry_seconds)},
        )
    return key


def record_enrollment_failure(db: Session, key: str, now: datetime) -> None:
    row = db.scalar(
        select(RegistrationRateLimit).where(RegistrationRateLimit.ip_hash == key).with_for_update()
    )
    if row is None:
        row = RegistrationRateLimit(
            ip_hash=key,
            window_started_at=now,
            failed_attempts=1,
            updated_at=now,
        )
        db.add(row)
    elif now - row.window_started_at >= ENROLLMENT_RATE_WINDOW:
        row.window_started_at = now
        row.failed_attempts = 1
        row.updated_at = now
    else:
        row.failed_attempts += 1
        row.updated_at = now
    if row.failed_attempts >= ENROLLMENT_MAX_ATTEMPTS:
        row.locked_until = now + ENROLLMENT_LOCK_DURATION


def clear_enrollment_failures(db: Session, key: str) -> None:
    db.execute(delete(RegistrationRateLimit).where(RegistrationRateLimit.ip_hash == key))
