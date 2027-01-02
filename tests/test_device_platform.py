from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.auth.device import hash_device_secret
from app.auth.security import hash_password
from app.database import get_db
from app.main import app
from app.models import (
    AuditLog,
    Classroom,
    Device,
    DeviceBinding,
    DevicePolicy,
    DeviceTelemetry,
    School,
    SchoolAutoEnrollmentToken,
    SchoolMembership,
    User,
)
from app.routers import device_platform as platform_router
from app.routers import devices as devices_router
from app.services.device_enrollment import hash_auto_enrollment_token
from app.services.retention import purge_unclaimed_auto_devices

PASSWORD = "PlatformPassword123"


def _client(db_session):
    app.dependency_overrides.clear()

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    return TestClient(app, base_url="https://testserver")


def _setup_school(
    db_session,
    username="platform_admin",
    code="PLATFORM_SCHOOL",
    school_name="平台测试学校",
):
    admin = User(
        username=username,
        password_hash=hash_password(PASSWORD),
        display_name="平台管理员",
        status="active",
    )
    school = School(name=school_name, code=code, status="active")
    db_session.add_all([admin, school])
    db_session.flush()
    db_session.add(
        SchoolMembership(user_id=admin.id, school_id=school.id, role="admin", status="active")
    )
    classroom = Classroom(
        school_id=school.id,
        name="一年级",
        code=code + "-CLASS-1",
        status="active",
    )
    db_session.add(classroom)
    db_session.commit()
    return admin, school, classroom


def _login_and_select(client, school, username="platform_admin"):
    response = client.post("/auth/login", json={"username": username, "password": PASSWORD})
    assert response.status_code == 200, response.text
    response = client.post("/auth/select-school", json={"school_id": school.id})
    assert response.status_code == 200, response.text


def _issue_token(client, **payload):
    if payload:
        response = client.post("/school/devices/auto-enrollment-tokens", json=payload)
    else:
        response = client.post("/school/devices/auto-enrollment-tokens")
    assert response.status_code == 201, response.text
    return response.json()


def test_legacy_provision_without_client_type_still_binds(db_session):
    client = _client(db_session)
    try:
        _admin, school, classroom = _setup_school(db_session)
        _login_and_select(client, school)
        issued = client.post("/school/devices/enrollment-codes")
        assert issued.status_code == 200, issued.text
        code = issued.json()["code"]

        # 冻结的 v1 请求：不带 client_type
        response = client.post(
            "/devices/provision",
            json={"enrollment_code": code, "class_name": "一年级"},
        )
        assert response.status_code == 201, response.text
        data = response.json()
        for key in (
            "device_id",
            "configured",
            "school_id",
            "school_name",
            "school_address",
            "classroom_id",
            "classroom_name",
            "bound_at",
            "serial_number",
            "name",
            "device_secret",
        ):
            assert key in data, key
        assert data["configured"] is True
        assert data["classroom_name"] == "一年级"
        assert data["client_type"] == "campusrelay_client"
        assert data["registration_source"] == "enrollment_code"

        db_session.expire_all()
        device = db_session.get(Device, data["device_id"])
        assert device is not None
        assert device.client_type == "campusrelay_client"
        assert device.registration_source == "enrollment_code"
        assert device.auto_enrollment_token_id is None
        assert device.reported_name is None
        assert device.claimed_at is None
        assert device.claimed_by_user_id is None
        assert device.enrollment_school_id == school.id
        binding = db_session.scalar(
            select(DeviceBinding).where(
                DeviceBinding.device_id == device.id,
                DeviceBinding.unbound_at.is_(None),
            )
        )
        assert binding is not None and binding.classroom_id == classroom.id

        headers = {"Authorization": f"Bearer {data['device_secret']}"}
        config = client.get(f"/devices/{device.id}/configuration", headers=headers)
        assert config.status_code == 200
        assert config.json()["configured"] is True
    finally:
        app.dependency_overrides.clear()


