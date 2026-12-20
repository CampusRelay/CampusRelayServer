from fastapi.testclient import TestClient
import pytest

from app.auth.security import hash_password
from app.database import get_db
from app.main import app
from app.models import PlatformAdmin, SchoolMembership, User


@pytest.fixture
def client(db_session):
    app.dependency_overrides.clear()

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app, base_url="https://testserver") as test_client:
        yield test_client
    app.dependency_overrides.clear()


def login(client, username):
    response = client.post("/auth/login", json={"username": username, "password": "Password123!"})
    assert response.status_code == 200, response.text


def test_audit_logs_record_admin_actions_and_are_scoped_to_school(db_session, client):
    platform = User(
        username="audit_platform",
        password_hash=hash_password("Password123!"),
        display_name="审计管理员",
        status="active",
    )
    db_session.add(platform)
    db_session.flush()
    db_session.add(PlatformAdmin(user_id=platform.id, is_active=True))
    db_session.commit()
    login(client, "audit_platform")
    created = client.post(
        "/api/schools", json={"name": "审计测试学校", "code": "AUDIT-SCH-001", "status": "active"}
    )
    assert created.status_code == 201, created.text
    school_id = created.json()["id"]
    renamed = client.patch(f"/api/schools/{school_id}", json={"name": "审计测试学校改名"})
    assert renamed.status_code == 200, renamed.text
    other = client.post(
        "/api/schools", json={"name": "另一所学校", "code": "AUDIT-SCH-002", "status": "active"}
    )
    assert other.status_code == 201, other.text

    listed = client.get("/api/audit-logs")
    assert listed.status_code == 200, listed.text
    logs = listed.json()["logs"]
    assert any(
        log["category"] == "学校"
        and log["action"] == "创建"
        and "审计测试学校" in log["detail"]
        and log["actor_name"] == "审计管理员"
        for log in logs
    )
    assert any(
        log["category"] == "学校"
        and log["action"] == "修改"
        and "审计测试学校改名" in log["detail"]
        and "name" in log["detail"]
        for log in logs
    )
    filtered = client.get("/api/audit-logs?category=学校&query=另一所学校").json()["logs"]
    assert filtered and all(
        "另一所学校" in log["detail"] or "另一所学校" in (log["school_name"] or "")
        for log in filtered
    )

    owner = User(
        username="audit_owner",
        password_hash=hash_password("Password123!"),
        display_name="学校管理员",
        status="active",
    )
    teacher = User(
        username="audit_teacher",
        password_hash=hash_password("Password123!"),
        display_name="普通老师",
        status="active",
    )
    db_session.add_all([owner, teacher])
    db_session.flush()
    db_session.add_all(
        [
            SchoolMembership(user_id=owner.id, school_id=school_id, role="owner", status="active"),
            SchoolMembership(
                user_id=teacher.id, school_id=school_id, role="teacher", status="active"
            ),
        ]
    )
    db_session.commit()
    client.post("/auth/logout")
    login(client, "audit_owner")
    own_logs = client.get("/api/audit-logs").json()["logs"]
    assert own_logs and all(log["school_id"] == school_id for log in own_logs)
    assert any("审计测试学校" in log["detail"] for log in own_logs)
    client.post("/auth/logout")
    login(client, "audit_teacher")
    assert client.get("/api/audit-logs").status_code == 403