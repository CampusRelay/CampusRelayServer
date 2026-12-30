import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import Device, DeviceBinding, Message, MessageDelivery
from app.services.oauth import purge_expired as purge_expired_oauth

MESSAGE_RETENTION_DAYS = 45
RETENTION_INTERVAL_SECONDS = 60 * 60
logger = logging.getLogger(__name__)


def purge_expired_messages(db: Session, now: datetime | None = None) -> int:
    """Delete messages older than the retention window and their deliveries."""
    moment = now or datetime.now(timezone.utc)
    cutoff = moment - timedelta(days=MESSAGE_RETENTION_DAYS)
    message_ids = select(Message.id).where(Message.created_at < cutoff)
    db.execute(delete(MessageDelivery).where(MessageDelivery.message_id.in_(message_ids)))
    result = db.execute(delete(Message).where(Message.created_at < cutoff))
    db.commit()
    return int(getattr(result, "rowcount", 0) or 0)


def purge_orphan_legacy_devices(db: Session) -> int:
    """Retire anonymous devices left behind before enrollment codes existed."""
    devices = db.scalars(
        select(Device).where(Device.secret_hash.is_(None), Device.status == "active")
    ).all()
    retired = 0
    for device in devices:
        active_binding = db.scalar(
            select(DeviceBinding.id).where(
                DeviceBinding.device_id == device.id,
                DeviceBinding.unbound_at.is_(None),
            ).limit(1)
        )
        if active_binding is None:
            device.status = "deleted"
            retired += 1
    db.commit()
    return retired

async def message_retention_loop(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            with SessionLocal() as db:
                removed = purge_expired_messages(db)
                retired_devices = purge_orphan_legacy_devices(db)
                purged_oauth = purge_expired_oauth(db)
                db.commit()
            if removed:
                logger.info("Removed %s messages older than %s days", removed, MESSAGE_RETENTION_DAYS)
            if retired_devices:
                logger.info("Retired %s orphan legacy devices", retired_devices)
            if purged_oauth:
                logger.info("Purged %s expired OAuth rows", purged_oauth)
        except Exception:
            logger.exception("Message retention sweep failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=RETENTION_INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            continue