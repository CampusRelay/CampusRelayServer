from datetime import datetime, timedelta, timezone
import pytest
from fastapi.testclient import TestClient

from sqlalchemy import select

from app.auth.security import hash_password, hash_session_token
from app.database import get_db
from app.main import app
from app.models import (
    AuditLog,
    PlatformAdmin,
    School,
    SchoolMembership,
    User,
    UserSession,
)
from app.services import turnstile as turnstile_service


@pytest.fixture
def client(db_session):
    app.dependency_overrides.clear()

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db

    with TestClient(app, base_url="https://testserver") as test_client:
        yield test_client

    app.dependency_overrides.clear()


def create_user(
    db,
    username="test_user",
    password="TestPassword123",
    with_school=True,
    platform_admin=False,
):
    user = User(
        username=username,
        password_hash=hash_password(password),
        display_name="Test User",
        status="active",
    )
    db.add(user)
    db.flush()

    if with_school:
        school = School(
            name="Test School",
            code=f"SCHOOL_{username}",
            status="active",
        )
        db.add(school)
        db.flush()

        db.add(
            SchoolMembership(
                user_id=user.id,
                school_id=school.id,
                role="teacher",
                status="active",
            )
        )

    if platform_admin:
        db.add(
            PlatformAdmin(
                user_id=user.id,
                is_active=True,
            )
        )

    db.flush()
    return user


def login(client, username="test_user", password="TestPassword123"):
    return client.post(
        "/auth/login",
        json={
            "username": username,
            "password": password,
        },
    )


def test_login_success(client, db_session):
    create_user(db_session)

    response = login(client)

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["user"]["username"] == "test_user"
    assert "campusrelay_session" in client.cookies
    assert "Max-Age=1209600" in response.headers.get("set-cookie", "")
    expires_at = datetime.fromisoformat(response.json()["expires_at"])
    remaining = expires_at - datetime.now(timezone.utc)
    assert timedelta(days=13, hours=23) < remaining <= timedelta(days=14, minutes=1)


def test_login_invalid_password(client, db_session):
    create_user(db_session)

    response = login(client, password="WrongPassword123")

    assert response.status_code == 401


def test_login_without_active_school_membership(client, db_session):
    create_user(db_session, with_school=False)

    response = login(client)

    assert response.status_code == 403


def test_get_current_user(client, db_session):
    create_user(db_session)

    login_response = login(client)
    assert login_response.status_code == 200

    response = client.get("/auth/me")

    assert response.status_code == 200
    assert response.json()["user"]["username"] == "test_user"
    assert len(response.json()["schools"]) == 1


def test_logout_revokes_session(client, db_session):
    create_user(db_session)

    login_response = login(client)
    assert login_response.status_code == 200

    logout_response = client.post("/auth/logout")
    assert logout_response.status_code == 200

    me_response = client.get("/auth/me")
    assert me_response.status_code == 401


def test_school_api_requires_authentication(client):
    response = client.get("/api/schools")

    assert response.status_code == 401


def test_school_api_forbids_normal_user(client, db_session):
    create_user(db_session)

    login_response = login(client)
    assert login_response.status_code == 200

    response = client.get("/api/schools")

    assert response.status_code == 403


def test_school_api_allows_platform_admin(client, db_session):
    create_user(
        db_session,
        username="platform_admin",
        with_school=False,
        platform_admin=True,
    )

    login_response = login(
        client,
        username="platform_admin",
    )
    assert login_response.status_code == 200

    response = client.get("/api/schools")

    assert response.status_code == 200
    assert isinstance(response.json(), list)

def test_login_requires_turnstile_when_configured(client, db_session, monkeypatch):
    create_user(db_session)
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "test-secret")

    response = client.post("/auth/login", json={"username": "test_user", "password": "TestPassword123"})

    assert response.status_code == 400
    assert "人机验证" in response.json()["detail"]


def test_login_accepts_valid_turnstile(client, db_session, monkeypatch):
    create_user(db_session)
    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "test-secret")
    captured = {}

    class Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"success": True}

    def fake_post(url, data, timeout):
        captured.update(url=url, data=data, timeout=timeout)
        return Response()

    monkeypatch.setattr(turnstile_service.httpx, "post", fake_post)
    response = client.post(
        "/auth/login",
        json={"username": "test_user", "password": "TestPassword123", "turnstile_token": "valid-token"},
    )

    assert response.status_code == 200
    assert captured["data"]["secret"] == "test-secret"
    assert captured["data"]["response"] == "valid-token"

def test_change_password_success(client, db_session):
    create_user(db_session)
    assert login(client).status_code == 200

    response = client.post(
        "/auth/password",
        json={"current_password": "TestPassword123", "new_password": "NewPassw0rd!2027"},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["revoked_sessions"] == 0

    client.cookies.clear()
    assert login(client, password="TestPassword123").status_code == 401
    assert login(client, password="NewPassw0rd!2027").status_code == 200

    entry = db_session.scalar(
        select(AuditLog).where(AuditLog.action == "修改密码").order_by(AuditLog.id.desc())
    )
    assert entry is not None
    assert entry.category == "账号"


def test_change_password_requires_current_password(client, db_session):
    create_user(db_session)
    assert login(client).status_code == 200

    response = client.post(
        "/auth/password",
        json={"current_password": "WrongPassword", "new_password": "NewPassw0rd!2027"},
    )

    assert response.status_code == 400
    assert "原密码" in response.json()["detail"]


def test_change_password_rejects_weak_password(client, db_session):
    create_user(db_session)
    assert login(client).status_code == 200

    for weak in ("short1", "12345678", "test_user123", "aaaaaaaaaaa"):
        response = client.post(
            "/auth/password",
            json={"current_password": "TestPassword123", "new_password": weak},
        )
        assert response.status_code == 400, weak


def test_change_password_revokes_other_sessions(client, db_session):
    create_user(db_session)
    first = login(client)
    assert first.status_code == 200
    old_token = first.json()["session_token"]
    second = login(client)
    assert second.status_code == 200
    current_token = second.json()["session_token"]

    response = client.post(
        "/auth/password",
        json={"current_password": "TestPassword123", "new_password": "NewPassw0rd!2027"},
    )

    assert response.status_code == 200
    assert response.json()["revoked_sessions"] == 1

    db_session.expire_all()
    sessions = {
        row.token_hash: row.revoked_at
        for row in db_session.scalars(
            select(UserSession)
            .where(
                UserSession.token_hash.in_(
                    [hash_session_token(old_token), hash_session_token(current_token)]
                )
            )
            .execution_options(populate_existing=True)
        )
    }
    assert sessions[hash_session_token(old_token)] is not None
    assert sessions[hash_session_token(current_token)] is None
    # 当前设备不受影响
    assert client.get("/auth/me").status_code == 200


def test_change_password_can_keep_other_sessions(client, db_session):
    create_user(db_session)
    assert login(client).status_code == 200

    response = client.post(
        "/auth/password",
        json={
            "current_password": "TestPassword123",
            "new_password": "NewPassw0rd!2027",
            "logout_other_sessions": False,
        },
    )

    assert response.status_code == 200
    assert response.json()["revoked_sessions"] == 0
    assert "其他设备" not in response.json()["message"]
