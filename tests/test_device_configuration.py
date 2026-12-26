from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.auth.security import hash_password
from app.database import get_db
from app.main import app
from app.auth.device import hash_device_secret
from app.services.retention import purge_orphan_legacy_devices
from app.models import Classroom, Device, DeviceBinding, DeviceEnrollmentCode, School, SchoolMembership, User


def _client(db_session):
    app.dependency_overrides.clear()

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    return TestClient(app, base_url="https://testserver")


def _setup_admin(db_session):
    admin = User(
        username="cfg_admin",
        password_hash=hash_password("ConfigPassword123"),
        display_name="配置管理员",
        status="active",
    )
    school = School(name="配置测试学校", code="CONFIG_TEST_SCHOOL", address="测试路 1 号", status="active")
    db_session.add_all([admin, school])
    db_session.flush()
    db_session.add(SchoolMembership(user_id=admin.id, school_id=school.id, role="admin", status="active"))
    db_session.commit()
    return admin, school


def _login_and_select(client, school):
    response = client.post("/auth/login", json={"username": "cfg_admin", "password": "ConfigPassword123"})
    assert response.status_code == 200, response.text
    response = client.post("/auth/select-school", json={"school_id": school.id})
    assert response.status_code == 200, response.text


def _enrollment_code(client):
    response = client.post("/school/devices/enrollment-codes")
    assert response.status_code == 200, response.text
    return response.json()


def _provision(client, code, class_name="一年级"):
    return client.post(
        "/devices/provision",
        json={"enrollment_code": code, "class_name": class_name},
    )


def test_public_school_list_and_anonymous_provision_are_gone(db_session):
    client = _client(db_session)
    try:
        _setup_admin(db_session)
        assert client.get("/devices/schools").status_code == 404
        assert client.post("/devices/provision").status_code == 422
        assert client.post("/devices/provision", json={}).status_code == 422
        assert db_session.scalar(select(func.count()).select_from(Device)) == 0
    finally:
        app.dependency_overrides.clear()


