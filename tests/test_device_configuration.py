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


def test_device_configuration_creates_and_rebinds_classroom(db_session):
    client = _client(db_session)
    try:
        admin = User(username="cfg_admin", password_hash=hash_password("ConfigPassword123!"), display_name="配置管理员", status="active")
        school = School(name="配置测试学校", code="CONFIG_TEST_SCHOOL", status="active")
        old_class = Classroom(school_id=school.id, name="原班级", code="CFG_OLD", status="active")
        db_session.add_all([admin, school])
        db_session.flush()
        db_session.add(SchoolMembership(user_id=admin.id, school_id=school.id, role="admin", status="active"))
        old_class.school_id = school.id
        device = Device(serial_number="CFG-DEVICE-001", name="配置测试一体机", status="active")
        db_session.add_all([old_class, device])
        db_session.flush()
        db_session.add(DeviceBinding(device_id=device.id, classroom_id=old_class.id, bound_by_user_id=admin.id))
        db_session.commit()

        assert client.get(f"/devices/{device.id}/configuration?serial_number=wrong").status_code == 401
        initial = client.get(f"/devices/{device.id}/configuration?serial_number={device.serial_number}")
        assert initial.status_code == 200 and initial.json()["configured"] is True
        assert initial.json()["classroom_name"] == "原班级"

        payload = {"school": school.name, "class_name": "高一（1）班"}
        saved = client.put(f"/devices/{device.id}/configuration?serial_number={device.serial_number}", json=payload)
        assert saved.status_code == 200, saved.text
        created_id = saved.json()["classroom_id"]
        assert saved.json()["school_name"] == school.name and saved.json()["classroom_name"] == "高一（1）班"
        assert created_id != old_class.id
        assert db_session.scalar(select(func.count()).select_from(Classroom).where(Classroom.school_id == school.id, Classroom.name == "高一（1）班")) == 1
        db_session.expire_all()
        bindings = db_session.scalars(select(DeviceBinding).where(DeviceBinding.device_id == device.id).order_by(DeviceBinding.id)).all()
        assert [b.classroom_id for b in bindings if b.unbound_at is None] == [created_id]
        assert any(b.classroom_id == old_class.id and b.unbound_at is not None for b in bindings)

        again = client.put(f"/devices/{device.id}/configuration?serial_number={device.serial_number}", json=payload)
        assert again.status_code == 200 and again.json()["classroom_id"] == created_id
        assert db_session.scalar(select(func.count()).select_from(Classroom).where(Classroom.school_id == school.id, Classroom.name == "高一（1）班")) == 1

        changed = client.put(f"/devices/{device.id}/configuration?serial_number={device.serial_number}", json={"school": school.name, "class_name": "高一（2）班"})
        assert changed.status_code == 200 and changed.json()["classroom_id"] != created_id
        assert db_session.scalar(select(func.count()).select_from(Classroom).where(Classroom.school_id == school.id)) == 3
        assert client.put(f"/devices/{device.id}/configuration?serial_number={device.serial_number}", json={"school": "没有这所学校", "class_name": "班级"}).status_code == 404

        login = client.post("/auth/login", json={"username": "cfg_admin", "password": "ConfigPassword123!"})
        assert login.status_code == 200, login.text
        assert client.post("/auth/select-school", json={"school_id": school.id}).status_code == 200
        listed = client.get("/school/classrooms")
        assert listed.status_code == 200 and {item["name"] for item in listed.json()["classrooms"]} >= {"高一（1）班", "高一（2）班"}
    finally:
        app.dependency_overrides.clear()


def test_device_configuration_requires_unique_school_name_or_code(db_session):
    client = _client(db_session)
    try:
        first = School(name="同名学校", code="DUP_SCHOOL_A", address="东校区", status="active")
        second = School(name="同名学校", code="DUP_SCHOOL_B", address="西校区", status="active")
        device = Device(serial_number="CFG-DEVICE-002", name="同名学校测试机", status="active")
        db_session.add_all([first, second, device])
        db_session.commit()
        url = f"/devices/{device.id}/configuration?serial_number={device.serial_number}"
        ambiguous = client.put(url, json={"school": "同名学校", "class_name": "一年级"})
        assert ambiguous.status_code == 409 and "地址" in ambiguous.json()["detail"]
        by_address = client.put(url, json={"school": "同名学校", "school_address": "西校区", "class_name": "一年级"})
        assert by_address.status_code == 200 and by_address.json()["school_id"] == second.id
        assert by_address.json()["school_address"] == "西校区"
        resolved = client.put(url, json={"school": "dup_school_b", "class_name": "一年级"})
        assert resolved.status_code == 200 and resolved.json()["school_id"] == second.id
        assert db_session.scalar(select(func.count()).select_from(Classroom).where(Classroom.school_id == second.id)) == 1
    finally:
        app.dependency_overrides.clear()