def test_provision_accepts_client_type_and_listing_exposes_new_fields(db_session):
    client = _client(db_session)
    try:
        _admin, school, classroom = _setup_school(db_session)
        _login_and_select(client, school)
        issued = client.post("/school/devices/enrollment-codes")
        code = issued.json()["code"]

        for bad_client_type in ("unknown_client", "classwidgets", ""):
            bad = client.post(
                "/devices/provision",
                json={
                    "enrollment_code": code,
                    "class_name": "一年级",
                    "client_type": bad_client_type,
                },
            )
            assert bad.status_code == 422, (bad_client_type, bad.text)

        response = client.post(
            "/devices/provision",
            json={
                "enrollment_code": code,
                "class_name": "一年级",
                "client_type": "classwidgets_plugin",
            },
        )
        assert response.status_code == 201, response.text
        data = response.json()
        assert data["client_type"] == "classwidgets_plugin"
        assert data["registration_source"] == "enrollment_code"

        db_session.expire_all()
        device = db_session.get(Device, data["device_id"])
        assert device.client_type == "classwidgets_plugin"
        assert device.registration_source == "enrollment_code"

        listing = client.get("/school/devices")
        assert listing.status_code == 200, listing.text
        assert listing.json()["total"] == 1
        item = listing.json()["devices"][0]
        for key in (
            "client_type",
            "registration_source",
            "auto_enrollment_token_id",
            "reported_name",
            "claimed_at",
            "claimed_by_user_id",
            "pending_claim",
            "latest_telemetry",
            "policy",
            "policy_revision",
        ):
            assert key in item, key
        assert item["client_type"] == "classwidgets_plugin"
        assert item["registration_source"] == "enrollment_code"
        assert item["auto_enrollment_token_id"] is None
        assert item["reported_name"] is None
        assert item["claimed_at"] is None
        assert item["claimed_by_user_id"] is None
        assert item["pending_claim"] is False
        assert item["latest_telemetry"] is None
        assert item["policy"] == {}
        assert item["policy_revision"] == 0
        assert item["classroom_id"] == classroom.id
    finally:
        app.dependency_overrides.clear()


def test_auto_enrollment_token_lifecycle_and_storage(db_session):
    client = _client(db_session)
    try:
        _admin, school, _classroom = _setup_school(db_session)
        _login_and_select(client, school)

        created = client.post(
            "/school/devices/auto-enrollment-tokens", json={"name": "高一新生"}
        )
        assert created.status_code == 201, created.text
        data = created.json()
        raw = data["token"]
        assert len(raw) == 6 and raw.isascii() and raw.isalnum() and raw.isupper()
        assert any(ch.isalpha() for ch in raw) and any(ch.isdigit() for ch in raw)
        assert data["name"] == "高一新生"
        assert data["daily_limit"] == 10
        assert data["school_id"] == school.id
        expires_at = datetime.fromisoformat(data["expires_at"])
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        delta = expires_at - datetime.now(timezone.utc)
        assert timedelta(days=6, hours=23) < delta <= timedelta(days=7, minutes=1)

        db_session.expire_all()
        row = db_session.scalar(select(SchoolAutoEnrollmentToken))
        assert row is not None
        assert row.token_hash == hash_auto_enrollment_token(raw)
        assert row.token_hash != raw and len(row.token_hash) == 64
        assert row.daily_limit == 10
        assert row.revoked_at is None and row.last_used_at is None
        assert row.created_by_user_id is not None

        listed = client.get("/school/devices/auto-enrollment-tokens")
        assert listed.status_code == 200, listed.text
        payload = listed.json()
        assert payload["total"] == 1
        item = payload["tokens"][0]
        assert "token" not in item and "token_hash" not in item
        assert raw not in listed.text
        assert item["status"] == "active"
        assert item["expired"] is False and item["revoked"] is False
        assert item["daily_limit"] == 10

        # 过期后列表标记 expired
        row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db_session.commit()
        expired_list = client.get("/school/devices/auto-enrollment-tokens").json()
        expired_item = expired_list["tokens"][0]
        assert expired_item["expired"] is True
        assert expired_item["status"] == "expired"

        # 新令牌吊销后列表标记 revoked
        second = _issue_token(client, name="第二个令牌")
        revoked = client.delete(f"/school/devices/auto-enrollment-tokens/{second['id']}")
        assert revoked.status_code == 200, revoked.text
        assert revoked.json()["revoked_at"] is not None
        revoked_list = client.get("/school/devices/auto-enrollment-tokens").json()
        revoked_item = next(item for item in revoked_list["tokens"] if item["id"] == second["id"])
        assert revoked_item["revoked"] is True
        assert revoked_item["status"] == "revoked"
        assert raw not in client.get("/school/devices/auto-enrollment-tokens").text

        # 重复吊销幂等
        again = client.delete(f"/school/devices/auto-enrollment-tokens/{second['id']}")
        assert again.status_code == 200

        # 跨校/不存在返回 404
        assert client.delete("/school/devices/auto-enrollment-tokens/999999").status_code == 404

        db_session.expire_all()
        actions = {log.action for log in db_session.scalars(select(AuditLog)).all()}
        assert "生成自动接入令牌" in actions
        assert "吊销自动接入令牌" in actions
        audit = db_session.scalar(
            select(AuditLog).where(AuditLog.action == "生成自动接入令牌")
        )
        assert audit is not None and audit.actor_user_id is not None
        assert audit.school_id == school.id
        assert raw not in audit.detail
    finally:
        app.dependency_overrides.clear()


