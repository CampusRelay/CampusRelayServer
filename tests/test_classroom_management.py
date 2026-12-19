from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select

from app.auth.security import hash_password
from app.database import get_db
from app.main import app
from app.models import Classroom, ClassroomCreationRequest, ClassroomMembership, PlatformAdmin, School, SchoolMembership, User


@pytest.fixture
def client(db_session):
    app.dependency_overrides.clear()

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app, base_url="https://testserver") as test_client:
        yield test_client
    app.dependency_overrides.clear()


def make_school_and_user(db, username, role="owner"):
    school = School(name=f"班级管理测试学校_{username}", code=f"CM_{username}", status="active")
    db.add(school)
    db.flush()
    user = User(username=username, password_hash=hash_password("StrongPassword123!"), display_name="测试用户", status="active")
    db.add(user)
    db.flush()
    db.add(SchoolMembership(user_id=user.id, school_id=school.id, role=role, status="active"))
    db.flush()
    return user, school


def login(client, username):
    response = client.post("/auth/login", json={"username": username, "password": "StrongPassword123!"})
    assert response.status_code == 200, response.text


def test_school_admin_can_directly_create_classroom(client, db_session):
    user, school = make_school_and_user(db_session, "class_owner")
    login(client, "class_owner")

    response = client.post("/school/classrooms", json={"class_name": "七年级一班"})

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "ok"
    classroom = db_session.get(Classroom, result["classroom_id"])
    assert classroom is not None and classroom.name == "七年级一班" and classroom.school_id == school.id
    membership = db_session.scalar(select(ClassroomMembership).where(ClassroomMembership.classroom_id == classroom.id, ClassroomMembership.user_id == user.id))
    assert membership is not None and membership.role == "teacher"
    assert db_session.scalar(select(func.count()).select_from(ClassroomCreationRequest)) == 0


def test_teacher_cannot_create_classroom(client, db_session):
    make_school_and_user(db_session, "class_teacher", role="teacher")
    login(client, "class_teacher")

    response = client.post("/school/classrooms", json={"class_name": "教师不能创建的班级"})

    assert response.status_code == 403


def test_duplicate_classroom_name_is_rejected(client, db_session):
    _, school = make_school_and_user(db_session, "class_duplicate_owner")
    db_session.add(Classroom(school_id=school.id, name="已存在班级", code="existing_class", status="active"))
    db_session.flush()
    login(client, "class_duplicate_owner")

    response = client.post("/school/classrooms", json={"class_name": "已存在班级"})

    assert response.status_code == 409


def test_invalid_classroom_name_is_rejected(client, db_session):
    make_school_and_user(db_session, "class_invalid_owner")
    login(client, "class_invalid_owner")

    response = client.post("/school/classrooms", json={"class_name": "   "})

    assert response.status_code == 422


def test_legacy_classroom_creation_request_endpoints_are_removed(client, db_session):
    admin = User(username="class_platform_admin", password_hash=hash_password("StrongPassword123!"), display_name="平台管理员", status="active")
    db_session.add(admin)
    db_session.flush()
    db_session.add(PlatformAdmin(user_id=admin.id, is_active=True))
    db_session.flush()
    login(client, "class_platform_admin")

    assert client.get("/platform/classroom-creation-requests").status_code == 404
    assert client.post("/platform/classroom-creation-requests/legacy/approve").status_code == 404
    assert client.post("/platform/classroom-creation-requests/legacy/reject", json={"reason": "test"}).status_code == 404
    assert client.get("/school/classroom-creation-requests/legacy").status_code == 404
