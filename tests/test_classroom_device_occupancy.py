from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select

from app.auth.security import hash_password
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


def setup_admin(db):
    user = User(
        username="occupancy_admin",
        password_hash=hash_password("StrongPassword123"),
        display_name="占用测试管理员",
        status="active",
    )
    school = School(name="占用测试学校", code="OCCUPANCY_SCHOOL", status="active")
    db.add_all([user, school])
    db.flush()
    db.add(SchoolMembership(user_id=user.id, school_id=school.id, role="owner", status="active"))
    db.commit()
    return user, school


def login(client, school):
    response = client.post(
        "/auth/login", json={"username": "occupancy_admin", "password": "StrongPassword123"}
    )
    assert response.status_code == 200, response.text
    assert client.post("/auth/select-school", json={"school_id": school.id}).status_code == 200


def enrollment_code(client):
    response = client.post("/school/devices/enrollment-codes")
    assert response.status_code == 200, response.text
    return response.json()["code"]


def enroll(client, class_name):
    return client.post(
        "/devices/provision",
        json={"enrollment_code": enrollment_code(client), "class_name": class_name},
    )


def test_web_created_classroom_matches_client_same_name_ignoring_case(db_session, client):
    _user, school = setup_admin(db_session)
    login(client, school)
    created = client.post("/school/classrooms", json={"class_name": "Homeroom 1A"})
    assert created.status_code == 200, created.text
    classroom_id = created.json()["classroom_id"]

    saved = enroll(client, "homeroom 1a")

    assert saved.status_code == 201, saved.text
    assert saved.json()["classroom_id"] == classroom_id
    assert saved.json()["classroom_name"] == "Homeroom 1A"
    db_session.expire_all()
    assert db_session.scalar(select(func.count()).select_from(Classroom).where(Classroom.id == classroom_id)) == 1
    assert db_session.scalar(select(func.count()).select_from(Classroom).where(Classroom.school_id == school.id, func.lower(Classroom.name) == "homeroom 1a", Classroom.status == "active")) == 1


def test_second_device_cannot_join_occupied_classroom(db_session, client):
    _owner, school = setup_admin(db_session)
    login(client, school)
    created = client.post("/school/classrooms", json={"class_name": "已经占用的班"})
    classroom_id = created.json()["classroom_id"]

    first = enroll(client, "已经占用的班")
    assert first.status_code == 201, first.text
    second = enroll(client, "已经占用的班")

    assert second.status_code == 409, second.text
    assert second.json()["detail"] == "该班级已被占用"
    assert db_session.scalar(select(func.count()).select_from(Device)) == 1
    db_session.expire_all()
    active = db_session.scalars(select(DeviceBinding).where(DeviceBinding.classroom_id == classroom_id, DeviceBinding.unbound_at.is_(None))).all()
    assert [item.device_id for item in active] == [first.json()["device_id"]]
    assert db_session.scalar(select(func.count()).select_from(Classroom).where(Classroom.school_id == school.id, Classroom.name == "已经占用的班")) == 1


def test_web_register_and_bind_refuse_occupied_classroom(db_session, client):
    _user, school = setup_admin(db_session)
    login(client, school)
    created = client.post("/school/classrooms", json={"class_name": "网页占用班"})
    classroom_id = created.json()["classroom_id"]
    first = client.post("/school/devices", json={"serial_number": "OCC-FIRST", "name": "第一台设备", "classroom_id": classroom_id})
    assert first.status_code == 201, first.text

    second_register = client.post("/school/devices", json={"serial_number": "OCC-SECOND", "name": "第二台设备", "classroom_id": classroom_id})
    assert second_register.status_code == 409, second_register.text
    assert second_register.json()["detail"] == "该班级已被占用"

    extra = enroll(client, "临时班")
    assert extra.status_code == 201, extra.text
    assert client.post(f"/school/devices/{extra.json()['device_id']}/unbind").status_code == 200
    bind = client.post(f"/school/devices/{extra.json()['device_id']}/bind", json={"classroom_id": classroom_id})
    assert bind.status_code == 409, bind.text
    assert bind.json()["detail"] == "该班级已被占用"

    assert client.post(f"/school/devices/{first.json()['device_id']}/unbind").status_code == 200
    rebound = client.post(f"/school/devices/{extra.json()['device_id']}/bind", json={"classroom_id": classroom_id})
    assert rebound.status_code == 200, rebound.text
