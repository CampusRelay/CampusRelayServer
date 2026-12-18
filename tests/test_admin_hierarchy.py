import pytest
from fastapi.testclient import TestClient

from app.auth.security import hash_password
from app.database import get_db
from app.main import app
from app.models import PlatformAdmin, User


@pytest.fixture
def client(db_session):
    app.dependency_overrides.clear()

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app, base_url="https://testserver") as test_client:
        yield test_client
    app.dependency_overrides.clear()


def make_user(db, username, password="AdminPassword123!"):
    user = User(
        username=username,
        password_hash=hash_password(password),
        display_name=username,
        status="active",
    )
    db.add(user)
    db.flush()
    return user


def add_platform_admin(db, user, is_super=False, is_active=True):
    db.add(
        PlatformAdmin(
            user_id=user.id,
            is_active=is_active,
            is_super_admin=is_super,
        )
    )
    db.flush()


def login(client, username, password="AdminPassword123!"):
    response = client.post(
        "/auth/login",
        json={"username": username, "password": password},
    )
    assert response.status_code == 200, response.text
    return response


def test_super_admin_can_create_list_and_remove_server_admin(db_session, client):
    owner = make_user(db_session, "owner_user")
    add_platform_admin(db_session, owner, is_super=True)
    db_session.commit()
    login(client, owner.username)
    me = client.get("/auth/me").json()
    assert me["is_super_admin"] is True

    created = client.post(
        "/platform/admins",
        json={
            "username": "server_new",
            "display_name": "新服务器管理员",
            "password": "ServerPassword123!",
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["admin"]["is_super_admin"] is False
    new_id = created.json()["admin"]["user_id"]

    listed = client.get("/platform/admins").json()
    assert listed["total"] == 2
    roles = {item["username"]: item["is_super_admin"] for item in listed["admins"]}
    assert roles == {"owner_user": True, "server_new": False}
    users = {item["username"]: item for item in client.get("/platform/users").json()["users"]}
    assert users["owner_user"]["is_super_admin"] is True
    assert users["server_new"]["is_platform_admin"] is True
    assert users["server_new"]["is_super_admin"] is False

    client.post("/auth/logout")
    login(client, "server_new", "ServerPassword123!")
    server_me = client.get("/auth/me").json()
    assert server_me["is_platform_admin"] is True
    assert server_me["is_super_admin"] is False
    assert client.get("/api/schools").status_code == 200
    client.post("/auth/logout")

    login(client, owner.username)
    removed = client.delete(f"/platform/admins/{new_id}")
    assert removed.status_code == 200, removed.text
    assert client.get("/platform/admins").json()["total"] == 1
    client.post("/auth/logout")
    login_response = client.post(
        "/auth/login",
        json={"username": "server_new", "password": "ServerPassword123!"},
    )
    assert login_response.status_code == 403


def test_super_admin_can_promote_existing_account(db_session, client):
    owner = make_user(db_session, "promote_owner")
    add_platform_admin(db_session, owner, is_super=True)
    existing = make_user(db_session, "existing_teacher")
    db_session.commit()
    login(client, owner.username)

    response = client.post("/platform/admins", json={"username": "existing_teacher"})

    assert response.status_code == 201, response.text
    assert response.json()["created"] is False
    assert response.json()["admin"]["user_id"] == existing.id
    client.post("/auth/logout")
    login(client, existing.username)
    assert client.get("/auth/me").json()["is_platform_admin"] is True


def test_server_admin_cannot_manage_server_admins(db_session, client):
    owner = make_user(db_session, "hierarchy_owner")
    server_one = make_user(db_session, "hierarchy_server_one")
    server_two = make_user(db_session, "hierarchy_server_two")
    add_platform_admin(db_session, owner, is_super=True)
    add_platform_admin(db_session, server_one)
    add_platform_admin(db_session, server_two)
    db_session.commit()
    login(client, server_one.username)

    assert client.get("/platform/admins").status_code == 403
    assert client.post(
        "/platform/admins", json={"username": "blocked_new"}
    ).status_code == 403
    assert client.delete(f"/platform/admins/{owner.id}").status_code == 403
    assert client.patch(
        f"/platform/users/{owner.id}/status", json={"status": "inactive"}
    ).status_code == 403


def test_owner_cannot_be_removed_or_deactivated(db_session, client):
    owner = make_user(db_session, "protected_owner")
    add_platform_admin(db_session, owner, is_super=True)
    db_session.commit()
    login(client, owner.username)

    assert client.delete(f"/platform/admins/{owner.id}").status_code == 400
    assert client.patch(
        f"/platform/users/{owner.id}/status", json={"status": "inactive"}
    ).status_code == 400
