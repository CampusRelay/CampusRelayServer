"""OAuth 2.1 / OIDC 授权中心端点。

对外四类入口：
- 浏览器交互：`/oauth/authorize`（同意页）与 `/oauth/authorize/decision`
- 后端调用：`/oauth/token`、`/oauth/introspect`、`/oauth/revoke`
- 资源访问：`/oauth/userinfo`
- 元数据：`/.well-known/oauth-authorization-server`、`/.well-known/openid-configuration`、`/oauth/jwks.json`

客户端登记走 `/oauth/clients`，只对平台管理员开放。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.dependencies import (
    SESSION_COOKIE_NAME,
    is_active_platform_admin,
    is_active_super_admin,
    require_platform_admin,
)
from app.auth.oauth import OAuthIdentity, require_oauth_scope
from app.auth.security import hash_session_token
from app.database import get_db
from app.models import (
    OAuthClient,
    OAuthRefreshToken,
    School,
    User,
    UserSession,
)
from app.schemas.oauth import (
    ClientCreateRequest,
    ClientUpdateRequest,
    DomainTokenRequest,
    DomainTokenResponse,
)
from app.services import oauth as oauth_service
from app.services import oauth_signing as signing
from app.services.audit import record_audit
from app.services.oauth_errors import OAuthError

logger = logging.getLogger(__name__)

router = APIRouter(tags=["OAuth"])

LOGIN_URL = os.getenv("OAUTH_LOGIN_URL", "https://cr.orlyn.top/login")
DOMAIN_VERIFY_PATH = "/.well-known/campusrelay-oauth-verify.txt"


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------


_EPHEMERAL_CSRF: bytes | None = None


async def _read_form(request: Request) -> dict[str, str]:
    """自己解析请求体：只支持 urlencoded 与 JSON，不引入 python-multipart。

    RFC 6749 要求 token 端点使用 `application/x-www-form-urlencoded`，
    同意页也是普通 HTML 表单，因此这里不需要 multipart 解析器。
    """
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    body = await request.body()
    if content_type == "application/json":
        try:
            data = json.loads(body or b"{}")
        except json.JSONDecodeError:
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(key): str(value) for key, value in data.items()}
    parsed = parse_qs(body.decode("utf-8", "ignore"), keep_blank_values=True)
    return {key: values[0] for key, values in parsed.items()}


def _csrf_secret() -> bytes:
    secret = os.getenv("OAUTH_TOKEN_SECRET", "").strip() or os.getenv(
        "OAUTH_CSRF_SECRET", ""
    ).strip()
    if secret:
        return secret.encode("utf-8")
    # 两者都没配时用进程内随机值：CSRF 令牌重启即失效，但不影响正确性
    global _EPHEMERAL_CSRF
    if _EPHEMERAL_CSRF is None:
        _EPHEMERAL_CSRF = secrets.token_bytes(32)
    return _EPHEMERAL_CSRF


def _csrf_token(session_id: str, client_id: str, state: str) -> str:
    message = f"{session_id}:{client_id}:{state}".encode("utf-8")
    return base64.urlsafe_b64encode(
        hmac.new(_csrf_secret(), message, hashlib.sha256).digest()[:18]
    ).decode("ascii").rstrip("=")


def _domain_token(domain: str) -> str:
    message = f"domain:{domain.lower()}".encode("utf-8")
    return base64.urlsafe_b64encode(
        hmac.new(_csrf_secret(), message, hashlib.sha256).digest()[:18]
    ).decode("ascii").rstrip("=")


def _audit(
    db: Session,
    *,
    user: User | None,
    action: str,
    detail: str,
    school_id: int | None = None,
    school_name: str | None = None,
    actor_name: str | None = None,
) -> None:
    record_audit(
        db,
        actor=user,
        category="oauth",
        action=action,
        detail=detail,
        school_id=school_id,
        school_name=school_name,
        actor_name=actor_name,
    )


def _oauth_error_response(error: OAuthError) -> JSONResponse:
    payload = {"error": error.error}
    if error.description:
        payload["error_description"] = error.description
    headers = {"Cache-Control": "no-store", "Pragma": "no-cache"}
    if error.error == "invalid_client":
        headers["WWW-Authenticate"] = 'Basic realm="campusrelay-oauth"'
    return JSONResponse(payload, status_code=error.status_code, headers=headers)


def _optional_session(request: Request, db: Session) -> tuple[UserSession, User] | None:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        authorization = request.headers.get("Authorization", "")
        if authorization.lower().startswith("bearer "):
            token = authorization[7:].strip()
    if not token:
        return None
    row = db.execute(
        select(UserSession, User)
        .join(User, User.id == UserSession.user_id)
        .where(UserSession.token_hash == hash_session_token(token))
    ).first()
    if row is None:
        return None
    session, user = row
    if (
        session.revoked_at is not None
        or session.expires_at <= datetime.now(timezone.utc)
        or user.status != "active"
    ):
        return None
    return session, user


def _school_name(db: Session, school_id: int | None) -> str | None:
    if school_id is None:
        return None
    return db.scalar(select(School.name).where(School.id == school_id))


def _redirect(uri: str, params: dict[str, str | None]) -> Response:
    clean = {key: value for key, value in params.items() if value is not None}
    separator = "&" if "?" in uri else "?"
    target = uri if not clean else uri + separator + urlencode(clean)
    response = Response(status_code=302, headers={"Location": target, "Cache-Control": "no-store"})
    return response


# ---------------------------------------------------------------------------
# 同意页
# ---------------------------------------------------------------------------

_PAGE_STYLE = """
:root { color-scheme: light; }
* { box-sizing: border-box; }
body { margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
       background:#0f1420; color:#e8eefc; font:15px/1.6 -apple-system,"Segoe UI","PingFang SC",sans-serif; }
.card { width:min(480px, calc(100% - 32px)); background:#151c2c; border:1px solid rgba(122,146,200,.18);
        border-radius:16px; padding:26px 26px 22px; box-shadow:0 18px 48px rgba(0,0,0,.35); }
.brand { display:flex; align-items:center; gap:10px; margin-bottom:18px; color:#9fb0cc; font-size:12px; letter-spacing:.08em; text-transform:uppercase; }
.mark { width:30px; height:30px; border-radius:9px; background:linear-gradient(135deg,#5b6cf8,#7f8dff);
        display:flex; align-items:center; justify-content:center; color:#fff; font-weight:700; }
h1 { margin:0 0 6px; font-size:19px; }
.muted { color:#8b9bbb; font-size:13px; margin:0 0 16px; }
.who { display:flex; justify-content:space-between; gap:12px; padding:11px 13px; border-radius:11px;
       background:rgba(19,30,47,.7); border:1px solid rgba(122,146,200,.14); font-size:13px; margin-bottom:14px; }
.who span { color:#8b9bbb; }
.scopes { list-style:none; margin:0 0 14px; padding:0; }
.scopes li { padding:10px 12px; border-radius:10px; background:rgba(19,30,47,.5); margin-bottom:8px;
             border:1px solid rgba(122,146,200,.1); }
.scopes strong { display:block; font-size:13px; font-weight:600; }
.scopes small { color:#8b9bbb; }
.warn { color:#ffcf7a; font-size:12px; margin:0 0 12px; }
.actions { display:flex; gap:10px; margin-top:8px; }
button { flex:1; padding:11px 14px; border-radius:11px; border:1px solid transparent; font:inherit; cursor:pointer; }
.primary { background:linear-gradient(135deg,#5b6cf8,#7f8dff); color:#fff; font-weight:600; }
.ghost { background:rgba(19,30,47,.7); border-color:rgba(122,146,200,.22); color:#c7d3ea; }
.foot { margin:16px 0 0; color:#6f8099; font-size:11px; }
"""


def _consent_page(
    *,
    client: OAuthClient,
    user: User,
    school: School | None,
    scopes: list[str],
    dropped: list[str],
    hidden: dict[str, str],
    csrf: str,
) -> HTMLResponse:
    rows = "".join(
        f"<li><strong>{oauth_service.SCOPES[scope][0]}</strong>"
        f"<small>{oauth_service.SCOPES[scope][1]}</small></li>"
        for scope in scopes
        if scope in oauth_service.SCOPES
    )
    hidden_html = "".join(
        f'<input type="hidden" name="{key}" value="{value}">' for key, value in hidden.items()
    )
    warn = ""
    if dropped:
        names = "、".join(oauth_service.SCOPES.get(scope, (scope, ""))[0] for scope in dropped)
        warn = f'<p class="warn">你的账号在该校没有以下权限，本次不会授予：{names}</p>'
    school_text = school.name if school is not None else "全平台（平台管理员）"
    html = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>授权 {client.name}</title><style>{_PAGE_STYLE}</style></head>
<body><div class="card">
  <div class="brand"><span class="mark">C</span>CampusRelay 授权中心</div>
  <h1>「{client.name}」请求访问你的 CR 账号</h1>
  <p class="muted">{client.description or '该应用尚未填写说明。'}</p>
  <div class="who"><div><span>登录账号</span> {user.display_name}（{user.username}）</div>
    <div><span>当前学校</span> {school_text}</div></div>
  <ul class="scopes">{rows}</ul>
  {warn}
  <form method="post" action="/oauth/authorize/decision">
    {hidden_html}
    <input type="hidden" name="csrf" value="{csrf}">
    <div class="actions">
      <button class="ghost" type="submit" name="decision" value="deny">取消</button>
      <button class="primary" type="submit" name="decision" value="allow">授权</button>
    </div>
  </form>
  <p class="foot">授权后该应用可代表你调用上述范围内的接口；随时可以在「我的授权」里撤销。</p>
</div></body></html>"""
    return HTMLResponse(html, headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"})


def _notice_page(title: str, message: str, status_code: int) -> HTMLResponse:
    html = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>{title}</title>
<style>{_PAGE_STYLE}</style></head>
<body><div class="card"><div class="brand"><span class="mark">C</span>CampusRelay 授权中心</div>
<h1>{title}</h1><p class="muted">{message}</p></div></body></html>"""
    return HTMLResponse(
        html, status_code=status_code, headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"}
    )


# ---------------------------------------------------------------------------
# /oauth/authorize
# ---------------------------------------------------------------------------


@router.get("/oauth/authorize", response_class=HTMLResponse)
def authorize(request: Request, db: Session = Depends(get_db)):
    params = request.query_params
    client_id = (params.get("client_id") or "").strip()
    redirect_uri = (params.get("redirect_uri") or "").strip()
    state = (params.get("state") or "").strip()
    response_type = (params.get("response_type") or "").strip()
    raw_scope = (params.get("scope") or "").strip()
    code_challenge = (params.get("code_challenge") or "").strip()
    code_challenge_method = (params.get("code_challenge_method") or "").strip()
    prompt = (params.get("prompt") or "").strip()
    nonce = (params.get("nonce") or "").strip()
    school_param = (params.get("school_id") or "").strip()

    # ① 客户端与回调地址先校验：不通过就地报错，绝不重定向（防开放重定向钓鱼）
    client = db.scalar(select(OAuthClient).where(OAuthClient.client_id == client_id))
    if client is None or client.status != "active":
        return _notice_page("未知或已停用的应用", "这个应用没有在 CampusRelay 登记，或已被停用。", 400)
    if redirect_uri not in (client.redirect_uris or []):
        return _notice_page(
            "回调地址不匹配",
            "应用传来的回调地址与登记值不一致，为避免被利用，本次授权已中止。",
            400,
        )
    if len(state) < 8:
        return _redirect(redirect_uri, {"error": "invalid_request", "error_description": "state 缺失或过短", "state": state or None})
    if response_type != "code":
        return _redirect(redirect_uri, {"error": "unsupported_response_type", "state": state})

    needs_pkce = client.client_type in {"public", "first_party"}
    if code_challenge:
        if code_challenge_method != "S256" or not 43 <= len(code_challenge) <= 128:
            return _redirect(redirect_uri, {"error": "invalid_request", "error_description": "仅支持 S256 的 PKCE", "state": state})
    elif needs_pkce:
        return _redirect(redirect_uri, {"error": "invalid_request", "error_description": "该客户端必须使用 PKCE", "state": state})

    # ② scope 合法性
    scope_items = raw_scope.split()
    want_openid = "openid" in scope_items
    try:
        requested = oauth_service.parse_scope(" ".join(item for item in scope_items if item != "openid"))
    except OAuthError as error:
        return _redirect(redirect_uri, {"error": error.error, "error_description": error.description, "state": state})
    unregistered = [scope for scope in requested if scope not in (client.allowed_scopes or [])]
    if unregistered:
        return _redirect(
            redirect_uri,
            {"error": "invalid_scope", "error_description": "应用未获准申请：" + " ".join(unregistered), "state": state},
        )
    if not requested and not want_openid:
        return _redirect(redirect_uri, {"error": "invalid_scope", "error_description": "scope 不能为空", "state": state})

    # ③ 登录态
    session_row = _optional_session(request, db)
    if session_row is None:
        if prompt == "none":
            return _redirect(redirect_uri, {"error": "login_required", "state": state})
        next_url = str(request.url)
        separator = "&" if "?" in LOGIN_URL else "?"
        return _redirect(LOGIN_URL + separator + urlencode({"next": next_url}), {})
    session, user = session_row

    # ④ 学校与权限上限
    school_id = session.active_school_id
    if school_param:
        if school_param == "*":
            school_id = None
        else:
            try:
                school_id = int(school_param)
            except ValueError:
                return _redirect(redirect_uri, {"error": "invalid_request", "error_description": "school_id 不合法", "state": state})
    platform_admin = is_active_platform_admin(db, user.id)
    maximum = oauth_service.max_scopes_for(db, user, school_id, platform_admin=platform_admin)
    granted = [scope for scope in requested if scope in maximum]
    dropped = [scope for scope in requested if scope not in maximum]
    if not granted and not want_openid:
        _audit(
            db,
            user=user,
            action="oauth.authorize.reject",
            detail=f"申请 {' '.join(requested) or '（空）'}，但用户在该校没有任何对应权限；client={client.client_id}",
            school_id=school_id,
            school_name=_school_name(db, school_id),
        )
        db.commit()
        return _redirect(
            redirect_uri,
            {"error": "access_denied", "error_description": "你的账号没有所申请的任何权限", "state": state},
        )
    if dropped:
        _audit(
            db,
            user=user,
            action="oauth.authorize.reject",
            detail=f"申请 {' '.join(dropped)} 被裁剪（用户权限不含）；client={client.client_id}",
            school_id=school_id,
            school_name=_school_name(db, school_id),
        )
        db.commit()

    scopes = (["openid"] if want_openid else []) + granted

    # ⑤ 已授权过就不再打扰
    if prompt != "consent":
        consent = oauth_service.find_consent(
            db, client_id=client.client_id, user_id=user.id, school_id=school_id, scopes=scopes
        )
        if consent is not None:
            code = oauth_service.issue_code(
                db,
                client=client,
                user_id=user.id,
                school_id=school_id,
                scopes=scopes,
                redirect_uri=redirect_uri,
                code_challenge=code_challenge,
                code_challenge_method="S256",
                nonce=nonce,
            )
            consent.last_used_at = datetime.now(timezone.utc)
            _audit(
                db,
                user=user,
                action="oauth.authorize.allow",
                detail=f"静默放行（已有授权）client={client.client_id} scope={' '.join(scopes)}",
                school_id=school_id,
                school_name=_school_name(db, school_id),
            )
            db.commit()
            return _redirect(redirect_uri, {"code": code, "state": state})

    school = db.get(School, school_id) if school_id is not None else None
    hidden = {
        "client_id": client.client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "scope": " ".join(scopes),
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "nonce": nonce,
        "school_id": "" if school_id is None else str(school_id),
    }
    return _consent_page(
        client=client,
        user=user,
        school=school,
        scopes=[scope for scope in scopes if scope in oauth_service.SCOPES],
        dropped=dropped,
        hidden=hidden,
        csrf=_csrf_token(session.session_id, client.client_id, state),
    )


@router.post("/oauth/authorize/decision", response_class=HTMLResponse)
async def authorize_decision(request: Request, db: Session = Depends(get_db)):
    form = await _read_form(request)
    client_id = str(form.get("client_id", "")).strip()
    redirect_uri = str(form.get("redirect_uri", "")).strip()
    state = str(form.get("state", "")).strip()
    scope_text = str(form.get("scope", "")).strip()
    code_challenge = str(form.get("code_challenge", "")).strip()
    nonce = str(form.get("nonce", "")).strip()
    decision = str(form.get("decision", "")).strip()
    csrf = str(form.get("csrf", "")).strip()
    school_raw = str(form.get("school_id", "")).strip()

    session_row = _optional_session(request, db)
    if session_row is None:
        return _notice_page("登录状态已失效", "请重新登录 CR 后再授权这个应用。", 401)
    session, user = session_row

    client = db.scalar(select(OAuthClient).where(OAuthClient.client_id == client_id))
    if client is None or client.status != "active" or redirect_uri not in (client.redirect_uris or []):
        return _notice_page("授权请求无效", "客户端或回调地址校验失败，请回到应用重新发起授权。", 400)

    expected = _csrf_token(session.session_id, client_id, state)
    if not csrf or not hmac.compare_digest(csrf, expected):
        return _notice_page("请求校验失败", "表单已过期或被篡改，请回到应用重新发起授权。", 400)

    school_id = int(school_raw) if school_raw.isdigit() else None

    if decision != "allow":
        _audit(
            db,
            user=user,
            action="oauth.authorize.deny",
            detail=f"用户取消授权 client={client_id} scope={scope_text}",
            school_id=school_id,
            school_name=_school_name(db, school_id),
        )
        db.commit()
        return _redirect(redirect_uri, {"error": "access_denied", "state": state})

    scope_items = scope_text.split()
    want_openid = "openid" in scope_items
    try:
        requested = oauth_service.parse_scope(" ".join(item for item in scope_items if item != "openid"))
    except OAuthError:
        return _notice_page("授权请求无效", "申请的权限不被识别，请回到应用重新发起授权。", 400)

    # 不信任表单里的 scope：再按当前权限算一次上限
    platform_admin = is_active_platform_admin(db, user.id)
    maximum = oauth_service.max_scopes_for(db, user, school_id, platform_admin=platform_admin)
    granted = [scope for scope in requested if scope in maximum]
    if not granted and not want_openid:
        _audit(
            db,
            user=user,
            action="oauth.authorize.reject",
            detail=f"确认授权时发现权限已不足 client={client_id}",
            school_id=school_id,
            school_name=_school_name(db, school_id),
        )
        db.commit()
        return _redirect(redirect_uri, {"error": "access_denied", "state": state})

    scopes = (["openid"] if want_openid else []) + granted
    code = oauth_service.issue_code(
        db,
        client=client,
        user_id=user.id,
        school_id=school_id,
        scopes=scopes,
        redirect_uri=redirect_uri,
        code_challenge=code_challenge,
        code_challenge_method="S256",
        nonce=nonce or None,
    )
    oauth_service.remember_consent(
        db, client_id=client.client_id, user_id=user.id, school_id=school_id, scopes=scopes
    )
    _audit(
        db,
        user=user,
        action="oauth.authorize.allow",
        detail=f"同意授权 client={client.client_id}({client.name}) scope={' '.join(scopes)}",
        school_id=school_id,
        school_name=_school_name(db, school_id),
    )
    db.commit()
    return _redirect(redirect_uri, {"code": code, "state": state})


# ---------------------------------------------------------------------------
# /oauth/token
# ---------------------------------------------------------------------------


def _client_credentials(request: Request, form: dict) -> tuple[str, str | None]:
    client_id = str(form.get("client_id", "")).strip()
    secret = form.get("client_secret")
    authorization = request.headers.get("Authorization", "")
    if authorization.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(authorization[6:].strip()).decode("utf-8")
            basic_id, _, basic_secret = decoded.partition(":")
            client_id = basic_id or client_id
            secret = basic_secret or secret
        except (ValueError, UnicodeDecodeError):
            raise OAuthError("invalid_client", "客户端凭据格式不正确", status_code=401)
    if not client_id:
        raise OAuthError("invalid_client", "缺少 client_id", status_code=401)
    return client_id, (str(secret) if secret else None)


@router.post("/oauth/token")
async def token(request: Request, db: Session = Depends(get_db)):
    try:
        form = await _read_form(request)
        client_id, secret = _client_credentials(request, form)
        client = oauth_service.get_client(db, client_id)
        oauth_service.verify_client_secret(client, secret)
        grant_type = str(form.get("grant_type", "")).strip()

        if grant_type == "authorization_code":
            code = str(form.get("code", "")).strip()
            redirect_uri = str(form.get("redirect_uri", "")).strip()
            verifier = form.get("code_verifier")
            code_record = oauth_service.consume_code(
                db,
                raw_code=code,
                client=client,
                redirect_uri=redirect_uri,
                code_verifier=str(verifier) if verifier else None,
            )
            user = db.get(User, code_record.user_id)
            if user is None or user.status != "active":
                raise OAuthError("invalid_grant", "用户状态异常")

            # 签发时再算一次上限，避免授权后权限被降级却仍发旧 scope
            platform_admin = is_active_platform_admin(db, user.id)
            maximum = oauth_service.max_scopes_for(
                db, user, code_record.school_id, platform_admin=platform_admin
            )
            scopes = [
                scope for scope in (code_record.scopes or [])
                if scope == "openid" or scope in maximum
            ]
            if not scopes:
                raise OAuthError("invalid_grant", "用户已不具备所授权的权限")

            family_id = oauth_service.new_family_id()
            access_token, jti, expires_at = oauth_service.issue_access_token(
                db, user=user, client=client, school_id=code_record.school_id,
                scopes=scopes, family_id=family_id,
            )
            refresh_token = oauth_service.issue_refresh_token(
                db,
                user_id=user.id,
                client_id=client.client_id,
                school_id=code_record.school_id,
                scopes=scopes,
                family_id=family_id,
            )
            payload: dict[str, object] = {
                "access_token": access_token,
                "token_type": "Bearer",
                "expires_in": oauth_service.ACCESS_TOKEN_TTL,
                "refresh_token": refresh_token,
                "scope": oauth_service.scope_text(scopes),
                "school_id": code_record.school_id,
            }
            if "openid" in scopes:
                payload["id_token"] = oauth_service.issue_id_token(
                    db, user=user, client=client, school_id=code_record.school_id,
                    nonce=code_record.nonce or str(form.get("nonce", "")) or None,
                )
            _audit(
                db,
                user=user,
                action="oauth.token.issue",
                detail=f"client={client.client_id} scope={' '.join(scopes)} jti={jti[:8]}",
                school_id=code_record.school_id,
                school_name=_school_name(db, code_record.school_id),
            )
            db.commit()
            return JSONResponse(payload, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})

        if grant_type == "refresh_token":
            raw_refresh = str(form.get("refresh_token", "")).strip()
            record, new_refresh = oauth_service.rotate_refresh_token(
                db, raw_token=raw_refresh, client=client
            )
            user = db.get(User, record.user_id)
            if user is None or user.status != "active":
                raise OAuthError("invalid_grant", "用户状态异常")

            platform_admin = is_active_platform_admin(db, user.id)
            maximum = oauth_service.max_scopes_for(
                db, user, record.school_id, platform_admin=platform_admin
            )
            scopes = [
                scope for scope in (record.scopes or []) if scope == "openid" or scope in maximum
            ]
            if not scopes:
                oauth_service.revoke_family(db, record.family_id)
                raise OAuthError("invalid_grant", "用户已不具备所授权的权限")

            access_token, jti, _ = oauth_service.issue_access_token(
                db, user=user, client=client, school_id=record.school_id, scopes=scopes, family_id=record.family_id
            )
            payload = {
                "access_token": access_token,
                "token_type": "Bearer",
                "expires_in": oauth_service.ACCESS_TOKEN_TTL,
                "refresh_token": new_refresh,
                "scope": oauth_service.scope_text(scopes),
                "school_id": record.school_id,
            }
            _audit(
                db,
                user=user,
                action="oauth.token.refresh",
                detail=f"client={client.client_id} family={record.family_id[:8]} jti={jti[:8]}",
                school_id=record.school_id,
                school_name=_school_name(db, record.school_id),
            )
            db.commit()
            return JSONResponse(payload, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})

        if grant_type == "client_credentials":
            if client.client_type != "confidential":
                raise OAuthError("unauthorized_client", "只有 confidential 客户端可以使用本授权类型")
            allowed = {"school.read"}
            scopes = [scope for scope in (client.allowed_scopes or []) if scope in allowed]
            if not scopes:
                raise OAuthError("invalid_scope", "该客户端没有可用的服务端 scope")
            family_id = oauth_service.new_family_id()
            moment = datetime.now(timezone.utc)
            claims = {
                "iss": oauth_service.issuer(),
                "sub": f"client:{client.client_id}",
                "aud": client.client_id,
                "sid": family_id,
                "jti": secrets.token_hex(16),
                "scope": oauth_service.scope_text(scopes),
                "school_id": None,
                "role": "client",
                "username": client.client_id,
                "iat": int(moment.timestamp()),
                "exp": int((moment + timedelta(seconds=oauth_service.ACCESS_TOKEN_TTL)).timestamp()),
                "token_type": "access_token",
            }
            _audit(
                db,
                user=None,
                actor_name=f"client:{client.client_id}",
                action="oauth.token.issue",
                detail=f"client_credentials scope={' '.join(scopes)}",
            )
            db.commit()
            return JSONResponse(
                {
                    "access_token": signing.encode(claims),
                    "token_type": "Bearer",
                    "expires_in": oauth_service.ACCESS_TOKEN_TTL,
                    "scope": oauth_service.scope_text(scopes),
                },
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            )

        raise OAuthError("unsupported_grant_type", f"不支持的 grant_type：{grant_type or '（空）'}")
    except OAuthError as error:
        if getattr(error, "keep_state", False):
            db.commit()
        else:
            db.rollback()
        _audit(
            db,
            user=None,
            actor_name=request.client.host if request.client else "unknown",
            action="oauth.token.fail",
            detail=f"{error.error}: {error.description}",
        )
        db.commit()
        return _oauth_error_response(error)


# ---------------------------------------------------------------------------
# introspect / revoke / userinfo
# ---------------------------------------------------------------------------


@router.post("/oauth/introspect")
async def introspect(request: Request, db: Session = Depends(get_db)):
    try:
        form = await _read_form(request)
        client_id, secret = _client_credentials(request, form)
        client = oauth_service.get_client(db, client_id)
        oauth_service.verify_client_secret(client, secret)
    except OAuthError as error:
        return _oauth_error_response(error)

    raw = str(form.get("token", "")).strip()
    try:
        claims = signing.decode(raw)
    except OAuthError:
        return JSONResponse({"active": False}, headers={"Cache-Control": "no-store"})

    if claims.get("aud") != client.client_id and client.client_type != "confidential":
        return JSONResponse({"active": False}, headers={"Cache-Control": "no-store"})
    if oauth_service.is_token_revoked(db, claims):
        return JSONResponse({"active": False}, headers={"Cache-Control": "no-store"})

    return JSONResponse(
        {
            "active": True,
            "scope": claims.get("scope", ""),
            "client_id": claims.get("aud"),
            "username": claims.get("username"),
            "token_type": claims.get("token_type"),
            "school_id": claims.get("school_id"),
            "role": claims.get("role"),
            "exp": claims.get("exp"),
            "iat": claims.get("iat"),
            "sub": claims.get("sub"),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/oauth/revoke")
async def revoke(request: Request, db: Session = Depends(get_db)):
    try:
        form = await _read_form(request)
        client_id, secret = _client_credentials(request, form)
        client = oauth_service.get_client(db, client_id)
        oauth_service.verify_client_secret(client, secret)
    except OAuthError as error:
        return _oauth_error_response(error)

    raw = str(form.get("token", "")).strip()
    if not raw:
        return JSONResponse({"revoked": False}, headers={"Cache-Control": "no-store"})

    # 先当成 refresh token 找，再当成 access token 验签
    record = db.scalar(
        select(OAuthRefreshToken).where(OAuthRefreshToken.token_hash == oauth_service.sha256_hex(raw))
    )
    if record is not None:
        if record.client_id != client.client_id:
            return JSONResponse({"revoked": False}, headers={"Cache-Control": "no-store"})
        oauth_service.revoke_family(db, record.family_id)
        db.commit()
        _audit(
            db,
            user=None,
            actor_name=f"client:{client.client_id}",
            action="oauth.revoke",
            detail=f"撤销刷新令牌 family={record.family_id[:8]} user={record.user_id}",
        )
        db.commit()
        return JSONResponse({"revoked": True}, headers={"Cache-Control": "no-store"})

    try:
        claims = signing.decode(raw)
    except OAuthError:
        return JSONResponse({"revoked": False}, headers={"Cache-Control": "no-store"})
    if claims.get("aud") != client.client_id:
        return JSONResponse({"revoked": False}, headers={"Cache-Control": "no-store"})
    oauth_service.revoke_access_token(db, claims)
    db.commit()
    _audit(
        db,
        user=None,
        actor_name=f"client:{client.client_id}",
        action="oauth.revoke",
        detail=f"撤销访问令牌 jti={str(claims.get('jti'))[:8]}",
    )
    db.commit()
    return JSONResponse({"revoked": True}, headers={"Cache-Control": "no-store"})


@router.get("/oauth/userinfo")
def userinfo(
    identity: OAuthIdentity = Depends(require_oauth_scope("profile.read")),
    db: Session = Depends(get_db),
):
    school = db.get(School, identity.school_id) if identity.school_id else None
    payload = {
        "sub": str(identity.user.id),
        "user_id": identity.user.id,
        "username": identity.user.username,
        "display_name": identity.user.display_name,
        "school_id": identity.school_id,
        "school_name": school.name if school else None,
        "role": identity.role,
        "scopes": identity.scopes,
        "is_platform_admin": is_active_platform_admin(db, identity.user.id),
    }
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------------------
# 单点登出（RP-Initiated Logout）
# ---------------------------------------------------------------------------


@router.api_route("/oauth/end_session", methods=["GET", "POST"], response_class=HTMLResponse)
async def end_session(request: Request, db: Session = Depends(get_db)):
    """应用侧登出：清掉 CR 的浏览器会话，并撤销该用户在该客户端下的登录链。"""
    if request.method == "POST":
        params = await _read_form(request)
    else:
        params = dict(request.query_params)

    client_id = str(params.get("client_id", "") or "").strip()
    post_logout = str(params.get("post_logout_redirect_uri", "") or "").strip()
    state = str(params.get("state", "") or "").strip()

    client: OAuthClient | None = None
    if client_id:
        client = db.scalar(select(OAuthClient).where(OAuthClient.client_id == client_id))
        if client is None or client.status != "active":
            return _notice_page("未知或已停用的应用", "该应用没有在 CampusRelay 登记，或已被停用。", 400)
    if post_logout:
        if client is None or post_logout not in (client.redirect_uris or []):
            return _notice_page(
                "登出后跳转地址不匹配",
                "post_logout_redirect_uri 必须与该应用登记的回调地址一致。",
                400,
            )

    session_row = _optional_session(request, db)
    if session_row is not None:
        session, user = session_row
        session.revoked_at = datetime.now(timezone.utc)
        revoked = (
            oauth_service.revoke_user_client_tokens(db, user.id, client.client_id)
            if client is not None
            else oauth_service.revoke_user_tokens(db, user.id)
        )
        _audit(
            db,
            user=user,
            action="oauth.logout",
            detail=(
                f"登出 client={(client.client_id if client else '（全部）')}，"
                f"撤销 {revoked} 条登录链"
            ),
        )
        db.commit()

    if post_logout:
        response = _redirect(post_logout, {"state": state or None})
    else:
        response = _notice_page("已退出登录", "CR 的登录状态已清除，可以关闭这个页面。", 200)
    response.delete_cookie(SESSION_COOKIE_NAME, path="/")
    return response


# ---------------------------------------------------------------------------
# 动态客户端注册（RFC 7591 的受限实现）
# ---------------------------------------------------------------------------

# 自助注册只允许申请这几个权限；更大的范围必须由平台管理员登记后再开
SELF_SERVICE_SCOPES = (
    "openid",
    "profile.read",
    "school.read",
    "classroom.read",
    "device.read",
)


@router.post("/oauth/register", status_code=201)
async def dynamic_client_registration(request: Request, db: Session = Depends(get_db)):
    """公开客户端可以自助注册（要求域名归属校验），confidential 仍限平台管理员。"""
    try:
        body = json.loads(await request.body() or b"{}")
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="请求体必须是 JSON")
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求体必须是 JSON 对象")

    name = str(body.get("client_name", "") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="client_name 必填")
    redirect_uris = body.get("redirect_uris") or []
    if not isinstance(redirect_uris, list) or not redirect_uris:
        raise HTTPException(status_code=400, detail="redirect_uris 必填且为数组")
    redirect_uris = [str(uri).strip() for uri in redirect_uris]
    try:
        oauth_service.validate_redirect_uris(redirect_uris)
    except OAuthError as error:
        raise HTTPException(status_code=400, detail=error.description)

    auth_method = str(body.get("token_endpoint_auth_method", "none") or "none").strip()
    if auth_method not in {"none", "client_secret_basic", "client_secret_post"}:
        raise HTTPException(status_code=400, detail="不支持的 token_endpoint_auth_method")
    client_type = "public" if auth_method == "none" else "confidential"

    session_row = _optional_session(request, db)
    actor = session_row[1] if session_row else None
    is_admin = bool(actor and is_active_platform_admin(db, actor.id))
    if client_type == "confidential" and not is_admin:
        raise HTTPException(
            status_code=403,
            detail="confidential 客户端必须由平台管理员登记；公开应用请用 token_endpoint_auth_method=none",
        )

    raw_scope = str(body.get("scope", "") or "").strip()
    requested = raw_scope.split() or ["openid", "profile.read"]
    unknown = set(requested) - set(SELF_SERVICE_SCOPES)
    if unknown:
        raise HTTPException(
            status_code=400,
            detail="自助注册不支持这些 scope：" + "、".join(sorted(unknown)),
        )

    hosts = {host for host in _redirect_hosts(redirect_uris) if host}
    verified: list[str] = []
    for host in hosts:
        if not _verify_domain(host, _domain_token(host)):
            raise HTTPException(
                status_code=400,
                detail=f"域名 {host} 未通过归属校验：请把 token 放到 https://{host}{DOMAIN_VERIFY_PATH}",
            )
        verified.append(host)

    try:
        client, secret = oauth_service.create_client(
            db,
            name=name[:80],
            client_type=client_type,
            redirect_uris=redirect_uris,
            allowed_scopes=[scope for scope in SELF_SERVICE_SCOPES if scope in set(requested)],
            description=str(body.get("client_uri") or "")[:500] or None,
            homepage_url=str(body.get("client_uri") or "")[:300] or None,
            verified_domains=verified,
            owner_user_id=actor.id if actor else None,
        )
    except OAuthError as error:
        raise HTTPException(status_code=error.status_code, detail=error.description)

    _audit(
        db,
        user=actor,
        actor_name=actor.display_name if actor else "self-registered",
        action="oauth.client.register",
        detail=(
            f"动态注册 {client.client_id}（{client.name}，{client.client_type}，"
            f"scope={' '.join(client.allowed_scopes)}）"
        ),
    )
    db.commit()

    payload = {
        "client_id": client.client_id,
        "client_id_issued_at": int(client.created_at.timestamp()),
        "client_name": client.name,
        "client_type": client.client_type,
        "redirect_uris": client.redirect_uris,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": auth_method,
        "scope": oauth_service.scope_text(
            (["openid"] if "openid" in requested else []) + client.allowed_scopes
        ),
        "verified_domains": client.verified_domains,
    }
    if secret:
        payload["client_secret"] = secret
        payload["client_secret_expires_at"] = 0
    return payload


# ---------------------------------------------------------------------------
# 元数据
# ---------------------------------------------------------------------------


def _discovery_payload() -> dict:
    base = oauth_service.issuer()
    return {
        "issuer": base,
        "authorization_endpoint": base + "/oauth/authorize",
        "token_endpoint": base + "/oauth/token",
        "introspection_endpoint": base + "/oauth/introspect",
        "revocation_endpoint": base + "/oauth/revoke",
        "userinfo_endpoint": base + "/oauth/userinfo",
        "jwks_uri": base + "/oauth/jwks.json",
        "registration_endpoint": base + "/oauth/register",
        "end_session_endpoint": base + "/oauth/end_session",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token", "client_credentials"],
        "token_endpoint_auth_methods_supported": [
            "client_secret_post",
            "client_secret_basic",
            "none",
        ],
        "code_challenge_methods_supported": ["S256"],
        "scopes_supported": ["openid", *oauth_service.SCOPE_ORDER],
        "subject_types_supported": ["public"],
        "id_token_signing_alg_values_supported": signing.algs_supported(),
        "claims_supported": [
            "sub",
            "name",
            "preferred_username",
            "school_id",
            "role",
        ],
    }


@router.get("/.well-known/oauth-authorization-server")
def oauth_metadata():
    return JSONResponse(_discovery_payload(), headers={"Cache-Control": "public, max-age=300"})


@router.get("/.well-known/openid-configuration")
def oidc_metadata():
    return JSONResponse(_discovery_payload(), headers={"Cache-Control": "public, max-age=300"})


@router.get("/oauth/jwks.json")
def jwks():
    return JSONResponse(signing.jwks(), headers={"Cache-Control": "public, max-age=300"})


# ---------------------------------------------------------------------------
# 客户端登记（平台管理员）
# ---------------------------------------------------------------------------


def _client_public_view(client: OAuthClient) -> dict:
    return {
        "client_id": client.client_id,
        "name": client.name,
        "description": client.description,
        "homepage_url": client.homepage_url,
        "logo_url": client.logo_url,
        "client_type": client.client_type,
        "redirect_uris": client.redirect_uris,
        "allowed_scopes": client.allowed_scopes,
        "allowed_origins": client.allowed_origins,
        "verified_domains": client.verified_domains,
        "status": client.status,
        "created_at": client.created_at,
        "secret_rotated_at": client.secret_rotated_at,
    }


def _redirect_hosts(uris: list[str]) -> set[str]:
    from urllib.parse import urlparse

    return {urlparse(uri).hostname or "" for uri in uris if uri}


def _verify_domain(domain: str, token: str) -> bool:
    url = f"https://{domain}{DOMAIN_VERIFY_PATH}"
    try:
        response = httpx.get(url, timeout=5.0, follow_redirects=True)
    except httpx.HTTPError as error:
        logger.warning("Domain verification failed for %s: %s", domain, error)
        return False
    if response.status_code != 200:
        return False
    return token.strip() in response.text


@router.post("/oauth/domain-token", response_model=DomainTokenResponse)
def domain_token(
    payload: DomainTokenRequest,
    current: dict = Depends(require_platform_admin),
):
    domain = payload.domain.strip().lower()
    token = _domain_token(domain)
    return DomainTokenResponse(
        domain=domain,
        url=f"https://{domain}{DOMAIN_VERIFY_PATH}",
        token=token,
        instruction="把 token 写入上面这个 URL 指向的文本文件，再用 skip_domain_check=false 提交登记。",
    )


@router.post("/oauth/clients", status_code=201)
def create_oauth_client(
    payload: ClientCreateRequest,
    current: dict = Depends(require_platform_admin),
    db: Session = Depends(get_db),
):
    actor = current["user"]
    hosts = _redirect_hosts(payload.redirect_uris)
    verified: list[str] = []

    if hosts and "*" not in hosts:
        if payload.skip_domain_check:
            if not is_active_super_admin(db, actor.id):
                raise HTTPException(status_code=403, detail="只有最高管理员可以跳过域名校验")
        else:
            for host in hosts:
                if not _verify_domain(host, _domain_token(host)):
                    raise HTTPException(
                        status_code=400,
                        detail=f"域名 {host} 未通过归属校验：请把 token 放到 https://{host}{DOMAIN_VERIFY_PATH}",
                    )
                verified.append(host)

    try:
        client, secret = oauth_service.create_client(
            db,
            name=payload.name,
            client_type=payload.client_type,
            redirect_uris=payload.redirect_uris,
            allowed_scopes=payload.allowed_scopes,
            description=payload.description,
            homepage_url=payload.homepage_url,
            logo_url=payload.logo_url,
            allowed_origins=payload.allowed_origins,
            verified_domains=verified,
            owner_user_id=actor.id,
        )
    except OAuthError as error:
        raise HTTPException(status_code=error.status_code, detail=error.description)

    _audit(
        db,
        user=actor,
        action="oauth.client.create",
        detail=(
            f"登记客户端 {client.client_id}（{client.name}，{client.client_type}，"
            f"scope={' '.join(client.allowed_scopes)}，域名校验={'跳过' if payload.skip_domain_check else '通过'}）"
        ),
    )
    db.commit()
    body = _client_public_view(client)
    # secret 只在创建时返回一次
    body["client_secret"] = secret
    return body


@router.get("/oauth/clients")
def list_oauth_clients(
    current: dict = Depends(require_platform_admin),
    db: Session = Depends(get_db),
):
    clients = db.scalars(select(OAuthClient).order_by(OAuthClient.id)).all()
    return {"items": [_client_public_view(client) for client in clients]}


@router.patch("/oauth/clients/{client_id}")
def update_oauth_client(
    client_id: str,
    payload: ClientUpdateRequest,
    current: dict = Depends(require_platform_admin),
    db: Session = Depends(get_db),
):
    actor = current["user"]
    client = db.scalar(select(OAuthClient).where(OAuthClient.client_id == client_id))
    if client is None:
        raise HTTPException(status_code=404, detail="客户端不存在")

    changes: list[str] = []
    if payload.name is not None:
        client.name = payload.name.strip()[:80]
        changes.append("名称")
    if payload.description is not None:
        client.description = payload.description.strip() or None
        changes.append("说明")
    if payload.homepage_url is not None:
        client.homepage_url = payload.homepage_url.strip() or None
        changes.append("主页")
    if payload.logo_url is not None:
        client.logo_url = payload.logo_url.strip() or None
        changes.append("图标")
    if payload.allowed_origins is not None:
        client.allowed_origins = list(dict.fromkeys(payload.allowed_origins))
        changes.append("来源域名")
    if payload.allowed_scopes is not None:
        unknown = set(payload.allowed_scopes) - set(oauth_service.SCOPES)
        if unknown:
            raise HTTPException(status_code=400, detail="不支持的 scope：" + "、".join(sorted(unknown)))
        client.allowed_scopes = [scope for scope in oauth_service.SCOPE_ORDER if scope in set(payload.allowed_scopes)]
        changes.append("授权范围")
    if payload.redirect_uris is not None:
        try:
            oauth_service.validate_redirect_uris(payload.redirect_uris)
        except OAuthError as error:
            raise HTTPException(status_code=400, detail=error.description)
        if payload.skip_domain_check:
            if not is_active_super_admin(db, actor.id):
                raise HTTPException(status_code=403, detail="只有最高管理员可以跳过域名校验")
        else:
            for host in _redirect_hosts(payload.redirect_uris):
                if not _verify_domain(host, _domain_token(host)):
                    raise HTTPException(
                        status_code=400,
                        detail=f"域名 {host} 未通过归属校验，改回调地址需要重新验证",
                    )
        client.redirect_uris = list(dict.fromkeys(payload.redirect_uris))
        changes.append("回调地址")
    if payload.status is not None:
        client.status = payload.status
        changes.append("状态→" + payload.status)
    client.updated_at = datetime.now(timezone.utc)

    _audit(
        db,
        user=actor,
        action="oauth.client.update",
        detail=f"更新客户端 {client.client_id}：" + ("、".join(changes) or "无变化"),
    )
    db.commit()
    return _client_public_view(client)


@router.post("/oauth/clients/{client_id}/rotate-secret")
def rotate_client_secret(
    client_id: str,
    current: dict = Depends(require_platform_admin),
    db: Session = Depends(get_db),
):
    actor = current["user"]
    client = db.scalar(select(OAuthClient).where(OAuthClient.client_id == client_id))
    if client is None:
        raise HTTPException(status_code=404, detail="客户端不存在")
    try:
        secret = oauth_service.rotate_client_secret(db, client)
    except OAuthError as error:
        raise HTTPException(status_code=400, detail=error.description)

    _audit(
        db,
        user=actor,
        action="oauth.client.update",
        detail=f"轮换 {client_id} 的 client_secret（旧密钥保留 24 小时）",
    )
    db.commit()
    return {"client_id": client_id, "client_secret": secret, "previous_valid_until_hours": 24}


@router.delete("/oauth/clients/{client_id}")
def revoke_oauth_client(
    client_id: str,
    current: dict = Depends(require_platform_admin),
    db: Session = Depends(get_db),
):
    actor = current["user"]
    client = db.scalar(select(OAuthClient).where(OAuthClient.client_id == client_id))
    if client is None:
        raise HTTPException(status_code=404, detail="客户端不存在")
    client.status = "revoked"
    client.updated_at = datetime.now(timezone.utc)

    families = {
        row[0]
        for row in db.execute(
            select(OAuthRefreshToken.family_id).where(
                OAuthRefreshToken.client_id == client_id,
                OAuthRefreshToken.revoked_at.is_(None),
            )
        ).all()
    }
    for family_id in families:
        oauth_service.revoke_family(db, family_id)

    _audit(
        db,
        user=actor,
        action="oauth.client.revoke",
        detail=f"吊销客户端 {client_id}，同时撤销 {len(families)} 条登录链",
    )
    db.commit()
    return {"client_id": client_id, "status": "revoked", "revoked_families": len(families)}