def test_auto_provision_device_pending_claim_bind_and_configuration_guard(db_session, monkeypatch):
    notifications = []
    monkeypatch.setattr(
        devices_router,
        "notify_device",
        lambda device_id, data: notifications.append((device_id, data)),
    )
    client = _client(db_session)
    try:
        admin, school, classroom = _setup_school(db_session)
        _login_and_select(client, school)
        issued = _issue_token(client, name="自动接入")
        raw = issued["token"]

        response = client.post(
            "/devices/auto-provision",
            json={
                "enrollment_token": raw.lower(),
                "reported_name": "高三(1)班一体机",
                "client_type": "classwidgets_plugin",
            },
        )
        assert response.status_code == 201, response.text
        data = response.json()
        assert data["configured"] is False
        assert data["registration_source"] == "auto"
        assert data["client_type"] == "classwidgets_plugin"
        assert data["school_id"] == school.id
        assert data["school_name"] == "平台测试学校"
        assert "待认领" in data["name"]
        assert data["device_secret"].startswith("crdev_")
        assert data["serial_number"]
        assert "classroom_id" not in data or data.get("classroom_id") is None
        device_id = data["device_id"]

        db_session.expire_all()
        device = db_session.get(Device, device_id)
        assert device is not None
        assert device.status == "active"
        assert device.registration_source == "auto"
        assert device.enrollment_school_id == school.id
        assert device.auto_enrollment_token_id == issued["id"]
        assert device.reported_name == "高三(1)班一体机"
        assert device.name == data["name"]
        assert device.claimed_at is None and device.claimed_by_user_id is None
        assert device.secret_hash and device.secret_hash != data["device_secret"]
        assert (
            db_session.scalar(
                select(func.count())
                .select_from(DeviceBinding)
                .where(DeviceBinding.device_id == device_id)
            )
            == 0
        )
        token_row = db_session.get(SchoolAutoEnrollmentToken, issued["id"])
        assert token_row.last_used_at is not None
        assert token_row.token_hash == hash_auto_enrollment_token(raw)
        token_actions = {
            log.action for log in db_session.scalars(select(AuditLog)).all()
        }
        assert "自动接入" in token_actions

        # 未认领设备出现在学校设备列表
        listing = client.get("/school/devices").json()
        assert listing["total"] == 1
        item = listing["devices"][0]
        assert item["id"] == device_id
        assert item["pending_claim"] is True
        assert item["classroom_id"] is None and item["classroom_name"] is None
        assert item["registration_source"] == "auto"
        assert item["client_type"] == "classwidgets_plugin"
        assert item["reported_name"] == "高三(1)班一体机"
        assert item["auto_enrollment_token_id"] == issued["id"]
        assert item["claimed_at"] is None and item["claimed_by_user_id"] is None
        assert item["latest_telemetry"] is None
        assert item["policy"] == {} and item["policy_revision"] == 0

        headers = {"Authorization": f"Bearer {data['device_secret']}"}
        config = client.get(f"/devices/{device_id}/configuration", headers=headers)
        assert config.status_code == 200, config.text
        assert config.json()["configured"] is False
        assert config.json()["classroom_id"] is None
        forbidden = client.put(
            f"/devices/{device_id}/configuration",
            headers=headers,
            json={"class_name": "一年级"},
        )
        assert forbidden.status_code == 403, forbidden.text
        assert "管理员" in forbidden.json()["detail"]
        db_session.expire_all()
        assert (
            db_session.scalar(
                select(func.count())
                .select_from(DeviceBinding)
                .where(DeviceBinding.device_id == device_id)
            )
            == 0
        )

        # 管理员认领绑定
        bound = client.post(
            f"/school/devices/{device_id}/bind", json={"classroom_id": classroom.id}
        )
        assert bound.status_code == 200, bound.text
        assert (device_id, {"type": "configuration_changed"}) in notifications
        db_session.expire_all()
        device = db_session.get(Device, device_id)
        assert device.claimed_at is not None
        assert device.claimed_by_user_id == admin.id
        listing = client.get("/school/devices").json()
        assert listing["total"] == 1
        item = listing["devices"][0]
        assert item["id"] == device_id
        assert item["pending_claim"] is False
        assert item["classroom_id"] == classroom.id
        assert item["classroom_name"] == "一年级"
        assert item["claimed_by_user_id"] == admin.id
        assert item["claimed_at"] is not None

        # 认领后仍禁止设备自行换班
        still_forbidden = client.put(
            f"/devices/{device_id}/configuration",
            headers=headers,
            json={"class_name": "二年级"},
        )
        assert still_forbidden.status_code == 403
        assert client.get(f"/devices/{device_id}/configuration", headers=headers).json()["configured"] is True
    finally:
        app.dependency_overrides.clear()


