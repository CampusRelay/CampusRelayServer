import pytest
from fastapi.testclient import TestClient

from app.auth.security import hash_password
from app.database import get_db
from app.main import app
from app.models import PlatformAdmin, School, User


@pytest.fixture
def client(db_session):
    app.dependency_overrides.clear()

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app, base_url="https://testserver") as test_client:
        yield test_client
    app.dependency_overrides.clear()


def make_admin(db, username="school_creator"):
    user = User(
        username=username,
        password_hash=hash_password("Password123!"),
        display_name="学校创建管理员",
        status="active",
    )
    db.add(user)
    db.flush()
    db.add(PlatformAdmin(user_id=user.id, is_active=True))
    db.commit()
    return user


def login(client):
    response = client.post(
        "/auth/login", json={"username": "school_creator", "password": "Password123!"}
    )
    assert response.status_code == 200, response.text


def payload(code, name="自定义测试学校"):
    return {
        "name": name,
        "code": code,
        "address": "测试地区",
        "contact": "测试联系人",
        "phone": "",
        "status": "active",
    }


def test_admin_can_create_and_edit_test_school_with_custom_suffix(db_session, client):
    make_admin(db_session)
    login(client)

    created = client.post("/api/schools", json=payload("TEST-AbCd1234"))
    assert created.status_code == 201, created.text
    data = created.json()
    assert data["code"] == "TEST-AbCd1234"
    school = db_session.get(School, data["id"])
    assert school is not None and school.code == "TEST-AbCd1234"

    updated = client.patch(f"/api/schools/{school.id}", json={"code": "test-12345678"})
    assert updated.status_code == 200, updated.text
    assert updated.json()["code"] == "TEST-12345678"
    assert db_session.get(School, school.id).code == "TEST-12345678"
    assert client.get("/api/schools").json()[0]["code"] == "TEST-12345678"


@pytest.mark.parametrize(
    "code",
    ["TEST-1234567", "TEST-123456789", "TEST-1234567!", "TEST-", "TEST-abcd_efg"],
)
def test_admin_test_school_code_must_be_test_dash_eight_alphanumerics(db_session, client, code):
    make_admin(db_session)
    login(client)

    response = client.post("/api/schools", json=payload(code))

    assert response.status_code == 422, response.text
    assert "TEST-" in response.json()["detail"]
    assert db_session.query(School).count() == 0


def test_normal_admin_school_code_is_unchanged(db_session, client):
    make_admin(db_session)
    login(client)

    response = client.post("/api/schools", json=payload("CUSTOM-CODE-2026"))

    assert response.status_code == 201, response.text
    assert response.json()["code"] == "CUSTOM-CODE-2026"
