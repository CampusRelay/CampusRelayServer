from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.auth.security import hash_password
from app.database import get_db
from app.main import app
from app.models import (
    AuditLog,
    Classroom,
    ClassroomMembership,
    Device,
    DeviceBinding,
    Message,
    MessageDelivery,
    PlatformAdmin,
    School,
    SchoolMembership,
    User,
)


@pytest.fixture
def client(db_session):
    app.dependency_overrides.clear()

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app, base_url="https://testserver") as test_client:
        yield test_client
    app.dependency_overrides.clear()


def setup_platform_admin(db, client):
    user = User(
        username="school_delete_platform_admin",
        password_hash=hash_password("StrongPassword123"),
        display_name="平台删除管理员",
        status="active",
    )
    db.add(user)
    db.flush()
    db.add(PlatformAdmin(user_id=user.id, is_active=True, is_super_admin=True))
    db.commit()
    response = client.post(
        "/auth/login",
        json={"username": user.username, "password": "StrongPassword123"},
    )
    assert response.status_code == 200, response.text
    return user


@pytest.mark.parametrize("status", ["active", "inactive"])
def test_delete_school_blocked_by_undeleted_classroom(db_session, client, status):
    setup_platform_admin(db_session, client)
    school = School(name="待删除学校", code="DELETE-SCHOOL-BLOCKED", status="active")
    db_session.add(school)
    db_session.flush()
    db_session.add(
        Classroom(
            school_id=school.id,
            name="尚未删除班级",
            code="NOT-DELETED",
            status=status,
        )
    )
    db_session.commit()

    response = client.delete(f"/api/schools/{school.id}")

    assert response.status_code == 409, response.text
    assert "未删除的班级" in response.json()["detail"]
    db_session.expire_all()
    assert db_session.get(School, school.id) is not None


def test_delete_school_cleans_soft_deleted_classroom_residuals(db_session, client):
    admin = setup_platform_admin(db_session, client)
    school = School(name="待删除学校", code="DELETE-SCHOOL-CLEANUP", status="active")
    db_session.add(school)
    db_session.flush()
    db_session.add(
        SchoolMembership(user_id=admin.id, school_id=school.id, role="owner", status="active")
    )
    classroom = Classroom(
        school_id=school.id,
        name="已删除班级",
        code="SOFT-DELETED",
        status="deleted",
    )
    db_session.add(classroom)
    db_session.flush()
    db_session.add(
        ClassroomMembership(
            classroom_id=classroom.id,
            user_id=admin.id,
            role="teacher",
            status="active",
        )
    )
    device = Device(
        serial_number="DELETE-SCHOOL-DEVICE",
        name="教室终端",
        status="active",
        secret_hash="a" * 64,
        enrollment_school_id=school.id,
    )
    db_session.add(device)
    db_session.flush()
    now = datetime.now(timezone.utc)
    db_session.add(
        DeviceBinding(
            device_id=device.id,
            classroom_id=classroom.id,
            bound_at=now - timedelta(days=1),
            unbound_at=now,
        )
    )
    message = Message(
        classroom_id=classroom.id,
        sender_user_id=admin.id,
        content="应随班级删除的历史消息",
        status="sent",
    )
    db_session.add(message)
    db_session.flush()
    db_session.add(
        MessageDelivery(
            message_id=message.id,
            device_id=device.id,
            status="expired",
        )
    )
    db_session.commit()
    message_id = message.id
    school_id = school.id
    classroom_id = classroom.id
    device_id = device.id

    response = client.delete(f"/api/schools/{school_id}")

    assert response.status_code == 204, response.text
    db_session.expire_all()
    assert db_session.get(School, school_id) is None
    assert db_session.scalar(
        select(func.count()).select_from(Classroom).where(Classroom.id == classroom_id)
    ) == 0
    assert db_session.scalar(
        select(func.count()).select_from(Message).where(Message.id == message_id)
    ) == 0
    assert db_session.get(Device, device_id) is not None
    assert db_session.get(Device, device_id).enrollment_school_id is None
    assert db_session.scalar(
        select(func.count()).select_from(DeviceBinding).where(
            DeviceBinding.classroom_id == classroom_id
        )
    ) == 0
    assert db_session.scalar(
        select(func.count()).select_from(MessageDelivery).where(
            MessageDelivery.message_id == message_id
        )
    ) == 0
    audit = db_session.scalar(
        select(AuditLog).where(
            AuditLog.school_id == school_id,
            AuditLog.category == "学校",
            AuditLog.action == "删除",
        )
    )
    assert audit is not None
    assert "DELETE-SCHOOL-CLEANUP" in audit.detail