def test_auto_provision_legacy_defaults_and_secret_not_reused(db_session):
    client = _client(db_session)
    try:
        _admin, school, _classroom = _setup_school(db_session)
        _login_and_select(client, school)
        issued = _issue_token(client)

        first = client.post("/devices/auto-provision", json={"enrollment_token": issued["token"]})
        assert first.status_code == 201, first.text
        second = client.post(
            "/devices/auto-provision",
            json={"enrollment_token": issued["token"], "client_type": "classwidgets_plugin"},
        )
        assert second.status_code == 201, second.text

        first_data = first.json()
        second_data = second.json()
        assert first_data["client_type"] == "campusrelay_client"
        assert second_data["client_type"] == "classwidgets_plugin"
        assert first_data["registration_source"] == "auto"
        assert first_data["device_id"] != second_data["device_id"]
        assert first_data["device_secret"] != second_data["device_secret"]
        assert first_data["serial_number"] != second_data["serial_number"]
        assert "name" in first_data and first_data["name"]

        # 第二次响应只返回自己的密钥，不泄露第一台设备密钥
        assert first_data["device_secret"] not in second.text

        db_session.expire_all()
        first_device = db_session.get(Device, first_data["device_id"])
        second_device = db_session.get(Device, second_data["device_id"])
        assert first_device.client_type == "campusrelay_client"
        assert second_device.client_type == "classwidgets_plugin"
        assert first_device.reported_name is None
        assert second_device.reported_name is None
        assert instance_count(Device, db_session) == 2
    finally:
        app.dependency_overrides.clear()


def instance_count(model, db_session):
    return db_session.scalar(select(func.count()).select_from(model))


def test_auto_provision_daily_limit_includes_deleted_devices_and_resets(db_session):
    client = _client(db_session)
    try:
        _admin, school, _classroom = _setup_school(db_session)
        _login_and_select(client, school)
        issued = _issue_token(client)
        raw = issued["token"]

        created = []
        for index in range(10):
            response = client.post(
                "/devices/auto-provision",
                json={"enrollment_token": raw, "reported_name": f"设备{index}"},
            )
            assert response.status_code == 201, (index, response.text)
            created.append(response.json())
        assert len({item["device_id"] for item in created}) == 10
        assert len({item["device_secret"] for item in created}) == 10

        blocked = client.post(
            "/devices/auto-provision",
            json={"enrollment_token": raw, "reported_name": "第十一台"},
        )
        assert blocked.status_code == 429, blocked.text
        assert "Retry-After" in blocked.headers
        assert (
            db_session.scalar(
                select(func.count())
                .select_from(Device)
                .where(Device.registration_source == "auto")
            )
            == 10
        )

        # 软删除注册记录后仍占用当日配额
        first = db_session.get(Device, created[0]["device_id"])
        first.status = "deleted"
        db_session.commit()
        still_blocked = client.post(
            "/devices/auto-provision", json={"enrollment_token": raw}
        )
        assert still_blocked.status_code == 429, still_blocked.text

        # 把注册时间移到北京时间前一天，配额重置
        old = datetime.now(timezone.utc) - timedelta(days=2)
        for device in db_session.scalars(
            select(Device).where(Device.registration_source == "auto")
        ).all():
            device.created_at = old
        db_session.commit()
        allowed = client.post("/devices/auto-provision", json={"enrollment_token": raw})
        assert allowed.status_code == 201, allowed.text
    finally:
        app.dependency_overrides.clear()


