"""OAuth 2.1 / OIDC 授权中心的端到端测试。"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.auth.security import hash_password, hash_session_token
from app.database import get_db
from app.main import app
from app.models import AuditLog, OAuthClient, PlatformAdmin, School, SchoolMembership, User, UserSession
from app.services import oauth as oauth_service

PASSWORD = "Password123"
REDIRECT_URI = "https://app.example.com/callback"
SESSION_COOKIE = "campusrelay_session"


@pytest.fixture
def client(db_session):
    app.dependency_overrides.clear()

    def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app, base_url="https://testserver") as test_client:
        yield test_client
    app.dependency_overrides.clear()


def make_user(db, username: str, platform_admin: bool = False, super_admin: bool = False) -> User:
    user = User(
        username=username,
        password_hash=hash_password(PASSWORD),
        display_name=username,
        status="active",
    )
    db.add(user)
    db.flush()
    if platform_admin:
        db.add(PlatformAdmin(user_id=user.id, is_active=True, is_super_admin=super_admin))
        db.flush()
    return user


def make_school(db, code: str) -> School:
    school = School(name=f"学校{code}", code=code, status="active")
    db.add(school)
    db.flush()
    return school


def join_school(db, user: User, school: School, role: str) -> None:
    db.add(SchoolMembership(user_id=user.id, school_id=school.id, role=role))
    db.flush()


def login(db, client: TestClient, user: User, school_id: int | None = None) -> str:
    raw = secrets.token_urlsafe(32)
    db.add(
        UserSession(
            session_id=secrets.token_hex(16),
            user_id=user.id,
            token_hash=hash_session_token(raw),
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            active_school_id=school_id,
        )
    )
    db.flush()
    client.cookies.set(SESSION_COOKIE, raw)
    return raw


def make_client(
    db,
    *,
    name: str = "测试应用",
    client_type: str = "confidential",
    scopes: list[str] | None = None,
    redirect_uris: list[str] | None = None,
) -> tuple[OAuthClient, str | None]:
    return oauth_service.create_client(
        db,
        name=name,
        client_type=client_type,
        redirect_uris=redirect_uris or [REDIRECT_URI],
        allowed_scopes=scopes or ["profile.read", "school.read"],
    )


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return verifier, challenge


def basic_auth_header(client_id: str, secret: str) -> dict[str, str]:
    raw = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
    return {"Authorization": f"Basic {raw}"}


def authorize_params(
    client_id: str,
    scope: str,
    *,
    challenge: str | None,
    state: str = "state1234",
    school_id: int | None = None,
) -> dict:
    params = {
        "client_id": client_id,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": scope,
        "state": state,
    }
    if challenge:
        params["code_challenge"] = challenge
        params["code_challenge_method"] = "S256"
    if school_id is not None:
        params["school_id"] = str(school_id)
    return params


def grant_code(client: TestClient, params: dict) -> str:
    page = client.get("/oauth/authorize", params=params)
    assert page.status_code == 200, page.text
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text)
    assert csrf is not None, page.text
    decided = client.post(
        "/oauth/authorize/decision",
        data={
            "client_id": params["client_id"],
            "redirect_uri": params["redirect_uri"],
            "state": params["state"],
            "scope": params["scope"],
            "code_challenge": params.get("code_challenge", ""),
            "code_challenge_method": params.get("code_challenge_method", ""),
            "school_id": params.get("school_id", ""),
            "csrf": csrf.group(1),
            "decision": "allow",
        },
        follow_redirects=False,
    )
    assert decided.status_code == 302, decided.text
    location = decided.headers["location"]
    found = re.search(r"[?&]code=([^&]+)", location)
    assert found is not None, location
    return found.group(1)


# ---------------------------------------------------------------------------
# 元数据
# ---------------------------------------------------------------------------


def test_discovery_documents_and_jwks(client):
    oidc = client.get("/.well-known/openid-configuration")
    assert oidc.status_code == 200
    body = oidc.json()
    assert body["issuer"] == oauth_service.issuer()
    assert body["authorization_endpoint"].endswith("/oauth/authorize")
    assert "S256" in body["code_challenge_methods_supported"]
    assert "openid" in body["scopes_supported"]
    assert "authorization_code" in body["grant_types_supported"]

    metadata = client.get("/.well-known/oauth-authorization-server")
    assert metadata.status_code == 200
    assert metadata.json()["token_endpoint"].endswith("/oauth/token")

    jwks = client.get("/oauth/jwks.json")
    assert jwks.status_code == 200
    assert isinstance(jwks.json()["keys"], list)


# ---------------------------------------------------------------------------
# 客户端登记
# ---------------------------------------------------------------------------


def test_client_registration_requires_platform_admin(db_session, client):
    user = make_user(db_session, "oauth_plain_user")
    login(db_session, client, user)
    response = client.post(
        "/oauth/clients",
        json={
            "name": "越权应用",
            "client_type": "confidential",
            "redirect_uris": [REDIRECT_URI],
            "allowed_scopes": ["profile.read"],
        },
    )
    assert response.status_code == 403


def test_client_registration_returns_secret_once_and_hides_it_later(db_session, client):
    admin = make_user(db_session, "oauth_super", platform_admin=True, super_admin=True)
    login(db_session, client, admin)

    created = client.post(
        "/oauth/clients",
        json={
            "name": "超级管理员应用",
            "client_type": "confidential",
            "redirect_uris": [REDIRECT_URI],
            "allowed_scopes": ["profile.read", "school.read"],
            "skip_domain_check": True,
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["client_id"].startswith(oauth_service.CLIENT_ID_PREFIX)
    assert body["client_secret"]
    stored = db_session.query(OAuthClient).filter_by(client_id=body["client_id"]).one()
    assert stored.client_secret_hash != body["client_secret"]

    listed = client.get("/oauth/clients")
    assert listed.status_code == 200
    items = listed.json()["items"]
    assert all("client_secret" not in item for item in items)

    assert db_session.query(AuditLog).filter(AuditLog.category == "oauth").count() >= 1


def test_skip_domain_check_requires_super_admin(db_session, client):
    admin = make_user(db_session, "oauth_admin_only", platform_admin=True)
    login(db_session, client, admin)
    response = client.post(
        "/oauth/clients",
        json={
            "name": "普通管理员应用",
            "client_type": "confidential",
            "redirect_uris": [REDIRECT_URI],
            "allowed_scopes": ["profile.read"],
            "skip_domain_check": True,
        },
    )
    assert response.status_code == 403


def test_secret_rotation_keeps_old_secret_valid_for_grace_period(db_session):
    created, secret = make_client(db_session)
    assert secret is not None
    new_secret = oauth_service.rotate_client_secret(db_session, created)
    assert new_secret != secret
    oauth_service.verify_client_secret(created, secret)
    oauth_service.verify_client_secret(created, new_secret)


# ---------------------------------------------------------------------------
# 授权码 + PKCE 主流程
# ---------------------------------------------------------------------------


def test_authorization_code_flow_issues_tokens_and_userinfo(db_session, client):
    school = make_school(db_session, "OAUTH-SCH-001")
    owner = make_user(db_session, "oauth_owner")
    join_school(db_session, owner, school, "owner")
    login(db_session, client, owner, school.id)

    oauth_client, secret = make_client(db_session, scopes=["profile.read", "school.read"])
    verifier, challenge = pkce_pair()
    code = grant_code(
        client,
        authorize_params(
            oauth_client.client_id, "profile.read school.read", challenge=challenge, school_id=school.id
        ),
    )

    token = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": verifier,
        },
        headers=basic_auth_header(oauth_client.client_id, secret),
    )
    assert token.status_code == 200, token.text
    payload = token.json()
    assert payload["token_type"] == "Bearer"
    assert payload["expires_in"] == oauth_service.ACCESS_TOKEN_TTL
    assert payload["refresh_token"]
    assert set(payload["scope"].split()) == {"profile.read", "school.read"}

    userinfo = client.get(
        "/oauth/userinfo", headers={"Authorization": f"Bearer {payload['access_token']}"}
    )
    assert userinfo.status_code == 200, userinfo.text
    body = userinfo.json()
    assert body["username"] == "oauth_owner"
    assert body["school_id"] == school.id
    assert body["role"] == "owner"


def test_authorization_code_is_single_use(db_session, client):
    school = make_school(db_session, "OAUTH-SCH-002")
    owner = make_user(db_session, "oauth_owner2")
    join_school(db_session, owner, school, "owner")
    login(db_session, client, owner, school.id)
    oauth_client, secret = make_client(db_session)
    verifier, challenge = pkce_pair()
    code = grant_code(
        client, authorize_params(oauth_client.client_id, "profile.read", challenge=challenge, school_id=school.id)
    )

    first = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": verifier,
        },
        headers=basic_auth_header(oauth_client.client_id, secret),
    )
    assert first.status_code == 200

    replay = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": verifier,
        },
        headers=basic_auth_header(oauth_client.client_id, secret),
    )
    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_grant"


def test_wrong_pkce_verifier_is_rejected(db_session, client):
    school = make_school(db_session, "OAUTH-SCH-003")
    owner = make_user(db_session, "oauth_owner3")
    join_school(db_session, owner, school, "owner")
    login(db_session, client, owner, school.id)
    oauth_client, secret = make_client(db_session)
    _, challenge = pkce_pair()
    code = grant_code(
        client, authorize_params(oauth_client.client_id, "profile.read", challenge=challenge, school_id=school.id)
    )

    response = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": secrets.token_urlsafe(48),
        },
        headers=basic_auth_header(oauth_client.client_id, secret),
    )
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"


def test_unregistered_redirect_uri_never_redirects(db_session, client):
    school = make_school(db_session, "OAUTH-SCH-004")
    owner = make_user(db_session, "oauth_owner4")
    join_school(db_session, owner, school, "owner")
    login(db_session, client, owner, school.id)
    oauth_client, _ = make_client(db_session)

    response = client.get(
        "/oauth/authorize",
        params={
            "client_id": oauth_client.client_id,
            "redirect_uri": "https://evil.example.net/cb",
            "response_type": "code",
            "scope": "profile.read",
            "state": "state1234",
            "code_challenge": pkce_pair()[1],
            "code_challenge_method": "S256",
        },
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "location" not in response.headers


def test_scope_is_trimmed_to_role_capability(db_session, client):
    school = make_school(db_session, "OAUTH-SCH-005")
    teacher = make_user(db_session, "oauth_teacher")
    join_school(db_session, teacher, school, "teacher")
    login(db_session, client, teacher, school.id)
    oauth_client, secret = make_client(db_session, scopes=["profile.read", "school.read", "audit.read"])
    verifier, challenge = pkce_pair()

    page = client.get(
        "/oauth/authorize",
        params=authorize_params(
            oauth_client.client_id,
            "profile.read school.read audit.read",
            challenge=challenge,
            school_id=school.id,
        ),
    )
    assert page.status_code == 200
    assert "本次不会授予" in page.text

    code = grant_code(
        client,
        authorize_params(
            oauth_client.client_id,
            "profile.read school.read audit.read",
            challenge=challenge,
            school_id=school.id,
        ),
    )
    token = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": verifier,
        },
        headers=basic_auth_header(oauth_client.client_id, secret),
    )
    assert token.status_code == 200, token.text
    assert set(token.json()["scope"].split()) == {"profile.read", "school.read"}


def test_authorize_without_session_redirects_to_login(db_session, client):
    oauth_client, _ = make_client(db_session)
    response = client.get(
        "/oauth/authorize",
        params=authorize_params(oauth_client.client_id, "profile.read", challenge=pkce_pair()[1]),
        follow_redirects=False,
    )
    assert response.status_code == 302
    assert "/login" in response.headers["location"]


def test_prompt_none_returns_login_required(db_session, client):
    oauth_client, _ = make_client(db_session)
    params = authorize_params(oauth_client.client_id, "profile.read", challenge=pkce_pair()[1])
    params["prompt"] = "none"
    response = client.get("/oauth/authorize", params=params, follow_redirects=False)
    assert response.status_code == 302
    location = response.headers["location"]
    assert "error=login_required" in location
    assert "state=state1234" in location


def test_existing_consent_skips_interaction(db_session, client):
    school = make_school(db_session, "OAUTH-SCH-006")
    owner = make_user(db_session, "oauth_owner6")
    join_school(db_session, owner, school, "owner")
    login(db_session, client, owner, school.id)
    oauth_client, _ = make_client(db_session)
    _, challenge = pkce_pair()

    grant_code(
        client,
        authorize_params(oauth_client.client_id, "profile.read", challenge=challenge, school_id=school.id),
    )
    second = client.get(
        "/oauth/authorize",
        params=authorize_params(
            oauth_client.client_id, "profile.read", challenge=challenge, state="state2345", school_id=school.id
        ),
        follow_redirects=False,
    )
    assert second.status_code == 302
    assert "code=" in second.headers["location"]


# ---------------------------------------------------------------------------
# 刷新、撤销、鉴权
# ---------------------------------------------------------------------------


def _issue_tokens(db, client: TestClient, *, scope: str = "profile.read") -> tuple[OAuthClient, dict]:
    school = make_school(db, f"OAUTH-TOK-{secrets.token_hex(3)}")
    user = make_user(db, f"oauth_token_{secrets.token_hex(3)}")
    join_school(db, user, school, "owner")
    login(db, client, user, school.id)
    oauth_client, secret = make_client(db, scopes=["profile.read", "school.read"])
    verifier, challenge = pkce_pair()
    code = grant_code(
        client, authorize_params(oauth_client.client_id, scope, challenge=challenge, school_id=school.id)
    )
    response = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": verifier,
        },
        headers=basic_auth_header(oauth_client.client_id, secret),
    )
    assert response.status_code == 200, response.text
    setattr(oauth_client, "_test_secret", secret)
    return oauth_client, response.json()


def test_refresh_rotation_and_replay_detection(db_session, client):
    oauth_client, tokens = _issue_tokens(db_session, client)
    secret = getattr(oauth_client, "_test_secret")

    rotated = client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]},
        headers=basic_auth_header(oauth_client.client_id, secret),
    )
    assert rotated.status_code == 200, rotated.text
    assert rotated.json()["refresh_token"] != tokens["refresh_token"]

    replay = client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]},
        headers=basic_auth_header(oauth_client.client_id, secret),
    )
    assert replay.status_code == 400
    assert replay.json()["error"] == "invalid_grant"

    # 重放后整条链作废：新 refresh 也不能再用
    after = client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": rotated.json()["refresh_token"]},
        headers=basic_auth_header(oauth_client.client_id, secret),
    )
    assert after.status_code == 400

    # 同一链上的 access token 也应立即失效
    userinfo = client.get(
        "/oauth/userinfo", headers={"Authorization": f"Bearer {rotated.json()['access_token']}"}
    )
    assert userinfo.status_code == 401


def test_revoke_endpoint_kills_access_token(db_session, client):
    oauth_client, tokens = _issue_tokens(db_session, client)
    secret = getattr(oauth_client, "_test_secret")

    revoked = client.post(
        "/oauth/revoke",
        data={"token": tokens["access_token"]},
        headers=basic_auth_header(oauth_client.client_id, secret),
    )
    assert revoked.status_code == 200
    assert revoked.json()["revoked"] is True

    userinfo = client.get(
        "/oauth/userinfo", headers={"Authorization": f"Bearer {tokens['access_token']}"}
    )
    assert userinfo.status_code == 401


def test_introspect_reports_active_state(db_session, client):
    oauth_client, tokens = _issue_tokens(db_session, client)
    secret = getattr(oauth_client, "_test_secret")

    active = client.post(
        "/oauth/introspect",
        data={"token": tokens["access_token"]},
        headers=basic_auth_header(oauth_client.client_id, secret),
    )
    assert active.status_code == 200
    assert active.json()["active"] is True
    assert active.json()["token_type"] == "access_token"

    client.post(
        "/oauth/revoke",
        data={"token": tokens["access_token"]},
        headers=basic_auth_header(oauth_client.client_id, secret),
    )
    inactive = client.post(
        "/oauth/introspect",
        data={"token": tokens["access_token"]},
        headers=basic_auth_header(oauth_client.client_id, secret),
    )
    assert inactive.json()["active"] is False


def test_missing_scope_returns_403(db_session, client):
    oauth_client, tokens = _issue_tokens(db_session, client, scope="school.read")
    userinfo = client.get(
        "/oauth/userinfo", headers={"Authorization": f"Bearer {tokens['access_token']}"}
    )
    assert userinfo.status_code == 403


def test_invalid_token_is_rejected(client):
    response = client.get("/oauth/userinfo", headers={"Authorization": "Bearer not-a-token"})
    assert response.status_code == 401


def test_wrong_client_secret_is_rejected(db_session, client):
    school = make_school(db_session, "OAUTH-SCH-007")
    owner = make_user(db_session, "oauth_owner7")
    join_school(db_session, owner, school, "owner")
    login(db_session, client, owner, school.id)
    oauth_client, _ = make_client(db_session)
    verifier, challenge = pkce_pair()
    code = grant_code(
        client, authorize_params(oauth_client.client_id, "profile.read", challenge=challenge, school_id=school.id)
    )

    response = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": verifier,
        },
        headers=basic_auth_header(oauth_client.client_id, "wrong-secret"),
    )
    assert response.status_code == 401
    assert response.json()["error"] == "invalid_client"


def test_public_client_requires_pkce(db_session, client):
    school = make_school(db_session, "OAUTH-SCH-008")
    owner = make_user(db_session, "oauth_owner8")
    join_school(db_session, owner, school, "owner")
    login(db_session, client, owner, school.id)
    oauth_client, secret = make_client(db_session, client_type="public")
    assert secret is None

    response = client.get(
        "/oauth/authorize",
        params={
            "client_id": oauth_client.client_id,
            "redirect_uri": REDIRECT_URI,
            "response_type": "code",
            "scope": "profile.read",
            "state": "state1234",
        },
        follow_redirects=False,
    )
    assert response.status_code == 302
    assert "error=invalid_request" in response.headers["location"]


def test_oidc_flow_returns_id_token_and_jwks_verifies_it(db_session, client):
    school = make_school(db_session, "OAUTH-SCH-009")
    owner = make_user(db_session, "oauth_owner9")
    join_school(db_session, owner, school, "owner")
    login(db_session, client, owner, school.id)
    oauth_client, secret = make_client(db_session, scopes=["openid", "profile.read", "school.read"])
    verifier, challenge = pkce_pair()
    params = authorize_params(oauth_client.client_id, "openid profile.read", challenge=challenge)
    params["nonce"] = "nonce-abc"

    page = client.get("/oauth/authorize", params=params)
    assert page.status_code == 200
    csrf = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    decided = client.post(
        "/oauth/authorize/decision",
        data={
            "client_id": oauth_client.client_id,
            "redirect_uri": REDIRECT_URI,
            "state": params["state"],
            "scope": "openid profile.read",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "nonce": "nonce-abc",
            "school_id": str(school.id),
            "csrf": csrf,
            "decision": "allow",
        },
        follow_redirects=False,
    )
    code = re.search(r"[?&]code=([^&]+)", decided.headers["location"]).group(1)

    token = client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": verifier,
        },
        headers=basic_auth_header(oauth_client.client_id, secret),
    )
    assert token.status_code == 200, token.text
    body = token.json()
    assert "id_token" in body

    from app.services import oauth_signing as signing

    claims = signing.decode(body["id_token"])
    assert claims["aud"] == oauth_client.client_id
    assert claims["nonce"] == "nonce-abc"
    assert claims["sub"] == str(owner.id)
    assert claims["iss"] == oauth_service.issuer()
    assert claims["school_id"] == school.id


# ---------------------------------------------------------------------------
# 单点登出与动态注册
# ---------------------------------------------------------------------------


def test_end_session_clears_cr_session_and_revokes_tokens(db_session, client):
    oauth_client, tokens = _issue_tokens(db_session, client)
    response = client.get(
        "/oauth/end_session",
        params={
            "client_id": oauth_client.client_id,
            "post_logout_redirect_uri": REDIRECT_URI,
            "state": "logout123",
        },
        follow_redirects=False,
    )
    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith(REDIRECT_URI)
    assert "state=logout123" in location

    userinfo = client.get(
        "/oauth/userinfo", headers={"Authorization": f"Bearer {tokens['access_token']}"}
    )
    assert userinfo.status_code == 401

    # Cookie 会话已撤销：再次访问同意页会跳登录
    again = client.get(
        "/oauth/authorize",
        params=authorize_params(oauth_client.client_id, "profile.read", challenge=pkce_pair()[1]),
        follow_redirects=False,
    )
    assert again.status_code == 302
    assert "/login" in again.headers["location"]


def test_end_session_rejects_unregistered_post_logout_uri(db_session, client):
    school = make_school(db_session, "OAUTH-SCH-010")
    owner = make_user(db_session, "oauth_owner10")
    join_school(db_session, owner, school, "owner")
    login(db_session, client, owner, school.id)
    oauth_client, _ = make_client(db_session)

    response = client.get(
        "/oauth/end_session",
        params={
            "client_id": oauth_client.client_id,
            "post_logout_redirect_uri": "https://evil.example.net/bye",
        },
        follow_redirects=False,
    )
    assert response.status_code == 400


def test_dynamic_registration_confidential_requires_admin(db_session, client):
    response = client.post(
        "/oauth/register",
        json={
            "client_name": "匿名机密应用",
            "redirect_uris": [REDIRECT_URI],
            "token_endpoint_auth_method": "client_secret_post",
        },
    )
    assert response.status_code == 403


def test_dynamic_registration_rejects_unverified_domain(db_session, client, monkeypatch):
    from app.routers import oauth as oauth_router

    monkeypatch.setattr(oauth_router, "_verify_domain", lambda domain, token: False)
    response = client.post(
        "/oauth/register",
        json={"client_name": "未验证应用", "redirect_uris": [REDIRECT_URI]},
    )
    assert response.status_code == 400
    assert "归属校验" in response.json()["detail"]


def test_dynamic_registration_public_client_after_domain_verification(db_session, client, monkeypatch):
    from app.routers import oauth as oauth_router

    monkeypatch.setattr(oauth_router, "_verify_domain", lambda domain, token: True)
    response = client.post(
        "/oauth/register",
        json={
            "client_name": "公开应用",
            "redirect_uris": [REDIRECT_URI],
            "scope": "openid profile.read school.read",
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["client_type"] == "public"
    assert body["token_endpoint_auth_method"] == "none"
    assert "client_secret" not in body
    assert set(body["scope"].split()) == {"openid", "profile.read", "school.read"}
    assert body["verified_domains"] == ["app.example.com"]


def test_dynamic_registration_rejects_scopes_outside_self_service(db_session, client, monkeypatch):
    from app.routers import oauth as oauth_router

    monkeypatch.setattr(oauth_router, "_verify_domain", lambda domain, token: True)
    response = client.post(
        "/oauth/register",
        json={
            "client_name": "越权应用",
            "redirect_uris": [REDIRECT_URI],
            "scope": "audit.read",
        },
    )
    assert response.status_code == 400
    assert "audit.read" in response.json()["detail"]


def test_jwks_is_available_without_configured_key():
    """没有配置私钥时自动生成临时密钥，JWKS 不应为空。"""
    from app.services import oauth_signing as signing

    keys = signing.jwks()["keys"]
    assert keys and keys[0]["kty"] == "RSA"
    assert keys[0]["kid"] == signing.key_id()
