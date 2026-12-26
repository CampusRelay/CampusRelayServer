from fastapi.testclient import TestClient
import pytest

from app.auth.security import hash_password
from app.auth.device import hash_device_secret
from app.database import get_db
from app.main import app
from app.models import Classroom, Device, DeviceBinding, School, SchoolMembership, User


@pytest.fixture
def client(db_session):
    app.dependency_overrides.clear()

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app, base_url="https://testserver") as test_client:
        yield test_client
    app.dependency_overrides.clear()


def setup(db):
    admin = User(
        username="sender_admin",
        password_hash=hash_password("Password123"),
        display_name="王老师",
        status="active",
    )
    teacher = User(
        username="sender_teacher",
        password_hash=hash_password("Password123"),
        display_name="李老师",
        status="active",
    )
    school = School(name="发送人测试学校", code="SENDER_TEST_SCHOOL", status="active")
    db.add_all([admin, teacher, school])
    db.flush()
    db.add_all(
        [
            SchoolMembership(user_id=admin.id, school_id=school.id, role="admin", status="active"),
            SchoolMembership(
                user_id=teacher.id, school_id=school.id, role="teacher", status="active"
            ),
        ]
    )
    classroom = Classroom(
        school_id=school.id, name="发送人测试班", code="sender_class", status="active"
    )
    device = Device(serial_number="SENDER-DEVICE-001", name="发送人测试设备", status="active", secret_hash=hash_device_secret("sender-device-secret"))
    db.add_all([classroom, device])
    db.flush()
    db.add(DeviceBinding(device_id=device.id, classroom_id=classroom.id, bound_by_user_id=admin.id))
    db.commit()
    return admin, teacher, classroom, device


def login(client, username):
    response = client.post("/auth/login", json={"username": username, "password": "Password123"})
    assert response.status_code == 200, response.text


def test_sender_name_default_history_and_pull_for_same_account_only(db_session, client):
    admin, teacher, classroom, device = setup(db_session)
    login(client, admin.username)
    initial = client.get("/school/messages/sender-names")
    assert initial.status_code == 200, initial.text
    assert initial.json()["default_name"] == "王老师"
    assert initial.json()["names"] == []

    first = client.post(
        f"/school/classrooms/{classroom.id}/messages",
        json={"content": "第一条", "sender_name": "班主任"},
    )
    assert first.status_code == 201, first.text
    assert first.json()["sender_name"] == "班主任"
    first_id = first.json()["message_id"]
    history = client.get("/school/messages/sender-names").json()
    assert history["default_name"] == "班主任"
    assert history["names"] == ["班主任"]

    second = client.post(
        f"/school/classrooms/{classroom.id}/messages",
        json={"content": "第二条", "sender_name": "王主任"},
    )
    assert second.status_code == 201, second.text
    history = client.get("/school/messages/sender-names").json()
    assert history["default_name"] == "王主任"
    assert history["names"] == ["王主任", "班主任"]

    listed = client.get(f"/school/classrooms/{classroom.id}/messages").json()["messages"]
    assert listed[0]["sender_name"] == "王主任"
    assert listed[1]["sender_name"] == "班主任"

    pulled = client.get(f"/devices/{device.id}/messages", headers={"Authorization": "Bearer sender-device-secret"})
    assert pulled.status_code == 200, pulled.text
    names = {item["message_id"]: item["sender_name"] for item in pulled.json()["messages"]}
    assert names[first_id] == "班主任"
    assert names[second.json()["message_id"]] == "王主任"

    client.post("/auth/logout")
    login(client, teacher.username)
    isolated = client.get("/school/messages/sender-names")
    assert isolated.status_code == 200, isolated.text
    assert isolated.json()["default_name"] == "李老师"
    assert isolated.json()["names"] == []


def test_sender_name_defaults_to_display_name_when_omitted(db_session, client):
    _admin, _teacher, classroom, _device = setup(db_session)
    login(client, "sender_admin")
    response = client.post(
        f"/school/classrooms/{classroom.id}/messages", json={"content": "未填写发送人"}
    )
    assert response.status_code == 201, response.text
    assert response.json()["sender_name"] == "王老师"
    assert client.get("/school/messages/sender-names").json()["names"] == ["王老师"]