def test_auto_provision_rejects_expired_revoked_and_unknown_tokens(db_session):
    client = _client(db_session)
    try:
        _admin, school, _classroom = _setup_school(db_session)
        _login_and_select(client, school)

        expired = _issue_token(client, name="过期令牌")
        row = db_session.get(SchoolAutoEnrollmentToken, expired["id"])
        row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db_session.commit()
        response = client.post(
            "/devices/auto-provision", json={"enrollment_token": expired["token"]}
        )
        assert response.status_code == 400, response.text
        assert response.json()["detail"] == "自动接入令牌无效、已过期或已吊销"
        assert instance_count(Device, db_session) == 0

        revoked = _issue_token(client, name="吊销令牌")
        assert (
            client.delete(f"/school/devices/auto-enrollment-tokens/{revoked['id']}").status_code
            == 200
        )
        response = client.post(
            "/devices/auto-provision", json={"enrollment_token": revoked["token"]}
        )
        assert response.status_code == 400
        assert response.json()["detail"] == "自动接入令牌无效、已过期或已吊销"
        assert instance_count(Device, db_session) == 0

        unknown = "ZZZZZ9"
        response = client.post(
            "/devices/auto-provision", json={"enrollment_token": unknown}
        )
        assert response.status_code == 400
        assert response.json()["detail"] == "自动接入令牌无效、已过期或已吊销"
        assert instance_count(Device, db_session) == 0
        # 不返回任何已有设备密钥
        assert "device_secret" not in response.json()
    finally:
        app.dependency_overrides.clear()


def test_auto_enrollment_token_rejects_legacy_and_non_mixed_formats(db_session):
    client = _client(db_session)
    try:
        for bad in ("cr_auto_" + "A" * 40, "123456", "ABCDEF", "ABC12"):
            response = client.post(
                "/devices/auto-provision", json={"enrollment_token": bad}
            )
            assert response.status_code == 422, (bad, response.status_code, response.text)
    finally:
        app.dependency_overrides.clear()

def test_auto_provision_failed_tokens_are_rate_limited(db_session):
    client = _client(db_session)
    try:
        _admin, school, _classroom = _setup_school(db_session)
        _login_and_select(client, school)
        unknown = "YYYYY8"
        for _ in range(5):
            response = client.post(
                "/devices/auto-provision", json={"enrollment_token": unknown}
            )
            assert response.status_code == 400, response.text
            assert response.json()["detail"] == "自动接入令牌无效、已过期或已吊销"
        blocked = client.post(
            "/devices/auto-provision", json={"enrollment_token": unknown}
        )
        assert blocked.status_code == 429, blocked.text
        assert "Retry-After" in blocked.headers
        assert instance_count(Device, db_session) == 0
    finally:
        app.dependency_overrides.clear()


def test_bind_rejects_device_from_another_school(db_session):
    client = _client(db_session)
    try:
        _admin_a, school_a, classroom_a = _setup_school(
            db_session, username="school_a_admin", code="SCHOOL_A", school_name="A 学校"
        )
        _admin_b, school_b, classroom_b = _setup_school(
            db_session, username="school_b_admin", code="SCHOOL_B", school_name="B 学校"
        )
        _login_and_select(client, school_b, username="school_b_admin")
        issued = _issue_token(client)
        provisioned = client.post(
            "/devices/auto-provision", json={"enrollment_token": issued["token"]}
        )
        assert provisioned.status_code == 201, provisioned.text
        device_id = provisioned.json()["device_id"]

        # A 学校管理员不能把 B 学校设备绑定到 A 学校班级
        client.post("/auth/logout")
        _login_and_select(client, school_a, username="school_a_admin")
        assert client.get("/school/devices").json()["total"] == 0
        cross = client.post(
            f"/school/devices/{device_id}/bind", json={"classroom_id": classroom_a.id}
        )
        assert cross.status_code == 404, cross.text
        db_session.expire_all()
        assert (
            db_session.scalar(
                select(func.count())
                .select_from(DeviceBinding)
                .where(DeviceBinding.device_id == device_id)
            )
            == 0
        )
        device = db_session.get(Device, device_id)
        assert device.claimed_at is None and device.claimed_by_user_id is None

        # 设备所属学校管理员可以正常认领
        client.post("/auth/logout")
        _login_and_select(client, school_b, username="school_b_admin")
        own = client.post(
            f"/school/devices/{device_id}/bind", json={"classroom_id": classroom_b.id}
        )
        assert own.status_code == 200, own.text
        db_session.expire_all()
        binding = db_session.scalar(
            select(DeviceBinding).where(
                DeviceBinding.device_id == device_id,
                DeviceBinding.unbound_at.is_(None),
            )
        )
        assert binding is not None and binding.classroom_id == classroom_b.id
        # B 学校历史绑定设备仍可重新绑定（历史归属）
        assert client.post(f"/school/devices/{device_id}/unbind").status_code == 200
        rebind = client.post(
            f"/school/devices/{device_id}/bind", json={"classroom_id": classroom_b.id}
        )
        assert rebind.status_code == 200, rebind.text
    finally:
        app.dependency_overrides.clear()


