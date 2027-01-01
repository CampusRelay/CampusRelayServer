from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.auth.security import hash_password
from app.database import get_db
from app.main import app
from app.models import (
    Classroom,
    Device,
    PlatformAdmin,
    PluginBinding,
    PluginBindingCode,
    School,
    SchoolMembership,
    User,
)
from app.services.plugins import hash_bind_code


@pytest.fixture
def client(db_session):
    app.dependency_overrides.clear()

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app, base_url="https://testserver") as test_client:
        yield test_client
    app.dependency_overrides.clear()


def make_user(db, username, password="PluginPassword123", display_name=None):
    user = User(
        username=username,
        password_hash=hash_password(password),
        display_name=display_name or username,
        status="active",
    )
    db.add(user)
    db.flush()
    return user


def login(client, username, password="PluginPassword123"):
    response = client.post(
        "/auth/login", json={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text


@pytest.fixture
def platform_admin(db_session):
    user = make_user(db_session, "plugin_root", display_name="平台管理员")
    db_session.add(
        PlatformAdmin(user_id=user.id, is_active=True, is_super_admin=False)
    )
    db_session.commit()
    return user


@pytest.fixture
def school_admin(db_session):
    user = make_user(db_session, "plugin_school_admin", display_name="学校管理员")
    school = School(name="插件测试学校", code="PLUGIN_TEST_SCHOOL", status="active")
    db_session.add(school)
    db_session.flush()
    db_session.add(
        SchoolMembership(user_id=user.id, school_id=school.id, role="admin", status="active")
    )
    db_session.flush()
    classroom = Classroom(
        school_id=school.id, name="插件测试班级", code="PLUGIN_CLASS_01", status="active"
    )
    db_session.add(classroom)
    db_session.commit()
    return user, school, classroom


def create_plugin(client, slug="docs-site", name="文档站"):
    response = client.post(
        "/plugins",
        json={
            "slug": slug,
            "name": name,
            "description": "校园文档站点",
            "homepage_url": "https://docs.example.com",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def issue_code(client, plugin_id):
    response = client.post("/school/plugins/bind-codes", json={"plugin_id": plugin_id})
    assert response.status_code == 201, response.text
    return response.json()["code"]


def bind(client, code, instance_id="docs-instance-001", version="1.2.3", classroom_id=None):
    payload = {"code": code, "instance_id": instance_id, "version": version}
    if classroom_id is not None:
        payload["classroom_id"] = classroom_id
    return client.post("/plugins/bind", json=payload)


def test_register_plugin_requires_platform_admin(client, platform_admin, school_admin):
    login(client, "plugin_school_admin")
    response = client.post(
        "/plugins", json={"slug": "school-tool", "name": "学校工具"}
    )
    assert response.status_code == 403

    login(client, "plugin_root")
    created = create_plugin(client, slug="school-tool", name="学校工具")
    assert created["slug"] == "school-tool"
    assert created["status"] == "active"

    duplicate = client.post(
        "/plugins", json={"slug": "school-tool", "name": "学校工具"}
    )
    assert duplicate.status_code == 409

    listing = client.get("/plugins")
    assert listing.status_code == 200
    payload = listing.json()
    assert payload["total"] == 1
    assert payload["plugins"][0]["slug"] == "school-tool"
    assert payload["plugins"][0]["bindings"] == 0
    assert payload["heartbeat_interval"] == 30


def test_bind_and_heartbeat_flow(client, platform_admin, school_admin, db_session):
    login(client, "plugin_root")
    plugin = create_plugin(client)

    login(client, "plugin_school_admin")
    code = issue_code(client, plugin["plugin_id"])
    assert len(code) == 6

    response = bind(client, code)
    assert response.status_code == 200, response.text
    payload = response.json()
    token = payload["token"]
    assert token.startswith("crp_")
    assert payload["binding"]["status"] == "online"
    assert payload["school_name"] == "插件测试学校"
    assert payload["device_type"] == "plugin"
    assert payload["device_id"] == payload["binding"]["device_id"]

    device = db_session.get(Device, payload["device_id"])
    assert device is not None
    assert device.device_type == "plugin"
    assert device.status == "active"
    assert device.enrollment_school_id == payload["school_id"]
    assert payload["heartbeat_interval"] == 30

    # 令牌只存摘要，库里没有明文
    binding = db_session.scalar(select(PluginBinding).where(PluginBinding.id == payload["binding"]["binding_id"]))
    assert binding is not None
    assert token not in binding.token_hash
    assert binding.token_hint.startswith("crp_")
    assert binding.version == "1.2.3"

    beat = client.post(
        "/plugins/heartbeat",
        json={"version": "1.2.4"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert beat.status_code == 200, beat.text
    assert beat.json()["ok"] is True
    assert beat.json()["status"] == "online"
    assert beat.json()["school_id"] == binding.school_id

    me = client.get("/plugins/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["binding"]["instance_id"] == "docs-instance-001"
    assert me.json()["plugin"]["slug"] == "docs-site"


def test_bind_rejects_bad_or_reused_code(client, platform_admin, school_admin, db_session):
    login(client, "plugin_root")
    plugin = create_plugin(client)
    login(client, "plugin_school_admin")
    code = issue_code(client, plugin["plugin_id"])

    invalid = bind(client, "AAAAAA")
    assert invalid.status_code == 401

    ok = bind(client, code)
    assert ok.status_code == 200

    reused = bind(client, code, instance_id="docs-instance-002")
    assert reused.status_code == 409
    assert "已被使用" in reused.json()["detail"]


def test_expired_code_is_rejected(client, platform_admin, school_admin, db_session):
    login(client, "plugin_root")
    plugin = create_plugin(client)
    login(client, "plugin_school_admin")
    code = issue_code(client, plugin["plugin_id"])

    row = db_session.scalar(
        select(PluginBindingCode).where(PluginBindingCode.code_hash == hash_bind_code(code))
    )
    assert row is not None
    row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db_session.commit()

    response = bind(client, code)
    assert response.status_code == 409
    assert "已过期" in response.json()["detail"]


def test_code_attempts_limit(client, platform_admin, school_admin):
    login(client, "plugin_root")
    plugin = create_plugin(client)
    login(client, "plugin_school_admin")

    # 先让一个实例正常绑定，之后拿同一个实例反复换令牌，每次都会被拒但计一次尝试
    assert bind(client, issue_code(client, plugin["plugin_id"])).status_code == 200
    code = issue_code(client, plugin["plugin_id"])

    for _ in range(5):
        response = bind(client, code, instance_id="docs-instance-001")
        assert response.status_code == 409
        assert "已绑定" in response.json()["detail"]

    blocked = bind(client, code, instance_id="docs-instance-001")
    assert blocked.status_code == 409
    assert "次数过多" in blocked.json()["detail"]


def test_duplicate_instance_binding_rejected(client, platform_admin, school_admin):
    login(client, "plugin_root")
    plugin = create_plugin(client)
    login(client, "plugin_school_admin")
    first_code = issue_code(client, plugin["plugin_id"])
    assert bind(client, first_code, instance_id="dup-instance-001").status_code == 200

    second_code = issue_code(client, plugin["plugin_id"])
    response = bind(client, second_code, instance_id="dup-instance-001")
    assert response.status_code == 409
    assert "已绑定" in response.json()["detail"]


def test_heartbeat_requires_valid_token(client, platform_admin, school_admin):
    login(client, "plugin_root")
    plugin = create_plugin(client)
    login(client, "plugin_school_admin")
    code = issue_code(client, plugin["plugin_id"])
    token = bind(client, code).json()["token"]

    assert client.post("/plugins/heartbeat", json={}).status_code == 401
    assert (
        client.post(
            "/plugins/heartbeat",
            json={},
            headers={"Authorization": "Bearer crp_not-a-real-token"},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/plugins/heartbeat",
            json={},
            headers={"Authorization": f"Bearer {token}"},
        ).status_code
        == 200
    )


def test_offline_status_after_heartbeat_timeout(
    client, platform_admin, school_admin, db_session
):
    login(client, "plugin_root")
    plugin = create_plugin(client)
    login(client, "plugin_school_admin")
    code = issue_code(client, plugin["plugin_id"])
    binding_id = bind(client, code).json()["binding"]["binding_id"]

    binding = db_session.get(PluginBinding, binding_id)
    binding.last_heartbeat_at = datetime.now(timezone.utc) - timedelta(seconds=120)
    db_session.commit()

    login(client, "plugin_school_admin")
    listing = client.get("/school/plugins")
    assert listing.status_code == 200
    payload = listing.json()
    assert payload["total"] == 1
    assert payload["online"] == 0
    assert payload["bindings"][0]["status"] == "offline"

    login(client, "plugin_root")
    platform_listing = client.get("/plugins").json()
    assert platform_listing["plugins"][0]["online"] == 0


def test_revoke_binding_blocks_heartbeat_and_allows_rebind(
    client, platform_admin, school_admin, db_session
):
    login(client, "plugin_root")
    plugin = create_plugin(client)
    login(client, "plugin_school_admin")
    code = issue_code(client, plugin["plugin_id"])
    bound = bind(client, code).json()
    token = bound["token"]
    binding_id = bound["binding"]["binding_id"]

    revoke = client.post(f"/school/plugins/bindings/{binding_id}/revoke")
    assert revoke.status_code == 200, revoke.text
    assert revoke.json()["status"] == "revoked"

    blocked = client.post(
        "/plugins/heartbeat", json={}, headers={"Authorization": f"Bearer {token}"}
    )
    assert blocked.status_code == 403
    assert "解除" in blocked.json()["detail"]

    # 解绑后同一个实例可以重新绑定，旧令牌失效、新令牌可用
    new_code = issue_code(client, plugin["plugin_id"])
    rebound = bind(client, new_code)
    assert rebound.status_code == 200, rebound.text
    new_token = rebound.json()["token"]
    assert new_token != token

    assert (
        client.post(
            "/plugins/heartbeat", json={}, headers={"Authorization": f"Bearer {token}"}
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/plugins/heartbeat",
            json={},
            headers={"Authorization": f"Bearer {new_token}"},
        ).status_code
        == 200
    )

    binding = db_session.get(PluginBinding, binding_id)
    assert binding.status == "active"
    assert binding.revoked_at is None


def test_disabled_plugin_cannot_bind_or_heartbeat(
    client, platform_admin, school_admin, db_session
):
    login(client, "plugin_root")
    plugin = create_plugin(client)
    login(client, "plugin_school_admin")
    code = issue_code(client, plugin["plugin_id"])
    token = bind(client, code).json()["token"]

    login(client, "plugin_root")
    disabled = client.patch(
        f"/plugins/{plugin['plugin_id']}", json={"status": "disabled"}
    )
    assert disabled.status_code == 200
    assert disabled.json()["status"] == "disabled"

    login(client, "plugin_school_admin")
    blocked_code = client.post(
        "/school/plugins/bind-codes", json={"plugin_id": plugin["plugin_id"]}
    )
    assert blocked_code.status_code == 403

    beat = client.post(
        "/plugins/heartbeat", json={}, headers={"Authorization": f"Bearer {token}"}
    )
    assert beat.status_code == 403
    assert "停用" in beat.json()["detail"]

    login(client, "plugin_root")
    client.patch(f"/plugins/{plugin['plugin_id']}", json={"status": "active"})
    resumed = client.post(
        "/plugins/heartbeat", json={}, headers={"Authorization": f"Bearer {token}"}
    )
    assert resumed.status_code == 200


def test_plugin_acts_like_a_client_for_messages(
    client, platform_admin, school_admin, db_session
):
    login(client, "plugin_root")
    plugin = create_plugin(client)
    login(client, "plugin_school_admin")
    code = issue_code(client, plugin["plugin_id"])

    classroom = db_session.scalar(
        select(Classroom).where(Classroom.code == "PLUGIN_CLASS_01")
    )
    response = bind(client, code, classroom_id=classroom.id)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["classroom_id"] == classroom.id
    assert payload["classroom_name"] == "插件测试班级"

    device_id = payload["device_id"]
    token = payload["token"]

    # 同一个令牌直接当客户端凭证用：拉取班级消息
    messages = client.get(
        f"/devices/{device_id}/messages", headers={"Authorization": f"Bearer {token}"}
    )
    assert messages.status_code == 200, messages.text
    assert messages.json()["total"] == 0

    # 没有令牌或令牌错都不行
    assert client.get(f"/devices/{device_id}/messages").status_code == 401
    assert (
        client.get(
            f"/devices/{device_id}/messages",
            headers={"Authorization": "Bearer crp_wrong-token"},
        ).status_code
        == 401
    )


def test_classroom_can_host_only_one_client(client, platform_admin, school_admin, db_session):
    login(client, "plugin_root")
    plugin = create_plugin(client)
    login(client, "plugin_school_admin")
    classroom = db_session.scalar(
        select(Classroom).where(Classroom.code == "PLUGIN_CLASS_01")
    )

    first = bind(client, issue_code(client, plugin["plugin_id"]), classroom_id=classroom.id)
    assert first.status_code == 200, first.text

    second = bind(
        client,
        issue_code(client, plugin["plugin_id"]),
        instance_id="docs-instance-002",
        classroom_id=classroom.id,
    )
    assert second.status_code == 409
    assert "已经绑定" in second.json()["detail"]


def test_revoke_disables_client_identity(client, platform_admin, school_admin, db_session):
    login(client, "plugin_root")
    plugin = create_plugin(client)
    login(client, "plugin_school_admin")
    classroom = db_session.scalar(
        select(Classroom).where(Classroom.code == "PLUGIN_CLASS_01")
    )
    payload = bind(client, issue_code(client, plugin["plugin_id"]), classroom_id=classroom.id).json()
    token = payload["token"]
    device_id = payload["device_id"]
    binding_id = payload["binding"]["binding_id"]

    assert client.post(f"/school/plugins/bindings/{binding_id}/revoke").status_code == 200

    device = db_session.get(Device, device_id)
    assert device.status == "inactive"
    assert device.secret_hash is None
    assert (
        client.get(
            f"/devices/{device_id}/messages",
            headers={"Authorization": f"Bearer {token}"},
        ).status_code
        == 401
    )


def test_heartbeat_refreshes_device_last_seen(
    client, platform_admin, school_admin, db_session
):
    login(client, "plugin_root")
    plugin = create_plugin(client)
    login(client, "plugin_school_admin")
    payload = bind(client, issue_code(client, plugin["plugin_id"])).json()

    device = db_session.get(Device, payload["device_id"])
    device.last_seen_at = None
    db_session.commit()

    beat = client.post(
        "/plugins/heartbeat",
        json={},
        headers={"Authorization": f"Bearer {payload['token']}"},
    )
    assert beat.status_code == 200

    db_session.refresh(device)
    assert device.last_seen_at is not None


def test_device_list_groups_plugins(client, platform_admin, school_admin, db_session):
    login(client, "plugin_root")
    plugin = create_plugin(client)
    login(client, "plugin_school_admin")
    classroom = db_session.scalar(
        select(Classroom).where(Classroom.code == "PLUGIN_CLASS_01")
    )
    assert bind(client, issue_code(client, plugin["plugin_id"]), classroom_id=classroom.id).status_code == 200

    login(client, "plugin_school_admin")
    listing = client.get("/school/devices")
    assert listing.status_code == 200
    devices = listing.json()["devices"]
    assert len(devices) == 1
    assert devices[0]["kind"] == "plugin"
    assert devices[0]["plugin"]["slug"] == "docs-site"
    assert devices[0]["plugin"]["instance_id"] == "docs-instance-001"
    assert devices[0]["plugin"]["status"] == "online"

    only_plugins = client.get("/school/devices?kind=plugin")
    assert only_plugins.status_code == 200
    assert only_plugins.json()["total"] == 1

    only_devices = client.get("/school/devices?kind=device")
    assert only_devices.status_code == 200
    assert only_devices.json()["total"] == 0

    assert client.get("/school/devices?kind=bogus").status_code == 422