def test_enrollment_code_is_single_use_and_device_secret_is_required(db_session):
    client = _client(db_session)
    try:
        admin, school = _setup_admin(db_session)
        _login_and_select(client, school)
        issued = _enrollment_code(client)
        code = issued["code"]
        assert code and len(code) == 6 and code.isalnum() and code == code.upper() and issued["school_id"] == school.id
        assert any(char.isalpha() for char in code) and any(char.isdigit() for char in code)
        assert "address" not in issued
        assert client.get("/school/devices/enrollment-codes").status_code == 405

        wrong = _provision(client, "ZZZZZ1" if code != "ZZZZZ1" else "ZZZZZ2")
        assert wrong.status_code == 400 and wrong.json()["detail"] == "设备安装码无效或已过期"

        enrolled = _provision(client, code.lower(), "一年级")
        assert enrolled.status_code == 201, enrolled.text
        data = enrolled.json()
        device_id = data["device_id"]
        secret = data["device_secret"]
        assert secret.startswith("crdev_")
        assert data["configured"] is True
        assert data["school_name"] == "配置测试学校"
        assert data["classroom_name"] == "一年级"
        assert "school_token" not in data and "setup_token" not in data

        db_session.expire_all()
        device = db_session.get(Device, device_id)
        assert device is not None and device.secret_hash and device.secret_hash != secret
        assert device.enrollment_school_id == school.id
        enrollment = db_session.scalar(select(DeviceEnrollmentCode))
        assert enrollment is not None and enrollment.used_at is not None
        assert enrollment.used_by_device_id == device_id and enrollment.code_hash != code

        # 安装码只能使用一次
        reused = _provision(client, code, "一年级")
        assert reused.status_code == 400 and reused.json()["detail"] == "设备安装码无效或已过期"

        url = f"/devices/{device_id}/configuration"
        serial_query = f"{url}?serial_number={data['serial_number']}"
        assert client.get(serial_query).status_code == 401
        assert client.get(url, headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.put(serial_query, json={"class_name": "攻击班"}).status_code == 401
        # 旧 H-3 路径：泄露 token + school.id 冒充学校密码，不再有效
        old_style = client.put(
            serial_query,
            json={"setup_token": "old-leaked-token", "password": str(school.id), "class_name": "攻击班"},
        )
        assert old_style.status_code == 401 and old_style.json()["detail"] == "设备认证失败"

        headers = {"Authorization": f"Bearer {secret}"}
        assert client.get(url, headers=headers).status_code == 200
        same = client.put(url, headers=headers, json={"class_name": "一年级"})
        assert same.status_code == 200, same.text
        assert same.json()["classroom_id"] == data["classroom_id"]
        db_session.expire_all()
        assert db_session.scalar(select(func.count()).select_from(DeviceBinding).where(DeviceBinding.device_id == device_id, DeviceBinding.unbound_at.is_(None))) == 1
        moved = client.put(url, headers=headers, json={"class_name": "二年级"})
        assert moved.status_code == 200, moved.text
        assert moved.json()["classroom_name"] == "二年级"
        db_session.expire_all()
        bindings = db_session.scalars(select(DeviceBinding).where(DeviceBinding.device_id == device_id)).all()
        assert [item.classroom_id for item in bindings if item.unbound_at is None] == [moved.json()["classroom_id"]]
        assert sum(item.unbound_at is not None for item in bindings) == 1
    finally:
        app.dependency_overrides.clear()


def test_expired_enrollment_code_is_rejected(db_session):
    client = _client(db_session)
    try:
        _admin, school = _setup_admin(db_session)
        _login_and_select(client, school)
        issued = _enrollment_code(client)
        row = db_session.scalar(select(DeviceEnrollmentCode))
        row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db_session.commit()
        response = _provision(client, issued["code"])
        assert response.status_code == 400 and response.json()["detail"] == "设备安装码无效或已过期"
        assert db_session.scalar(select(func.count()).select_from(Device)) == 0
    finally:
        app.dependency_overrides.clear()


def test_device_enrollment_is_rate_limited_and_generic(db_session):
    client = _client(db_session)
    try:
        _admin, school = _setup_admin(db_session)
        _login_and_select(client, school)
        issued = _enrollment_code(client)
        candidates = [f"ZZZZZ{index}" for index in range(1, 10)]
        for wrong_code in [candidate for candidate in candidates if candidate != issued["code"]][:5]:
            response = _provision(client, wrong_code)
            assert response.status_code == 400
            assert response.json()["detail"] == "设备安装码无效或已过期"
        blocked = _provision(client, issued["code"])
        assert blocked.status_code == 429, blocked.text
        assert "Retry-After" in blocked.headers
    finally:
        app.dependency_overrides.clear()


def test_ordinary_school_member_can_generate_only_enrollment_codes(db_session):
    client = _client(db_session)
    try:
        admin = User(
            username="cfg_teacher",
            password_hash=hash_password("ConfigPassword123"),
            display_name="普通教师",
            status="active",
        )
        school = School(name="配置测试学校", code="CONFIG_TEACHER_SCHOOL", status="active")
        db_session.add_all([admin, school])
        db_session.flush()
        db_session.add(SchoolMembership(user_id=admin.id, school_id=school.id, role="teacher", status="active"))
        db_session.commit()
        assert client.post("/auth/login", json={"username": "cfg_teacher", "password": "ConfigPassword123"}).status_code == 200
        assert client.post("/auth/select-school", json={"school_id": school.id}).status_code == 200
        issued = client.post("/school/devices/enrollment-codes")
        assert issued.status_code == 200, issued.text
        assert issued.json()["school_id"] == school.id and issued.json()["code"]
        assert client.get("/school/devices").status_code == 403
        assert client.post("/school/devices/enrollment-codes").status_code == 200
    finally:
        app.dependency_overrides.clear()


def test_orphan_legacy_devices_are_retired(db_session):
    anonymous = Device(serial_number="LEGACY-ANON-1", name="无主旧设备", status="active")
    secured = Device(serial_number="NEW-SECURED-1", name="新设备", status="active", secret_hash=hash_device_secret("new-secret"))
    bound = Device(serial_number="LEGACY-BOUND-1", name="已绑定旧设备", status="active")
    school = School(name="清理测试学校", code="CLEANUP_SCHOOL", status="active")
    db_session.add_all([anonymous, secured, bound, school])
    db_session.flush()
    classroom = Classroom(school_id=school.id, name="清理测试班", code="cleanup-class", status="active")
    db_session.add(classroom)
    db_session.flush()
    db_session.add(DeviceBinding(device_id=bound.id, classroom_id=classroom.id))
    db_session.commit()
    assert purge_orphan_legacy_devices(db_session) == 1
    db_session.expire_all()
    assert db_session.get(Device, anonymous.id).status == "deleted"
    assert db_session.get(Device, secured.id).status == "active"
    assert db_session.get(Device, bound.id).status == "active"