def test_device_policy_validation_revision_audit_and_notification(db_session, monkeypatch):
    notifications = []
    monkeypatch.setattr(
        platform_router,
        "notify_device",
        lambda device_id, data: notifications.append((device_id, data)),
    )
    client = _client(db_session)
    try:
        admin, school, _classroom = _setup_school(db_session)
        _login_and_select(client, school)
        issued = _issue_token(client)
        provisioned = client.post(
            "/devices/auto-provision", json={"enrollment_token": issued["token"]}
        )
        assert provisioned.status_code == 201, provisioned.text
        device_id = provisioned.json()["device_id"]
        headers = {"Authorization": f"Bearer {provisioned.json()['device_secret']}"}

        # 无策略时 revision 0, policy {}
        empty = client.get(f"/devices/{device_id}/policy", headers=headers)
        assert empty.status_code == 200, empty.text
        assert empty.json() == {"status": "ok", "revision": 0, "policy": {}}
        assert (
            client.get(
                f"/devices/{device_id}/policy", headers={"Authorization": "Bearer wrong"}
            ).status_code
            == 401
        )
        admin_empty = client.get(f"/school/devices/{device_id}/policy")
        assert admin_empty.status_code == 200, admin_empty.text
        assert admin_empty.json()["revision"] == 0
        assert admin_empty.json()["policy"] == {}

        invalid_payloads = [
            {"policy": {"unknown_field": True}},
            {"policy": {"telemetry_interval_minutes": 0}},
            {"policy": {"telemetry_interval_minutes": 61}},
            {"policy": {"telemetry_interval_minutes": "15"}},
            {"policy": {"update_channel": "beta"}},
            {"policy": {"target_version": "not-a-version"}},
            {"policy": {"target_version": "1.2"}},
            {"policy": {"install_window_start": "24:00"}},
            {"policy": {"install_window_end": "12:60"}},
            {"policy": {"install_window_start": "9:00"}},
            {"policy": {"log_level": "warn"}},
            {"policy": {"auto_update_enabled": "not-a-bool"}},
            {"policy": {"target_version": "1.2.3", "extra": 1}},
            {"policy": []},
            {"policy": "stable"},
            {},
        ]
        for body in invalid_payloads:
            response = client.put(f"/school/devices/{device_id}/policy", json=body)
            assert response.status_code == 422, (body, response.status_code, response.text)
        assert client.get(f"/school/devices/{device_id}/policy").json()["revision"] == 0
        assert instance_count(DevicePolicy, db_session) == 0

        valid_policy = {
            "telemetry_interval_minutes": 15,
            "auto_update_enabled": True,
            "update_channel": "stable",
            "target_version": "1.4.0",
            "auto_install_enabled": False,
            "install_window_start": "22:00",
            "install_window_end": "05:30",
            "log_level": "debug",
            "diagnostics_upload_enabled": True,
        }
        first = client.put(
            f"/school/devices/{device_id}/policy", json={"policy": valid_policy}
        )
        assert first.status_code == 200, first.text
        body = first.json()
        assert body["status"] == "ok"
        assert body["revision"] == 1
        assert body["policy"] == valid_policy
        assert body["updated_by_user_id"] == admin.id
        device_policy = client.get(f"/devices/{device_id}/policy", headers=headers).json()
        assert device_policy == {"status": "ok", "revision": 1, "policy": valid_policy}

        second = client.put(
            f"/school/devices/{device_id}/policy",
            json={"policy": {"log_level": "info", "telemetry_interval_minutes": 60}},
        )
        assert second.status_code == 200, second.text
        assert second.json()["revision"] == 2
        assert second.json()["policy"] == {
            "log_level": "info",
            "telemetry_interval_minutes": 60,
        }
        third = client.put(f"/school/devices/{device_id}/policy", json={"policy": {}})
        assert third.status_code == 200, third.text
        assert third.json()["revision"] == 3
        assert third.json()["policy"] == {}

        db_session.expire_all()
        row = db_session.scalar(
            select(DevicePolicy).where(DevicePolicy.device_id == device_id)
        )
        assert row is not None
        assert row.revision == 3 and row.policy == {}
        assert row.updated_by_user_id == admin.id
        assert row.updated_at is not None

        audit = db_session.scalar(
            select(AuditLog)
            .where(AuditLog.action == "更新策略")
            .order_by(AuditLog.id.desc())
        )
        assert audit is not None
        assert "修订号 3" in audit.detail
        assert audit.actor_user_id == admin.id and audit.school_id == school.id

        sent = [data for target, data in notifications if target == device_id]
        assert sent == [
            {"type": "policy_changed", "revision": 1},
            {"type": "policy_changed", "revision": 2},
            {"type": "policy_changed", "revision": 3},
        ]
    finally:
        app.dependency_overrides.clear()


