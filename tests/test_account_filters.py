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


def make_user(db, username, platform=False, super_admin=False, membership=None):
    user = User(
        username=username,
        password_hash=hash_password("Password123!"),
        display_name=username,
        status="active",
    )
    db.add(user)
    db.flush()
    if platform or super_admin:
        db.add(PlatformAdmin(user_id=user.id, is_active=True, is_super_admin=super_admin))
    if membership is not None:
        school, role = membership
        db.add(SchoolMembership(user_id=user.id, school_id=school.id, role=role, status="active"))
    db.flush()
    return user


def test_platform_users_account_categories_exclude_owner(db_session, client):
    school = School(name="账号分类学校", code="ACCOUNT_FILTER_SCHOOL", status="active")
    db_session.add(school)
    db_session.flush()
    super_user = make_user(db_session, "filter_owner", super_admin=True)
    server_user = make_user(db_session, "filter_server", platform=True)
    school_owner = make_user(db_session, "filter_school_owner", membership=(school, "owner"))
    school_admin = make_user(db_session, "filter_school_admin", membership=(school, "admin"))
    teacher = make_user(db_session, "filter_teacher", membership=(school, "teacher"))
    student = make_user(db_session, "filter_student", membership=(school, "student"))
    plain = make_user(db_session, "filter_plain")
    db_session.commit()

    login = client.post(
        "/auth/login", json={"username": "filter_owner", "password": "Password123!"}
    )
    assert login.status_code == 200, login.text

    def usernames(category=None):
        suffix = f"&category={category}" if category else ""
        response = client.get(f"/platform/users?limit=200{suffix}")
        assert response.status_code == 200, response.text
        return {item["username"] for item in response.json()["users"]}

    assert usernames() == {
        user.username
        for user in (super_user, server_user, school_owner, school_admin, teacher, student, plain)
    }
    assert usernames("server_admin") == {"filter_server"}
    assert usernames("school_admin") == {"filter_school_admin"}
    assert usernames("ordinary") == {"filter_teacher", "filter_student", "filter_plain"}
    categorized = usernames("server_admin") | usernames("school_admin") | usernames("ordinary")
    assert "filter_owner" not in categorized
    assert "filter_school_owner" not in categorized
    assert client.get("/platform/users?category=unknown").status_code == 422
