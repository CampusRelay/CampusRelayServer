from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.auth.security import hash_password
from app.database import get_db
from app.main import app
from app.models import Classroom, Device, DeviceBinding, School, SchoolMembership, User


def _client(db_session):
    app.dependency_overrides.clear()

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    return TestClient(app, base_url="https://testserver")


def test_device_auto_provision_and_public_school_list(db_session):
    client = _client(db_session)
    try:
        db_session.add_all([
            School(name="同名学校", code="DUP_SCHOOL_A", address="东校区", status="active"),
            School(name="同名学校", code="DUP_SCHOOL_B", address="西校区", status="active"),
            School(name="停用学校", code="INACTIVE_SCHOOL", address="旧址", status="inactive"),
        ])
        db_session.commit()
        listed = client.get("/devices/schools")
        assert listed.status_code == 200
        schools = listed.json()["schools"]
        assert {item["address"] for item in schools} == {"东校区", "西校区"}
        assert all(set(item) == {"setup_token", "name", "address"} for item in schools)
        assert all(len(item["setup_token"]) == 32 and item["setup_token"].isdigit() is False for item in schools)

        first = client.post("/devices/provision")
        second = client.post("/devices/provision")
        assert first.status_code == 201 and second.status_code == 201
        assert first.json()["device_id"] != second.json()["device_id"]
        assert first.json()["serial_number"].startswith("AUTO-")
        assert first.json()["serial_number"] != second.json()["serial_number"]
        device = db_session.get(Device, first.json()["device_id"])
        assert device is not None and device.status == "active"
    finally:
        app.dependency_overrides.clear()


def test_device_configuration_uses_school_password_and_rebinds(db_session):
    client = _client(db_session)
    try:
        admin = User(username="cfg_admin", password_hash=hash_password("ConfigPassword123!"), display_name="配置管理员", status="active")
        school = School(name="配置测试学校", code="CONFIG_TEST_SCHOOL", address="测试路 1 号", status="active")
        db_session.add_all([admin, school])
        db_session.flush()
        db_session.add(SchoolMembership(user_id=admin.id, school_id=school.id, role="admin", status="active"))
        db_session.commit()
        device_info = client.post("/devices/provision").json()
        device_id, serial = device_info["device_id"], device_info["serial_number"]
        url = f"/devices/{device_id}/configuration?serial_number={serial}"
        initial = client.get(url)
        assert initial.status_code == 200 and initial.json()["configured"] is False
        public_schools = client.get("/devices/schools").json()["schools"]
        token = next(item["setup_token"] for item in public_schools if item["name"] == "配置测试学校")
        assert token != str(school.id)

        wrong = client.put(url, json={"setup_token": token, "password": "wrong", "class_name": "一年级"})
        assert wrong.status_code == 401 and wrong.json()["detail"] == "学校密码不正确"
        saved = client.put(url, json={"setup_token": token, "password": str(school.id), "class_name": "一年级"})
        assert saved.status_code == 200, saved.text
        class_id = saved.json()["classroom_id"]
        assert saved.json()["school_name"] == "配置测试学校"
        assert saved.json()["classroom_name"] == "一年级"
        assert db_session.scalar(select(func.count()).select_from(Classroom).where(Classroom.school_id == school.id, Classroom.name == "一年级")) == 1
        db_session.expire_all()
        bindings = db_session.scalars(select(DeviceBinding).where(DeviceBinding.device_id == device_id)).all()
        assert [item.classroom_id for item in bindings if item.unbound_at is None] == [class_id]

        again = client.put(url, json={"setup_token": token, "password": str(school.id), "class_name": "一年级"})
        assert again.status_code == 200 and again.json()["classroom_id"] == class_id
        assert db_session.scalar(select(func.count()).select_from(Classroom).where(Classroom.school_id == school.id, Classroom.name == "一年级")) == 1

        code_as_password = client.put(url, json={"setup_token": token, "password": school.code, "class_name": "一年级"})
        assert code_as_password.status_code == 401
        changed = client.put(url, json={"setup_token": token, "password": str(school.id), "class_name": "二年级"})
        assert changed.status_code == 200 and changed.json()["classroom_id"] != class_id
        db_session.expire_all()
        bindings = db_session.scalars(select(DeviceBinding).where(DeviceBinding.device_id == device_id)).all()
        assert [item.classroom_id for item in bindings if item.unbound_at is None] == [changed.json()["classroom_id"]]
        assert any(item.classroom_id == class_id and item.unbound_at is not None for item in bindings)

        login = client.post("/auth/login", json={"username": "cfg_admin", "password": "ConfigPassword123!"})
        assert login.status_code == 200, login.text
        assert client.post("/auth/select-school", json={"school_id": school.id}).status_code == 200
        listed = client.get("/school/classrooms")
        assert listed.status_code == 200
        assert {item["name"] for item in listed.json()["classrooms"]} >= {"一年级", "二年级"}
    finally:
        app.dependency_overrides.clear()