def test_device_telemetry_upload_history_listing_and_cross_school_isolation(db_session):
    client = _client(db_session)
    try:
        _admin, school, _classroom = _setup_school(db_session)
        _other_admin, other_school, _other_classroom = _setup_school(
            db_session, username="other_admin", code="OTHER_SCHOOL", school_name="其他学校"
        )
        _login_and_select(client, school)
        issued = _issue_token(client)
        provisioned = client.post(
            "/devices/auto-provision", json={"enrollment_token": issued["token"]}
        )
        assert provisioned.status_code == 201, provisioned.text
        device_id = provisioned.json()["device_id"]
        headers = {"Authorization": f"Bearer {provisioned.json()['device_secret']}"}
        payload = {
            "app_version": "1.5.0",
            "os_version": "Windows 11 24H2",
            "uptime_seconds": 3600,
            "ws_connected": True,
            "notifications_received": 42,
            "notifications_failed": 1,
            "update_status": "up_to_date",
            "pending_version": None,
            "policy_revision": 0,
        }
        first = client.post(
            f"/devices/{device_id}/telemetry", headers=headers, json=payload
        )
        assert first.status_code == 200, first.text
        report = first.json()["report"]
        assert report["device_id"] == device_id
        for key, value in payload.items():
            assert report[key] == value, key
        assert report["reported_at"] is not None

        assert (
            client.post(f"/devices/{device_id}/telemetry", json=payload).status_code
            == 401
        )
        assert (
            client.post(
                f"/devices/{device_id}/telemetry",
                headers={"Authorization": "Bearer wrong"},
                json=payload,
            ).status_code
            == 401
        )

        bad_fields = [
            {"uptime_seconds": -1},
            {"notifications_received": -1},
            {"notifications_failed": -1},
            {"policy_revision": -5},
            {"app_version": "x" * 31},
            {"os_version": "y" * 51},
            {"update_status": "z" * 31},
            {"pending_version": "v" * 31},
        ]
        for bad in bad_fields:
            response = client.post(
                f"/devices/{device_id}/telemetry",
                headers=headers,
                json={**payload, **bad},
            )
            assert response.status_code == 422, (bad, response.status_code, response.text)
        db_session.expire_all()
        assert instance_count(DeviceTelemetry, db_session) == 1

        second_payload = {
            **payload,
            "app_version": "1.6.0",
            "uptime_seconds": 7200,
            "ws_connected": False,
            "notifications_received": 60,
            "notifications_failed": 0,
            "update_status": "downloading",
            "pending_version": "1.6.0",
            "policy_revision": 1,
        }
        second = client.post(
            f"/devices/{device_id}/telemetry", headers=headers, json=second_payload
        )
        assert second.status_code == 200, second.text
        assert second.json()["report"]["app_version"] == "1.6.0"
        db_session.expire_all()
        assert instance_count(DeviceTelemetry, db_session) == 2

        listed = client.get("/school/device-telemetry")
        assert listed.status_code == 200, listed.text
        body = listed.json()
        assert body["status"] == "ok"
        assert body["total"] == 2
        reports = body["reports"]
        assert [item["app_version"] for item in reports] == ["1.6.0", "1.5.0"]
        assert reports[0]["device_name"] == provisioned.json()["name"]
        assert reports[0]["pending_version"] == "1.6.0"
        assert reports[0]["policy_revision"] == 1
        assert reports[0]["ws_connected"] is False
        assert reports[0]["online"] is False
        assert reports[0]["notifications_received"] == 60
        limited = client.get("/school/device-telemetry?limit=1")
        assert limited.status_code == 200
        assert limited.json()["total"] == 1
        assert len(limited.json()["reports"]) == 1
        assert limited.json()["reports"][0]["app_version"] == "1.6.0"

        listing = client.get("/school/devices").json()["devices"]
        device_item = next(item for item in listing if item["id"] == device_id)
        assert device_item["latest_telemetry"]["app_version"] == "1.6.0"
        assert device_item["latest_telemetry"]["id"] == second.json()["report"]["id"]
        assert device_item["latest_telemetry"]["policy_revision"] == 1

        # 其他学校管理员看不到本校遥测、设备与策略
        assert client.post("/auth/logout").status_code == 200
        _login_and_select(client, other_school, username="other_admin")
        assert client.get("/school/device-telemetry").json()["total"] == 0
        assert client.get("/school/devices").json()["total"] == 0
        assert client.get(f"/school/devices/{device_id}/policy").status_code == 404
        assert (
            client.put(
                f"/school/devices/{device_id}/policy",
                json={"policy": {"log_level": "info"}},
            ).status_code
            == 404
        )
    finally:
        app.dependency_overrides.clear()


