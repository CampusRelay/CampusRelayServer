import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.auth.security import hash_password
from app.database import get_db
from app.main import app
from app.models import (
    PlatformAdmin,
    School,
    SchoolMembership,
    SchoolRegistrationRequest,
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


def payload(**overrides):
    data = {
        "school_name": "新星实验学校",
        "district_code": "110101",
        "address": "星海路 1 号",
        "contact": "赵老师",
        "phone": "010-5550100",
        "username": "new_school_admin",
        "display_name": "赵校长",
        "password": "SchoolAdminPassword123!",
    }
    data.update(overrides)
    return data


def register_school(client, **overrides):
    response = client.post("/auth/school-register", json=payload(**overrides))
    assert response.status_code == 202, response.text
    return response.json()


def make_server_admin(db, username="school_reviewer"):
    user = User(
        username=username,
        password_hash=hash_password("ReviewerPassword123!"),
        display_name="服务器管理员",
        status="active",
    )
    db.add(user)
    db.flush()
    db.add(PlatformAdmin(user_id=user.id, is_active=True, is_super_admin=False))
    db.flush()
    return user


def login_reviewer(client, username="school_reviewer"):
    response = client.post(
        "/auth/login",
        json={"username": username, "password": "ReviewerPassword123!"},
    )
    assert response.status_code == 200, response.text


def test_school_registration_creates_pending_request_only(db_session, client):
    data = register_school(client)
    assert data["status"] == "pending"
    row = db_session.scalar(
        select(SchoolRegistrationRequest).where(
            SchoolRegistrationRequest.request_id == data["request_id"]
        )
    )
    assert row is not None
    assert row.status == "pending"
    assert row.password_hash is not None
    assert row.password_hash != "SchoolAdminPassword123!"
    assert db_session.scalar(select(User).where(User.username == "new_school_admin")) is None
    assert db_session.scalar(select(School).where(School.name == "新星实验学校")) is None

    status = client.get(f"/auth/school-registration-status/{data['request_id']}")
    assert status.status_code == 200
    result = status.json()
    assert result["status"] == "pending"
    assert result["school_code"] is None
    assert result["postcode"] == "100010"
    assert "password_hash" not in result
    assert row.address == "北京市东城区星海路 1 号"


def test_school_registration_rejects_duplicate_username(db_session, client):
    existing = User(
        username="taken_school_admin",
        password_hash=hash_password("ExistingPassword123!"),
        display_name="已存在用户",
        status="active",
    )
    db_session.add(existing)
    db_session.commit()
    response = client.post(
        "/auth/school-register",
        json=payload(username="taken_school_admin"),
    )
    assert response.status_code == 409

    first = register_school(client)
    second = client.post("/auth/school-register", json=payload())
    assert first["request_id"]
    assert second.status_code == 409


def test_server_admin_approves_school_registration(db_session, client):
    reviewer = make_server_admin(db_session)
    db_session.commit()
    submitted = register_school(client)
    request_id = submitted["request_id"]
    login_reviewer(client)

    pending = client.get("/platform/school-registration-requests")
    assert pending.status_code == 200, pending.text
    assert pending.json()["total"] == 1
    assert pending.json()["requests"][0]["request_id"] == request_id
    approved = client.post(
        f"/platform/school-registration-requests/{request_id}/approve"
    )
    assert approved.status_code == 200, approved.text
    result = approved.json()
    assert result["school_code"] == "SCH-10001001"

    row = db_session.scalar(
        select(SchoolRegistrationRequest).where(
            SchoolRegistrationRequest.request_id == request_id
        )
    )
    assert row is not None
    assert row.status == "approved"
    assert row.password_hash is None
    assert row.reviewed_by_user_id == reviewer.id
    school = db_session.get(School, row.school_id)
    assert school is not None
    assert school.name == "新星实验学校"
    assert school.code == result["school_code"]
    assert school.status == "active"
    admin = db_session.get(User, row.user_id)
    assert admin is not None
    assert admin.username == "new_school_admin"
    membership = db_session.scalar(
        select(SchoolMembership).where(
            SchoolMembership.user_id == admin.id,
            SchoolMembership.school_id == school.id,
        )
    )
    assert membership is not None
    assert membership.role == "admin"
    assert membership.status == "active"

    second_approve = client.post(
        f"/platform/school-registration-requests/{request_id}/approve"
    )
    assert second_approve.status_code == 409
    client.post("/auth/logout")
    logged_in = client.post(
        "/auth/login",
        json={"username": "new_school_admin", "password": "SchoolAdminPassword123!"},
    )
    assert logged_in.status_code == 200, logged_in.text
    me = client.get("/auth/me").json()
    assert me["active_school"]["school_id"] == school.id
    assert me["active_school"]["role"] == "admin"
    assert me["active_school"]["school_code"] == school.code
    assert me["schools"][0]["school_code"] == school.code


def test_server_admin_can_reject_school_registration(db_session, client):
    make_server_admin(db_session)
    db_session.commit()
    submitted = register_school(client)
    request_id = submitted["request_id"]
    login_reviewer(client)
    response = client.post(
        f"/platform/school-registration-requests/{request_id}/reject",
        json={"reason": "学校信息需要核实"},
    )
    assert response.status_code == 200, response.text
    row = db_session.scalar(
        select(SchoolRegistrationRequest).where(
            SchoolRegistrationRequest.request_id == request_id
        )
    )
    assert row is not None
    assert row.status == "rejected"
    assert row.password_hash is None
    assert row.review_note == "学校信息需要核实"
    assert row.school_id is None
    assert row.user_id is None
    status = client.get(f"/auth/school-registration-status/{request_id}").json()
    assert status["status"] == "rejected"
    assert status["review_note"] == "学校信息需要核实"


def test_school_registration_review_requires_platform_admin(db_session, client):
    school = School(name="权限测试学校", code="PERMISSION_SCHOOL", status="active")
    db_session.add(school)
    db_session.flush()
    user = User(
        username="plain_teacher",
        password_hash=hash_password("TeacherPassword123!"),
        display_name="普通教师",
        status="active",
    )
    db_session.add(user)
    db_session.flush()
    db_session.add(
        SchoolMembership(
            user_id=user.id, school_id=school.id, role="teacher", status="active"
        )
    )
    db_session.commit()
    response = client.post(
        "/auth/login",
        json={"username": "plain_teacher", "password": "TeacherPassword123!"},
    )
    assert response.status_code == 200, response.text
    assert client.get("/platform/school-registration-requests").status_code == 403


def test_school_registration_validation_and_unknown_status(db_session, client):
    response = client.post("/auth/school-register", json=payload(password="123"))
    assert response.status_code == 422
    unknown = client.get("/auth/school-registration-status/missing-request")
    assert unknown.status_code == 404


def test_registration_regions_include_district_postcode(client):
    response = client.get("/auth/registration-regions")
    assert response.status_code == 200, response.text
    regions = response.json()["regions"]
    assert len(regions) > 2000
    dongcheng = next(item for item in regions if item["code"] == "110101")
    assert dongcheng["zipCode"] == "100010"
    assert dongcheng["provinceCode"] == "11"


def test_school_registration_rejects_unknown_district(client):
    response = client.post("/auth/school-register", json=payload(district_code="999999"))
    assert response.status_code == 422


def test_school_code_uses_max_sequence_plus_one(db_session, client):
    make_server_admin(db_session, username="sequence_reviewer")
    db_session.add_all([
        School(name="同邮编学校一", code="SCH-10001001", status="active"),
        School(name="同邮编学校三", code="SCH-10001003", status="active"),
        School(name="另一个邮编", code="SCH-10001009X", status="active"),
    ])
    db_session.commit()
    submitted = register_school(client)
    login_reviewer(client, username="sequence_reviewer")
    request_id = submitted["request_id"]
    approved = client.post(f"/platform/school-registration-requests/{request_id}/approve")
    assert approved.status_code == 200, approved.text
    assert approved.json()["school_code"] == "SCH-10001004"


def test_school_code_rejects_when_sequence_exhausted(db_session):
    from fastapi import HTTPException
    from app.routers.school_registration import generate_school_code

    db_session.add(School(name="占满顺序号", code="SCH-10001099", status="active"))
    db_session.flush()
    with pytest.raises(HTTPException) as error:
        generate_school_code(db_session, "100010")
    assert error.value.status_code == 409