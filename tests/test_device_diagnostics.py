from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from app.auth.security import hash_password
from app.auth.device import hash_device_secret
from app.database import get_db
from app.main import app
from app.models import (
    Classroom,
    Device,
    DeviceBinding,
    DeviceDiagnosticReport,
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


def test_device_diagnostics_upload_upsert_and_admin_listing(db_session, client):
    admin = User(
        username="diag_admin",
        password_hash=hash_password("Password123"),
        display_name="诊断管理员",
        status="active",
    )
    teacher = User(
        username="diag_teacher",
        password_hash=hash_password("Password123"),
        display_name="诊断教师",
        status="active",
    )
    school = School(name="诊断测试学校", code="DIAG_TEST_SCHOOL", status="active")
    db_session.add_all([admin, teacher, school])
    db_session.flush()
    db_session.add_all(
        [
            SchoolMembership(user_id=admin.id, school_id=school.id, role="admin", status="active"),
            SchoolMembership(
                user_id=teacher.id, school_id=school.id, role="teacher", status="active"
            ),
        ]
    )
    classroom = Classroom(
        school_id=school.id, name="诊断测试班", code="diag_class", status="active"
    )
    device = Device(serial_number="DIAG-DEVICE-001", name="诊断测试设备", status="active", secret_hash=hash_device_secret("diag-device-secret"))
    db_session.add_all([classroom, device])
    db_session.flush()
    db_session.add(DeviceBinding(device_id=device.id, classroom_id=classroom.id))
    db_session.commit()

    headers = {"Authorization": "Bearer diag-device-secret"}
    first = client.post(
        f"/devices/{device.id}/diagnostics",
        headers=headers,
        json={"app_version": "1.0.3", "logs": "[12:00:00] 连接成功\n[12:00:01] WebSocket 已连接"},
    )
    assert first.status_code == 200, first.text
    wrong = client.post(
        f"/devices/{device.id}/diagnostics",
        headers={"Authorization": "Bearer wrong"},
        json={"app_version": "1.0.3", "logs": "x"},
    )
    assert wrong.status_code == 401
    second = client.post(
        f"/devices/{device.id}/diagnostics",
        headers=headers,
        json={"app_version": "1.0.4", "logs": "[12:05:00] 新日志\n[12:05:01] 连接断开，正在重连"},
    )
    assert second.status_code == 200, second.text
    db_session.expire_all()
    assert (
        db_session.scalar(
            select(DeviceDiagnosticReport).where(DeviceDiagnosticReport.device_id == device.id)
        ).app_version
        == "1.0.4"
    )
    assert db_session.query(DeviceDiagnosticReport).count() == 1

    login = client.post("/auth/login", json={"username": "diag_admin", "password": "Password123"})
    assert login.status_code == 200, login.text
    listed = client.get("/school/device-diagnostics")
    assert listed.status_code == 200, listed.text
    reports = listed.json()["reports"]
    assert len(reports) == 1
    report = reports[0]
    assert report["device_name"] == "诊断测试设备"
    assert report["classroom_name"] == "诊断测试班"
    assert report["app_version"] == "1.0.4"
    assert "正在重连" in report["logs"]
    assert report["online"] is False

    client.post("/auth/logout")
    client.post("/auth/login", json={"username": "diag_teacher", "password": "Password123"})
    assert client.get("/school/device-diagnostics").status_code == 403