def test_device_platform_endpoints_require_school_admin(db_session):
    client = _client(db_session)
    try:
        _admin, school, _classroom = _setup_school(db_session)
        teacher = User(
            username="platform_teacher",
            password_hash=hash_password(PASSWORD),
            display_name="普通教师",
            status="active",
        )
        db_session.add(teacher)
        db_session.flush()
        db_session.add(
            SchoolMembership(
                user_id=teacher.id, school_id=school.id, role="teacher", status="active"
            )
        )
        device = Device(
            serial_number="PLATFORM-PERM-DEVICE",
            name="权限测试设备",
            status="active",
            secret_hash=hash_device_secret("perm-device-secret"),
        )
        db_session.add(device)
        db_session.commit()

        assert (
            client.post(
                "/auth/login", json={"username": "platform_teacher", "password": PASSWORD}
            ).status_code
            == 200
        )
        assert (
            client.post("/auth/select-school", json={"school_id": school.id}).status_code
            == 200
        )
        assert (
            client.post(
                "/school/devices/auto-enrollment-tokens", json={"name": "应被拒绝"}
            ).status_code
            == 403
        )
        assert client.get("/school/devices/auto-enrollment-tokens").status_code == 403
        assert client.delete("/school/devices/auto-enrollment-tokens/1").status_code == 403
        assert client.get(f"/school/devices/{device.id}/policy").status_code == 403
        assert (
            client.put(
                f"/school/devices/{device.id}/policy", json={"policy": {}}
            ).status_code
            == 403
        )
        assert client.get("/school/device-telemetry").status_code == 403
    finally:
        app.dependency_overrides.clear()


def test_unclaimed_auto_devices_are_cleaned_up_after_72_hours(db_session):
    school = School(name="自动清理测试学校", code="AUTO_CLEANUP_SCHOOL", status="active")
    db_session.add(school)
    db_session.flush()
    classroom = Classroom(
        school_id=school.id, name="清理班", code="AUTO-CLEANUP-CLASS", status="active"
    )
    db_session.add(classroom)
    db_session.flush()
    now = datetime.now(timezone.utc)
    old = now - timedelta(hours=73)
    fresh = now - timedelta(hours=71)
    old_unbound = Device(
        serial_number="AUTO-OLD-UNBOUND",
        name="待认领旧设备",
        status="active",
        registration_source="auto",
        enrollment_school_id=school.id,
        created_at=old,
        updated_at=old,
    )
    old_bound = Device(
        serial_number="AUTO-OLD-BOUND",
        name="已认领旧设备",
        status="active",
        registration_source="auto",
        enrollment_school_id=school.id,
        created_at=old,
        updated_at=old,
    )
    fresh_unbound = Device(
        serial_number="AUTO-FRESH-UNBOUND",
        name="待认领新设备",
        status="active",
        registration_source="auto",
        enrollment_school_id=school.id,
        created_at=fresh,
        updated_at=fresh,
    )
    manual_old = Device(
        serial_number="MANUAL-OLD-UNBOUND",
        name="手工旧设备",
        status="active",
        registration_source="enrollment_code",
        created_at=old,
        updated_at=old,
    )
    db_session.add_all([old_unbound, old_bound, fresh_unbound, manual_old])
    db_session.flush()
    db_session.add(DeviceBinding(device_id=old_bound.id, classroom_id=classroom.id))
    db_session.commit()

    assert purge_unclaimed_auto_devices(db_session) == 1
    db_session.expire_all()
    removed = db_session.get(Device, old_unbound.id)
    assert removed is not None
    assert removed.status == "deleted"
    assert db_session.get(Device, old_bound.id).status == "active"
    assert db_session.get(Device, fresh_unbound.id).status == "active"
    assert db_session.get(Device, manual_old.id).status == "active"
