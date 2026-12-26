import hashlib
import hmac

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Device


def hash_device_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode('utf-8')).hexdigest()


def device_secret_from_authorization(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, separator, token = authorization.partition(' ')
    if not separator or scheme.casefold() != 'bearer':
        return None
    token = token.strip()
    return token or None


def authenticate_device_token(device_id: int, token: str | None, db: Session) -> Device:
    if not token:
        raise HTTPException(status_code=401, detail='设备认证失败')
    device = db.scalar(select(Device).where(Device.id == device_id, Device.status == 'active'))
    if device is None or not device.secret_hash or not hmac.compare_digest(hash_device_secret(token), device.secret_hash):
        raise HTTPException(status_code=401, detail='设备认证失败')
    return device
