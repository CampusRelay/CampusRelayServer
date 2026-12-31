"""OAuth 2.1 授权中心的核心逻辑。

这里只放纯函数与数据库操作，不感知 HTTP：路由层负责参数校验与响应，
依赖层（app.auth.oauth）负责把 access token 还原成身份。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.services import oauth_signing as signing
from app.services.oauth_errors import OAuthError
from app.models import (
    OAuthAuthorizationCode,
    OAuthClient,
    OAuthConsent,
    OAuthRefreshToken,
    OAuthRevokedToken,
    School,
    SchoolMembership,
    User,
)

ACCESS_TOKEN_TTL = 15 * 60          # 15 分钟：配合每请求复核成员关系
REFRESH_TOKEN_TTL = 30 * 24 * 60 * 60
AUTHORIZATION_CODE_TTL = 60         # 60 秒，一次性
CONSENT_TTL = 180 * 24 * 60 * 60    # 授权过的客户端半年内不再打扰

CLIENT_ID_PREFIX = "cr_"
REFRESH_PREFIX = "rt_"
SECRET_ROTATION_GRACE = 24 * 60 * 60

# scope -> (授权页标题, 给用户看的说明)
SCOPES: dict[str, tuple[str, str]] = {
    "profile.read": ("读取你的基本资料", "用户 ID、用户名、显示名称"),
    "school.read": ("查看学校信息", "学校名称、编码与班级列表"),
    "school.members.read": ("查看成员名单", "校内教师与学生名单"),
    "classroom.read": ("查看班级", "班级信息与班级成员"),
    "classroom.write": ("管理班级", "申请、审批与调整班级成员"),
    "device.read": ("查看设备", "教室设备列表与诊断报告"),
    "device.command": ("控制设备", "下发配置、重启设备等高危操作"),
    "message.send": ("发送消息", "以你的身份向班级或全校发送通知"),
    "audit.read": ("查看审计日志", "登录、设备、消息等操作记录"),
}

SCOPE_ORDER: list[str] = list(SCOPES)

# 学校内角色对应的 scope 上限（平台管理员单独叠加）
ROLE_SCOPES: dict[str, set[str]] = {
    "owner": {
        "profile.read",
        "school.read",
        "school.members.read",
        "classroom.read",
        "classroom.write",
        "device.read",
        "device.command",
        "message.send",
        "audit.read",
    },
    "admin": {
        "profile.read",
        "school.read",
        "school.members.read",
        "classroom.read",
        "classroom.write",
        "device.read",
        "message.send",
    },
    "teacher": {
        "profile.read",
        "school.read",
        "classroom.read",
        "message.send",
    },
    "student": {
        "profile.read",
        "school.read",
        "classroom.read",
    },
}

PLATFORM_ADMIN_SCOPES = {
    "profile.read",
    "school.read",
    "school.members.read",
    "classroom.read",
    "device.read",
    "audit.read",
}

CLIENT_TYPES = {"confidential", "public", "first_party"}




# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def now() -> datetime:
    return datetime.now(timezone.utc)


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def b64url_decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def new_client_id() -> str:
    return CLIENT_ID_PREFIX + secrets.token_hex(16)


def new_secret(prefix: str = "") -> str:
    return prefix + secrets.token_urlsafe(32)


def new_family_id() -> str:
    return str(uuid.uuid4())


def issuer() -> str:
    return os.getenv("OAUTH_ISSUER", "https://cr.orlyn.top").rstrip("/")


def parse_scope(value: str | None) -> list[str]:
    """把空格分隔的 scope 字符串拆成去重、按固定顺序排列的列表。"""
    if not value:
        return []
    requested = {item for item in value.replace(",", " ").split() if item}
    unknown = requested - set(SCOPES)
    if unknown:
        raise OAuthError("invalid_scope", "不支持的权限：" + "、".join(sorted(unknown)))
    return [scope for scope in SCOPE_ORDER if scope in requested]


def scope_text(scopes: list[str]) -> str:
    return " ".join(scopes)


# ---------------------------------------------------------------------------
# JWT（签名实现见 oauth_signing：生产用 RS256 + OpenSSL，本地可用 HS256）
# ---------------------------------------------------------------------------


def sign_jwt(claims: dict) -> str:
    return signing.encode(claims)


def verify_jwt(token: str) -> dict | None:
    try:
        return signing.decode(token)
    except OAuthError:
        return None


# ---------------------------------------------------------------------------
# 权限上限
# ---------------------------------------------------------------------------


def school_role(db: Session, user_id: int, school_id: int | None) -> str | None:
    """返回用户在该校的有效角色；学校停用或成员被停用都视为没有角色。"""
    if school_id is None:
        return None
    row = db.execute(
        select(SchoolMembership.role)
        .join(School, School.id == SchoolMembership.school_id)
        .where(
            SchoolMembership.user_id == user_id,
            SchoolMembership.school_id == school_id,
            SchoolMembership.status == "active",
            School.status == "active",
        )
    ).first()
    return row[0] if row else None


def is_platform_admin(db: Session, user_id: int) -> bool:
    from app.auth.dependencies import is_active_platform_admin

    return is_active_platform_admin(db, user_id)


def max_scopes_for(
    db: Session,
    user: User,
    school_id: int | None,
    *,
    platform_admin: bool | None = None,
) -> list[str]:
    """这个用户在这所学校里最多能拿到哪些 scope。"""
    allowed: set[str] = {"profile.read"}
    if school_id is not None:
        role = school_role(db, user.id, school_id)
        if role:
            allowed |= ROLE_SCOPES.get(role, set())
    if platform_admin is None:
        platform_admin = is_platform_admin(db, user.id)
    if platform_admin:
        allowed |= PLATFORM_ADMIN_SCOPES
    return [scope for scope in SCOPE_ORDER if scope in allowed]


def role_label(db: Session, user_id: int, school_id: int | None) -> str:
    if is_platform_admin(db, user_id):
        return "platform_admin"
    return school_role(db, user_id, school_id) or "member"


# ---------------------------------------------------------------------------
# 客户端
# ---------------------------------------------------------------------------


def validate_redirect_uris(uris: list[str]) -> None:
    if not uris:
        raise OAuthError("invalid_request", "至少登记一个回调地址")
    for uri in uris:
        if not isinstance(uri, str) or not uri.startswith("https://"):
            # 本地调试允许 http://127.0.0.1 与 http://localhost
            if not (uri.startswith("http://127.0.0.1") or uri.startswith("http://localhost")):
                raise OAuthError("invalid_request", f"回调地址必须是 https：{uri}")
        if "#" in uri:
            raise OAuthError("invalid_request", f"回调地址不能带锚点：{uri}")


def create_client(
    db: Session,
    *,
    name: str,
    client_type: str,
    redirect_uris: list[str],
    allowed_scopes: list[str],
    description: str | None = None,
    homepage_url: str | None = None,
    logo_url: str | None = None,
    allowed_origins: list[str] | None = None,
    verified_domains: list[str] | None = None,
    owner_user_id: int | None = None,
) -> tuple[OAuthClient, str | None]:
    if client_type not in CLIENT_TYPES:
        raise OAuthError("invalid_request", "客户端类型不合法")
    validate_redirect_uris(redirect_uris)
    if not allowed_scopes:
        raise OAuthError("invalid_request", "至少要允许一个 scope")
    if client_type == "first_party" and not (allowed_origins or []):
        raise OAuthError("invalid_request", "first_party 客户端必须登记来源域名")

    secret = None
    secret_hash = None
    if client_type == "confidential":
        secret = new_secret()
        secret_hash = sha256_hex(secret)

    client = OAuthClient(
        client_id=new_client_id(),
        client_secret_hash=secret_hash,
        name=name.strip()[:80],
        description=(description or "").strip() or None,
        homepage_url=(homepage_url or "").strip() or None,
        logo_url=(logo_url or "").strip() or None,
        client_type=client_type,
        redirect_uris=list(dict.fromkeys(redirect_uris)),
        allowed_scopes=[scope for scope in SCOPE_ORDER if scope in set(allowed_scopes)],
        allowed_origins=list(dict.fromkeys(allowed_origins or [])),
        verified_domains=list(dict.fromkeys(verified_domains or [])),
        owner_user_id=owner_user_id,
        status="active",
        created_at=now(),
        updated_at=now(),
    )
    db.add(client)
    db.flush()
    return client, secret


def rotate_client_secret(db: Session, client: OAuthClient) -> str:
    if client.client_type != "confidential":
        raise OAuthError("invalid_request", "public 客户端没有 secret")
    secret = new_secret()
    moment = now()
    client.previous_secret_hash = client.client_secret_hash
    client.previous_secret_expires_at = moment + timedelta(seconds=SECRET_ROTATION_GRACE)
    client.client_secret_hash = sha256_hex(secret)
    client.secret_rotated_at = moment
    client.updated_at = moment
    db.flush()
    return secret


def verify_client_secret(client: OAuthClient, secret: str | None) -> None:
    if client.client_type != "confidential":
        if secret:
            raise OAuthError("invalid_client", "public 客户端不需要 secret", status_code=401)
        return
    if not secret:
        raise OAuthError("invalid_client", "缺少 client_secret", status_code=401)
    digest = sha256_hex(secret)
    if client.client_secret_hash and hmac.compare_digest(digest, client.client_secret_hash):
        return
    if (
        client.previous_secret_hash
        and client.previous_secret_expires_at
        and client.previous_secret_expires_at > now()
        and hmac.compare_digest(digest, client.previous_secret_hash)
    ):
        return
    raise OAuthError("invalid_client", "client_secret 不正确", status_code=401)


def get_client(db: Session, client_id: str) -> OAuthClient:
    client = db.scalar(select(OAuthClient).where(OAuthClient.client_id == client_id))
    if client is None:
        raise OAuthError("invalid_client", "客户端不存在", status_code=401)
    if client.status != "active":
        raise OAuthError("invalid_client", "客户端已被停用", status_code=401)
    return client


def check_redirect_uri(client: OAuthClient, redirect_uri: str) -> str:
    """逐字符比对，不做前缀匹配、不做通配。"""
    if redirect_uri not in (client.redirect_uris or []):
        raise OAuthError("invalid_request", "回调地址未登记")
    return redirect_uri


# ---------------------------------------------------------------------------
# PKCE
# ---------------------------------------------------------------------------


def verify_pkce(verifier: str | None, challenge: str) -> bool:
    if not verifier or not challenge:
        return False
    if not 43 <= len(verifier) <= 128:
        return False
    computed = b64url_encode(hashlib.sha256(verifier.encode("ascii")).digest())
    return hmac.compare_digest(computed, challenge)


# ---------------------------------------------------------------------------
# 授权码
# ---------------------------------------------------------------------------


def issue_code(
    db: Session,
    *,
    client: OAuthClient,
    user_id: int,
    school_id: int | None,
    scopes: list[str],
    redirect_uri: str,
    code_challenge: str,
    code_challenge_method: str,
    nonce: str | None = None,
) -> str:
    raw = secrets.token_urlsafe(32)
    moment = now()
    db.add(
        OAuthAuthorizationCode(
            code_hash=sha256_hex(raw),
            client_id=client.client_id,
            user_id=user_id,
            school_id=school_id,
            scopes=scopes,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            nonce=nonce,
            created_at=moment,
            expires_at=moment + timedelta(seconds=AUTHORIZATION_CODE_TTL),
        )
    )
    db.flush()
    return raw


def consume_code(
    db: Session,
    *,
    raw_code: str,
    client: OAuthClient,
    redirect_uri: str,
    code_verifier: str | None,
) -> OAuthAuthorizationCode:
    """核销授权码；任何不一致都归成 invalid_grant，避免探测。"""
    record = db.scalar(
        select(OAuthAuthorizationCode).where(
            OAuthAuthorizationCode.code_hash == sha256_hex(raw_code)
        )
    )
    if record is None:
        raise OAuthError("invalid_grant", "授权码无效")
    if record.consumed_at is not None:
        # 已用过的 code 再出现一次，视为泄露，顺带清掉同 client 的未用码
        db.execute(
            delete(OAuthAuthorizationCode).where(
                OAuthAuthorizationCode.client_id == client.client_id,
                OAuthAuthorizationCode.user_id == record.user_id,
            )
        )
        db.flush()
        raise OAuthError("invalid_grant", "授权码无效", keep_state=True)
    if record.expires_at <= now():
        raise OAuthError("invalid_grant", "授权码无效")
    if record.client_id != client.client_id:
        raise OAuthError("invalid_grant", "授权码无效")
    if record.redirect_uri != redirect_uri:
        raise OAuthError("invalid_grant", "授权码无效")
    if not verify_pkce(code_verifier, record.code_challenge):
        raise OAuthError("invalid_grant", "授权码无效")

    record.consumed_at = now()
    db.flush()
    return record


# ---------------------------------------------------------------------------
# 令牌
# ---------------------------------------------------------------------------


def issue_access_token(
    db: Session,
    *,
    user: User,
    client: OAuthClient,
    school_id: int | None,
    scopes: list[str],
    family_id: str,
) -> tuple[str, str, datetime]:
    moment = now()
    expires_at = moment + timedelta(seconds=ACCESS_TOKEN_TTL)
    jti = secrets.token_hex(16)
    claims = {
        "iss": issuer(),
        "sub": str(user.id),
        "aud": client.client_id,
        "sid": family_id,
        "jti": jti,
        "scope": scope_text(scopes),
        "school_id": school_id,
        "role": role_label(db, user.id, school_id),
        "username": user.username,
        "iat": int(moment.timestamp()),
        "exp": int(expires_at.timestamp()),
        "token_type": "access_token",
    }
    return sign_jwt(claims), jti, expires_at


def issue_refresh_token(
    db: Session,
    *,
    user_id: int,
    client_id: str,
    school_id: int | None,
    scopes: list[str],
    family_id: str,
) -> str:
    raw = new_secret(REFRESH_PREFIX)
    moment = now()
    db.add(
        OAuthRefreshToken(
            token_hash=sha256_hex(raw),
            family_id=family_id,
            client_id=client_id,
            user_id=user_id,
            school_id=school_id,
            scopes=scopes,
            created_at=moment,
            expires_at=moment + timedelta(seconds=REFRESH_TOKEN_TTL),
        )
    )
    db.flush()
    return raw


def issue_id_token(
    db: Session,
    *,
    user: User,
    client: OAuthClient,
    school_id: int | None,
    nonce: str | None,
) -> str:
    """OIDC 的 id_token，与 access token 用同一把签名密钥。

    RS256 模式下客户端用 `/oauth/jwks.json` 里的公钥验签；
    HS256 模式下只有拿得到 `OAUTH_TOKEN_SECRET` 的内部服务能验，因此
    生产环境务必配置私钥（见 README「OAuth 授权中心」一节）。
    """
    moment = now()
    claims = {
        "iss": issuer(),
        "sub": str(user.id),
        "aud": client.client_id,
        "azp": client.client_id,
        "iat": int(moment.timestamp()),
        "exp": int((moment + timedelta(seconds=ACCESS_TOKEN_TTL)).timestamp()),
        "auth_time": int(moment.timestamp()),
        "name": user.display_name,
        "preferred_username": user.username,
        "school_id": school_id,
        "role": role_label(db, user.id, school_id),
    }
    if nonce:
        claims["nonce"] = nonce
    return sign_jwt(claims)


def rotate_refresh_token(
    db: Session,
    *,
    raw_token: str,
    client: OAuthClient,
) -> tuple[OAuthRefreshToken, str]:
    """校验刷新令牌并轮换；检测到重放时撤销整条链。"""
    record = db.scalar(
        select(OAuthRefreshToken).where(
            OAuthRefreshToken.token_hash == sha256_hex(raw_token)
        )
    )
    if record is None:
        raise OAuthError("invalid_grant", "刷新令牌无效")
    if record.client_id != client.client_id:
        # 别的客户端拿来的 token，不算重放，直接拒绝
        raise OAuthError("invalid_grant", "刷新令牌无效")
    if record.revoked_at is not None:
        raise OAuthError("invalid_grant", "刷新令牌已撤销")
    if record.expires_at <= now():
        raise OAuthError("invalid_grant", "刷新令牌已过期")
    if record.rotated_at is not None:
        # 旧令牌被重放：整条链作废（RFC 6749 §10.4 的建议做法）
        revoke_family(db, record.family_id)
        raise OAuthError("invalid_grant", "刷新令牌已被使用", keep_state=True)

    record.rotated_at = now()
    new_raw = issue_refresh_token(
        db,
        user_id=record.user_id,
        client_id=record.client_id,
        school_id=record.school_id,
        scopes=record.scopes or [],
        family_id=record.family_id,
    )
    db.flush()
    return record, new_raw


def revoke_family(db: Session, family_id: str) -> None:
    """撤销一条登录链：refresh 全废，并让 15 分钟内到期的 access 立刻失效。"""
    moment = now()
    rows = db.scalars(
        select(OAuthRefreshToken).where(
            OAuthRefreshToken.family_id == family_id,
            OAuthRefreshToken.revoked_at.is_(None),
        )
    ).all()
    for row in rows:
        row.revoked_at = moment
    db.merge(
        OAuthRevokedToken(
            jti=f"sid:{family_id}",
            expires_at=moment + timedelta(seconds=ACCESS_TOKEN_TTL),
        )
    )
    db.flush()


def revoke_user_tokens(db: Session, user_id: int) -> int:
    families = {
        row[0]
        for row in db.execute(
            select(OAuthRefreshToken.family_id).where(
                OAuthRefreshToken.user_id == user_id,
                OAuthRefreshToken.revoked_at.is_(None),
            )
        ).all()
    }
    for family_id in families:
        revoke_family(db, family_id)
    return len(families)


def revoke_user_client_tokens(db: Session, user_id: int, client_id: str) -> int:
    """撤销某个用户对某个客户端的全部登录链（登出时用）。"""
    families = {
        row[0]
        for row in db.execute(
            select(OAuthRefreshToken.family_id).where(
                OAuthRefreshToken.user_id == user_id,
                OAuthRefreshToken.client_id == client_id,
                OAuthRefreshToken.revoked_at.is_(None),
            )
        ).all()
    }
    for family_id in families:
        revoke_family(db, family_id)
    return len(families)


def revoke_access_token(db: Session, claims: dict) -> None:
    expires_at = datetime.fromtimestamp(float(claims["exp"]), tz=timezone.utc)
    db.merge(OAuthRevokedToken(jti=str(claims["jti"]), expires_at=expires_at))
    db.flush()


def is_token_revoked(db: Session, claims: dict) -> bool:
    """jti 或所在登录链被撤销，都算失效。"""
    moment = now()
    keys = [str(claims.get("jti", "")), f"sid:{claims.get('sid', '')}"]
    row = db.execute(
        select(OAuthRevokedToken.jti).where(
            OAuthRevokedToken.jti.in_(keys),
            OAuthRevokedToken.expires_at > moment,
        )
    ).first()
    return row is not None


# ---------------------------------------------------------------------------
# 同意记录
# ---------------------------------------------------------------------------


def find_consent(
    db: Session, *, client_id: str, user_id: int, school_id: int | None, scopes: list[str]
) -> OAuthConsent | None:
    consent = db.scalar(
        select(OAuthConsent).where(
            OAuthConsent.client_id == client_id,
            OAuthConsent.user_id == user_id,
            OAuthConsent.school_id == school_id,
            OAuthConsent.revoked_at.is_(None),
        )
    )
    if consent is None:
        return None
    granted = set(consent.scopes or [])
    if not set(scopes).issubset(granted):
        return None
    if consent.granted_at and consent.granted_at < now() - timedelta(seconds=CONSENT_TTL):
        return None
    return consent


def remember_consent(
    db: Session, *, client_id: str, user_id: int, school_id: int | None, scopes: list[str]
) -> None:
    consent = db.scalar(
        select(OAuthConsent).where(
            OAuthConsent.client_id == client_id,
            OAuthConsent.user_id == user_id,
            OAuthConsent.school_id == school_id,
        )
    )
    if consent is None:
        db.add(
            OAuthConsent(
                client_id=client_id,
                user_id=user_id,
                school_id=school_id,
                scopes=scopes,
                granted_at=now(),
                last_used_at=now(),
            )
        )
    else:
        consent.scopes = scopes
        consent.revoked_at = None
        consent.granted_at = now()
        consent.last_used_at = now()
    db.flush()


# ---------------------------------------------------------------------------
# 清理
# ---------------------------------------------------------------------------


def purge_expired(db: Session, moment: datetime | None = None) -> int:
    """删掉过期的授权码、黑名单记录与早已过期的刷新令牌。"""
    moment = moment or now()
    removed = 0
    result = db.execute(
        delete(OAuthAuthorizationCode).where(
            OAuthAuthorizationCode.expires_at < moment - timedelta(minutes=10)
        )
    )
    removed += int(getattr(result, "rowcount", 0) or 0)

    result = db.execute(
        delete(OAuthRevokedToken).where(OAuthRevokedToken.expires_at < moment)
    )
    removed += int(getattr(result, "rowcount", 0) or 0)

    result = db.execute(
        delete(OAuthRefreshToken).where(
            OAuthRefreshToken.expires_at < moment - timedelta(days=1)
        )
    )
    removed += int(getattr(result, "rowcount", 0) or 0)
    db.commit()
    return removed
