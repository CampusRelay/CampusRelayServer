from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.auth.security import hash_password
from app.models import Classroom, Device, Message, MessageDelivery, School, User
from app.services.retention import MESSAGE_RETENTION_DAYS, purge_expired_messages


def test_purge_expired_messages_removes_old_messages_and_deliveries(db_session):
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    user = User(
        username="retention_tester",
        password_hash=hash_password("Password123!"),
        display_name="记录清理",
        status="active",
    )
    school = School(name="记录清理测试学校", code="RETENTION_SCHOOL", status="active")
    db_session.add_all([user, school])
    db_session.flush()
    classroom = Classroom(
        school_id=school.id, name="记录清理班", code="retention_class", status="active"
    )
    device = Device(serial_number="RETENTION-DEVICE-1", name="记录设备", status="active")
    db_session.add_all([classroom, device])
    db_session.flush()
    old = Message(
        classroom_id=classroom.id,
        sender_user_id=user.id,
        content="45天前的消息",
        created_at=now - timedelta(days=MESSAGE_RETENTION_DAYS, seconds=1),
    )
    recent = Message(
        classroom_id=classroom.id,
        sender_user_id=user.id,
        content="45天内的消息",
        created_at=now - timedelta(days=MESSAGE_RETENTION_DAYS) + timedelta(minutes=1),
    )
    db_session.add_all([old, recent])
    db_session.flush()
    old_id = old.id
    recent_id = recent.id
    db_session.add(MessageDelivery(message_id=old_id, device_id=device.id, status="pending"))
    db_session.commit()

    deleted = purge_expired_messages(db_session, now=now)

    assert deleted == 1
    db_session.expire_all()
    assert db_session.scalar(select(Message).where(Message.id == old_id)) is None
    assert (
        db_session.scalar(select(MessageDelivery).where(MessageDelivery.message_id == old_id))
        is None
    )
    assert db_session.scalar(select(Message).where(Message.id == recent_id)) is not None
