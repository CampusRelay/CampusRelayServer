import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import Message, MessageDelivery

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


async def message_retention_loop(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            with SessionLocal() as db:
                removed = purge_expired_messages(db)
            if removed:
                logger.info("Removed %s messages older than %s days", removed, MESSAGE_RETENTION_DAYS)
        except Exception:
            logger.exception("Message retention sweep failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=RETENTION_INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            continue