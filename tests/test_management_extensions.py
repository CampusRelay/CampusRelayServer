import pytest
from fastapi.testclient import TestClient

from app.auth.security import hash_password
from app.database import get_db
from app.main import app
from app.models import PlatformAdmin, School, SchoolMembership, User


@pytest.fixture
def client(db_session):
    app.dependency_overrides.clear()

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app, base_url="https://testserver") as test_client:
        yield test_client
    app.dependency_overrides.clear()


def make_user(db, username, display_name, role=None, school=None, platform_admin=False):
    user = User(
        username=username,
        password_hash=hash_password("StrongPassword123!"),
        display_name=display_name,
        status="active",
    )
    db.add(user)
    db.flush()
    if school is not None and role is not None:
        db.add(SchoolMembership(
            user_id=user.id, school_id=school.id, role=role, status="active"
        ))
    if platform_admin:
        db.add(PlatformAdmin(user_id=user.id, is_active=True))
    db.flush()
    return user


def login(client, username):
    response = client.post(
        "/auth/login",
        json={"username": username, "password": "StrongPassword123!"},
    )
    assert response.status_code == 200, response.text
    return response


def test_platform_admin_gets_school_workspace_and_can_manage(db_session, client):
    school = School(name="平台视图学校", code="PLATFORM_VIEW", status="active")
    db_session.add(school)
    db_session.flush()
    admin = make_user(db_session, "platform_me", "平台管理员", platform_admin=True)
    db_session.commit()

    login(client, admin.username)
    assert client.get("/auth/me").json()["is_platform_admin"] is True
    selected = client.post("/auth/select-school", json={"school_id": school.id})
    assert selected.status_code == 200, selected.text
    assert selected.json()["active_school"]["role"] == "platform_admin"
    me = client.get("/auth/me")
    assert me.json()["active_school"]["school_id"] == school.id

    created = client.post("/school/classrooms", json={"class_name": "平台创建班"})
    assert created.status_code == 200, created.text
    classroom_id = created.json()["classroom_id"]
    assert classroom_id is not None
    listed = client.get("/school/classrooms")
    assert listed.status_code == 200
    assert any(item["id"] == classroom_id for item in listed.json()["classrooms"])
    device = client.post(
        "/school/devices",
        json={
            "serial_number": "PLATFORM-DEV-1",
            "name": "平台登记设备",
            "classroom_id": classroom_id,
        },
    )
    assert device.status_code == 201, device.text
    devices = client.get("/school/devices")
    assert devices.json()["total"] == 1
    messages = client.get(f"/school/classrooms/{classroom_id}/messages")
    assert messages.status_code == 200


def test_platform_users_list_and_status_management(db_session, client):
    school = School(name="账号测试学校", code="ACCOUNT_TEST", status="active")
    db_session.add(school)
    db_session.flush()
    admin = make_user(db_session, "account_admin", "账号管理员", platform_admin=True)
    target = make_user(
        db_session, "account_target", "目标教师", role="teacher", school=school
    )
    db_session.commit()
    login(client, admin.username)

    listing = client.get("/platform/users")
    assert listing.status_code == 200
    users = {item["username"]: item for item in listing.json()["users"]}
    assert users["account_admin"]["is_platform_admin"] is True
    assert users["account_target"]["memberships"][0]["role"] == "teacher"

    own = client.patch(f"/platform/users/{admin.id}/status", json={"status": "inactive"})
    assert own.status_code == 400
    updated = client.patch(
        f"/platform/users/{target.id}/status", json={"status": "inactive"}
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["user_status"] == "inactive"
    filtered = client.get("/platform/users?query=account_target")
    assert filtered.json()["users"][0]["status"] == "inactive"


def test_school_members_list_is_for_school_admins(db_session, client):
    school = School(name="成员测试学校", code="MEMBER_TEST", status="active")
    db_session.add(school)
    db_session.flush()
    admin = make_user(db_session, "member_admin", "管理员", role="admin", school=school)
    teacher = make_user(
        db_session, "member_teacher", "教师", role="teacher", school=school
    )
    platform = make_user(db_session, "member_platform", "平台管理员", platform_admin=True)
    db_session.commit()

    login(client, admin.username)
    listed = client.get("/school/members")
    assert listed.status_code == 200, listed.text
    usernames = {item["username"] for item in listed.json()["members"]}
    assert usernames == {"member_admin", "member_teacher"}
    client.post("/auth/logout")

    login(client, teacher.username)
    assert client.get("/school/members").status_code == 403
    client.post("/auth/logout")

    login(client, platform.username)
    selected = client.post("/auth/select-school", json={"school_id": school.id})
    assert selected.status_code == 200
    platform_list = client.get("/school/members")
    assert platform_list.status_code == 200
    assert teacher.id in {item["user_id"] for item in platform_list.json()["members"]}
