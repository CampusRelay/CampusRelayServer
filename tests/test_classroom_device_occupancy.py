from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select

from app.auth.security import hash_password
from app.database import get_db
from app.main import app
from app.models import Classroom, DeviceBinding, School, SchoolMembership, User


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
        password_hash=hash_password("StrongPassword123!"),
        display_name="占用测试管理员",
        status="active",
    )
    school = School(name="占用测试学校", code="OCCUPANCY_SCHOOL", status="active")
    db.add_all([user, school])
    db.flush()
    db.add(SchoolMembership(user_id=user.id, school_id=school.id, role="owner", status="active"))
    db.commit()
    return user, school


def login(client):
    response = client.post(
        "/auth/login", json={"username": "occupancy_admin", "password": "StrongPassword123!"}
    )
    assert response.status_code == 200, response.text


def setup_token(client, school_name="占用测试学校"):
    return next(
        item["setup_token"]
        for item in client.get("/devices/schools").json()["schools"]
        if item["name"] == school_name
    )


def provision(client):
    response = client.post("/devices/provision")
    assert response.status_code == 201, response.text
    return response.json()


def config_url(device):
    return f"/devices/{device['device_id']}/configuration?serial_number={device['serial_number']}"


def configure(client, device, token, class_name, school_code="OCCUPANCY_SCHOOL"):
    return client.put(
        config_url(device),
        json={"setup_token": token, "password": school_code, "class_name": class_name},
    )


def test_web_created_classroom_matches_client_same_name_ignoring_case(db_session, client):
    setup_admin(db_session)
    login(client)
    created = client.post("/school/classrooms", json={"class_name": "Homeroom 1A"})
    assert created.status_code == 200, created.text
    classroom_id = created.json()["classroom_id"]
    device = provision(client)

    saved = configure(client, device, setup_token(client), "homeroom 1a")

    assert saved.status_code == 200, saved.text
    assert saved.json()["classroom_id"] == classroom_id
    assert saved.json()["classroom_name"] == "Homeroom 1A"
    db_session.expire_all()
    assert (
        db_session.scalar(
            select(func.count()).select_from(Classroom).where(Classroom.id == classroom_id)
        )
        == 1
    )
    assert (
        db_session.scalar(
            select(func.count())
            .select_from(Classroom)
            .where(
                Classroom.school_id == saved.json()["school_id"],
                func.lower(Classroom.name) == "homeroom 1a",
                Classroom.status == "active",
            )
        )
        == 1
    )


def test_second_device_cannot_join_occupied_classroom(db_session, client):
    _owner, school = setup_admin(db_session)
    login(client)
    created = client.post("/school/classrooms", json={"class_name": "已经占用的班"})
    classroom_id = created.json()["classroom_id"]
    token = setup_token(client)
    first = provision(client)
    assert configure(client, first, token, "已经占用的班").status_code == 200
    second = provision(client)

    response = configure(client, second, token, "已经占用的班")

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "该班级已被占用"
    assert client.get(config_url(second)).json()["configured"] is False
    db_session.expire_all()
    active = db_session.scalars(
        select(DeviceBinding).where(
            DeviceBinding.classroom_id == classroom_id, DeviceBinding.unbound_at.is_(None)
        )
    ).all()
    assert [item.device_id for item in active] == [first["device_id"]]
    assert (
        db_session.scalar(
            select(func.count())
            .select_from(Classroom)
            .where(Classroom.school_id == school.id, Classroom.name == "已经占用的班")
        )
        == 1
    )


def test_web_register_and_bind_refuse_occupied_classroom(db_session, client):
    setup_admin(db_session)
    login(client)
    created = client.post("/school/classrooms", json={"class_name": "网页占用班"})
    classroom_id = created.json()["classroom_id"]
    first = client.post(
        "/school/devices",
        json={"serial_number": "OCC-FIRST", "name": "第一台设备", "classroom_id": classroom_id},
    )
    assert first.status_code == 201, first.text

    second_register = client.post(
        "/school/devices",
        json={"serial_number": "OCC-SECOND", "name": "第二台设备", "classroom_id": classroom_id},
    )
    assert second_register.status_code == 409, second_register.text
    assert second_register.json()["detail"] == "该班级已被占用"

    extra = provision(client)
    bind = client.post(
        f"/school/devices/{extra['device_id']}/bind", json={"classroom_id": classroom_id}
    )
    assert bind.status_code == 409, bind.text
    assert bind.json()["detail"] == "该班级已被占用"

    assert client.post(f"/school/devices/{first.json()['device_id']}/unbind").status_code == 200
    rebound = client.post(
        f"/school/devices/{extra['device_id']}/bind", json={"classroom_id": classroom_id}
    )
    assert rebound.status_code == 200, rebound.text
