from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select

from app.auth.security import hash_password
from app.database import get_db
from app.main import app
from app.models import (
    Classroom,
    DeviceBinding,
    MessageDelivery,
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


def login(client, username, password="StrongPassword123!"):
    response = client.post("/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


def setup_school_and_admin(db, username="class_delete_admin"):
    user = User(
        username=username,
        password_hash=hash_password("StrongPassword123!"),
        display_name="删除测试管理员",
        status="active",
    )
    school = School(name="删除测试学校", code="DELETE_TEST_SCHOOL", status="active")
    db.add_all([user, school])
    db.flush()
    db.add(SchoolMembership(user_id=user.id, school_id=school.id, role="owner", status="active"))
    db.flush()
    return user, school


def test_delete_classroom_keeps_device_online_but_stops_messages_until_reconfigured(
    db_session, client
):
    user, school = setup_school_and_admin(db_session)
    login(client, user.username)
    created = client.post("/school/classrooms", json={"class_name": "删除恢复测试班"})
    assert created.status_code == 200, created.text
    class_id = created.json()["classroom_id"]

    provisioned = client.post("/devices/provision")
    assert provisioned.status_code == 201
    device = provisioned.json()
    device_id, serial = device["device_id"], device["serial_number"]
    config_url = f"/devices/{device_id}/configuration?serial_number={serial}"
    token = next(
        item["setup_token"]
        for item in client.get("/devices/schools").json()["schools"]
        if item["name"] == school.name
    )
    configured = client.put(
        config_url,
        json={"setup_token": token, "password": school.code, "class_name": "删除恢复测试班"},
    )
    assert configured.status_code == 200, configured.text
    assert configured.json()["classroom_id"] == class_id

    old_message = client.post(
        f"/school/classrooms/{class_id}/messages", json={"content": "删除前消息"}
    )
    assert old_message.status_code == 201, old_message.text
    old_id = old_message.json()["message_id"]
    assert (
        db_session.scalar(
            select(func.count())
            .select_from(MessageDelivery)
            .where(MessageDelivery.message_id == old_id)
        )
        == 1
    )

    deleted = client.post(f"/school/classrooms/{class_id}/delete")
    assert deleted.status_code == 200, deleted.text
    db_session.expire_all()
    classroom = db_session.get(Classroom, class_id)
    assert classroom is not None and classroom.status == "deleted"
    bindings = db_session.scalars(
        select(DeviceBinding).where(DeviceBinding.device_id == device_id)
    ).all()
    assert all(item.unbound_at is not None for item in bindings)
    assert (
        db_session.scalar(
            select(func.count())
            .select_from(DeviceBinding)
            .where(DeviceBinding.device_id == device_id, DeviceBinding.unbound_at.is_(None))
        )
        == 0
    )
    assert (
        db_session.scalar(
            select(MessageDelivery.status).where(
                MessageDelivery.message_id == old_id, MessageDelivery.device_id == device_id
            )
        )
        == "expired"
    )
    listed = client.get("/school/classrooms?include_inactive=true").json()["classrooms"]
    assert all(item["id"] != class_id for item in listed)

    assert client.get(config_url).json()["configured"] is False
    assert client.get(f"/devices/{device_id}/messages?serial_number={serial}").status_code == 403
    with client.websocket_connect(f"/devices/{device_id}/ws?serial_number={serial}") as ws:
        hello = ws.receive_json()
        assert hello["type"] == "connected"
        ws.send_text("ping")
        assert ws.receive_json()["type"] == "pong"

    restored = client.put(
        config_url,
        json={"setup_token": token, "password": school.code, "class_name": "删除恢复测试班"},
    )
    assert restored.status_code == 200, restored.text
    restored_data = restored.json()
    assert restored_data["configured"] is True
    new_id = restored_data["classroom_id"]
    assert new_id != class_id
    assert restored_data["classroom_name"] == "删除恢复测试班"
    assert new_id in {item["id"] for item in client.get("/school/classrooms").json()["classrooms"]}

    new_message = client.post(
        f"/school/classrooms/{new_id}/messages", json={"content": "恢复后消息"}
    )
    assert new_message.status_code == 201, new_message.text
    pulled = client.get(f"/devices/{device_id}/messages?serial_number={serial}")
    assert pulled.status_code == 200, pulled.text
    messages = pulled.json()["messages"]
    assert [item["content"] for item in messages] == ["恢复后消息"]
    assert all(item["message_id"] != old_id for item in messages)


def test_teacher_cannot_delete_classroom(db_session, client):
    owner = User(
        username="class_delete_owner",
        password_hash=hash_password("StrongPassword123!"),
        display_name="所有者",
        status="active",
    )
    teacher = User(
        username="class_delete_teacher",
        password_hash=hash_password("StrongPassword123!"),
        display_name="教师",
        status="active",
    )
    school = School(name="拒绝删除测试学校", code="DELETE_DENIED_SCHOOL", status="active")
    db_session.add_all([owner, teacher, school])
    db_session.flush()
    db_session.add_all(
        [
            SchoolMembership(user_id=owner.id, school_id=school.id, role="owner", status="active"),
            SchoolMembership(
                user_id=teacher.id, school_id=school.id, role="teacher", status="active"
            ),
        ]
    )
    db_session.flush()
    classroom = Classroom(
        school_id=school.id, name="教师不能删除的班", code="delete_denied_class", status="active"
    )
    db_session.add(classroom)
    db_session.flush()
    db_session.commit()
    login(client, teacher.username)

    response = client.post(f"/school/classrooms/{classroom.id}/delete")

    assert response.status_code == 403
    db_session.expire_all()
    assert db_session.get(Classroom, classroom.id).status == "active"
