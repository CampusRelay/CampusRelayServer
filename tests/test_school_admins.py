import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.auth.security import hash_password, verify_password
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


def make_user(db, username, password="StrongPassword123!", display_name=None):
    user = User(username=username, password_hash=hash_password(password), display_name=display_name or username, status="active")
    db.add(user)
    db.flush()
    return user


def make_school(db, name, code):
    school = School(name=name, code=code, status="active")
    db.add(school)
    db.flush()
    return school


def join(db, user, school, role):
    membership = SchoolMembership(user_id=user.id, school_id=school.id, role=role, status="active")
    db.add(membership)
    db.flush()
    return membership


def login(client, username, password="StrongPassword123!"):
    response = client.post("/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text
    return response


def make_platform_admin(db):
    user = make_user(db, "school_admin_test_operator", display_name="测试服务器管理员")
    db.add(PlatformAdmin(user_id=user.id, is_active=True))
    db.flush()
    return user


def test_school_admins_are_platform_admin_only(client, db_session):
    school = make_school(db_session, "拒绝访问学校", "SA_DENY")
    owner = make_user(db_session, "school_admin_denied_owner")
    join(db_session, owner, school, "owner")
    login(client, owner.username)

    assert client.get("/platform/school-admins").status_code == 403


def test_platform_admin_lists_school_admins_across_schools(client, db_session):
    first = make_school(db_session, "第一学校", "SA_ONE")
    second = make_school(db_session, "第二学校", "SA_TWO")
    first_owner = make_user(db_session, "sa_owner_one")
    second_admin = make_user(db_session, "sa_admin_two")
    teacher = make_user(db_session, "sa_plain_teacher")
    join(db_session, first_owner, first, "owner")
    join(db_session, second_admin, second, "admin")
    join(db_session, teacher, first, "teacher")
    make_platform_admin(db_session)
    login(client, "school_admin_test_operator")

    response = client.get("/platform/school-admins")

    assert response.status_code == 200, response.text
    data = response.json()
    assert data["total"] == 2
    assert {item["school_name"] for item in data["admins"]} == {"第一学校", "第二学校"}
    assert "sa_plain_teacher" not in {item["username"] for item in data["admins"]}


def test_add_existing_teacher_as_school_admin(client, db_session):
    school = make_school(db_session, "提升学校", "SA_PROMOTE")
    teacher = make_user(db_session, "sa_to_promote")
    join(db_session, teacher, school, "teacher")
    make_platform_admin(db_session)
    login(client, "school_admin_test_operator")

    response = client.post("/platform/school-admins", json={"school_id": school.id, "username": "sa_to_promote"})

    assert response.status_code == 201, response.text
    assert response.json()["created"] is False
    membership = db_session.scalar(select(SchoolMembership).where(SchoolMembership.user_id == teacher.id, SchoolMembership.school_id == school.id))
    assert membership is not None and membership.role == "admin" and membership.status == "active"


def test_add_new_school_admin_and_log_in(client, db_session):
    school = make_school(db_session, "新管理员学校", "SA_NEW")
    make_platform_admin(db_session)
    login(client, "school_admin_test_operator")

    response = client.post("/platform/school-admins", json={"school_id": school.id, "username": "sa_new_owner", "display_name": "新学校管理员", "password": "BrandNewPassword123!"})

    assert response.status_code == 201, response.text
    assert response.json()["created"] is True
    new_user = db_session.scalar(select(User).where(User.username == "sa_new_owner"))
    assert new_user is not None and verify_password("BrandNewPassword123!", new_user.password_hash)
    membership = db_session.scalar(select(SchoolMembership).where(SchoolMembership.user_id == new_user.id, SchoolMembership.school_id == school.id))
    assert membership is not None and membership.role == "admin"
    login(client, "sa_new_owner", "BrandNewPassword123!")
    assert client.get("/auth/me").json()["active_school"]["school_id"] == school.id


def test_cannot_remove_last_school_admin(client, db_session):
    school = make_school(db_session, "最后管理员学校", "SA_LAST")
    owner = make_user(db_session, "sa_last_owner")
    membership = join(db_session, owner, school, "owner")
    make_platform_admin(db_session)
    login(client, "school_admin_test_operator")

    response = client.delete(f"/platform/school-admins/{membership.id}")

    assert response.status_code == 400
    assert "至少" in response.json()["detail"]
    assert db_session.get(SchoolMembership, membership.id) is not None


def test_remove_admin_when_another_remains(client, db_session):
    school = make_school(db_session, "两个管理员学校", "SA_TWO_ADMINS")
    owner = make_user(db_session, "sa_keep_owner")
    extra = make_user(db_session, "sa_remove_admin")
    join(db_session, owner, school, "owner")
    membership = join(db_session, extra, school, "admin")
    make_platform_admin(db_session)
    login(client, "school_admin_test_operator")

    response = client.delete(f"/platform/school-admins/{membership.id}")

    assert response.status_code == 200, response.text
    assert db_session.get(SchoolMembership, membership.id) is None
    assert db_session.get(User, extra.id) is not None


def test_update_school_admin_profile_and_password(client, db_session):
    school = make_school(db_session, "修改信息学校", "SA_EDIT")
    admin = make_user(db_session, "sa_edit_old", password="OldPassword12345!")
    membership = join(db_session, admin, school, "admin")
    make_platform_admin(db_session)
    login(client, "school_admin_test_operator")

    response = client.patch(
        f"/platform/school-admins/{membership.id}",
        json={"username": "sa_edit_new", "display_name": "改名后的管理员", "password": "NewPassword12345!"},
    )

    assert response.status_code == 200, response.text
    db_session.refresh(admin)
    assert admin.username == "sa_edit_new"
    assert admin.display_name == "改名后的管理员"
    assert verify_password("NewPassword12345!", admin.password_hash)
    assert client.get("/auth/me").json()["user"]["username"] == "school_admin_test_operator"
