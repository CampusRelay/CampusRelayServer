"""用 access token 调 CR 接口时的鉴权依赖。

与 Cookie 会话并存：业务接口可以写成「Cookie 或 Bearer 二选一」，
但 OAuth 这条路径上还要额外校验 scope 与学校归属。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import OAuthClient, School, User
from app.services import oauth as oauth_service
from app.services.oauth_errors import OAuthError


@dataclass
class OAuthIdentity:
    client: OAuthClient
    user: User
    scopes: list[str] = field(default_factory=list)
    school_id: int | None = None
    role: str = "member"
    username: str = ""
    claims: dict = field(default_factory=dict)

    def has(self, scope: str) -> bool:
        return scope in self.scopes


def _bearer_token(request: Request) -> str | None:
    authorization = request.headers.get("Authorization", "")
    if authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
        if token:
            return token
    return None


def get_oauth_identity(
    request: Request,
    db: Session = Depends(get_db),
) -> OAuthIdentity:
    token = _bearer_token(request)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing OAuth access token",
            headers={"WWW-Authenticate": 'Bearer realm="campusrelay"'},
        )

    try:
        claims = oauth_service.verify_jwt(token)
    except OAuthError:
        claims = None
    if not claims or claims.get("token_type") != "access_token":
        raise _unauthorized("invalid_token")

    if oauth_service.is_token_revoked(db, claims):
        raise _unauthorized("token_revoked")

    user = db.get(User, int(claims.get("sub", 0) or 0))
    if user is None or user.status != "active":
        raise _unauthorized("invalid_token")

    client = db.scalar(
        select(OAuthClient).where(OAuthClient.client_id == claims.get("aud"))
    )
    if client is None or client.status != "active":
        raise _unauthorized("invalid_client")

    school_id = claims.get("school_id")
    role = claims.get("role") or "member"

    # 令牌签发后成员关系可能已变：每次请求都复核一次。
    if school_id is not None and role != "platform_admin":
        current_role = oauth_service.school_role(db, user.id, int(school_id))
        if current_role is None:
            raise _unauthorized("membership_revoked")
        role = current_role
    if school_id is not None:
        school = db.scalar(
            select(School).where(School.id == int(school_id), School.status == "active")
        )
        if school is None:
            raise _unauthorized("school_inactive")

    return OAuthIdentity(
        client=client,
        user=user,
        scopes=str(claims.get("scope", "")).split(),
        school_id=int(school_id) if school_id is not None else None,
        role=role,
        username=str(claims.get("username", user.username)),
        claims=claims,
    )


def _unauthorized(reason: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=f"Invalid access token: {reason}",
        headers={"WWW-Authenticate": f'Bearer error="invalid_token", error_description="{reason}"'},
    )


def require_oauth_scope(*scopes: str):
    """生成一个要求指定 scope 的依赖，可叠加在普通接口上。"""

    def dependency(identity: OAuthIdentity = Depends(get_oauth_identity)) -> OAuthIdentity:
        missing = [scope for scope in scopes if not identity.has(scope)]
        if missing:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Missing scope: " + " ".join(missing),
                headers={
                    "WWW-Authenticate": (
                        'Bearer error="insufficient_scope", '
                        f'scope="{ " ".join(scopes) }"'
                    )
                },
            )
        return identity

    return dependency


def school_from_header(
    identity: OAuthIdentity = Depends(get_oauth_identity),
    x_school_id: str | None = Header(default=None, alias="X-School-Id"),
) -> OAuthIdentity:
    """平台管理员的令牌不绑定学校，允许用 `X-School-Id` 指定目标学校。"""
    if x_school_id is None:
        return identity
    if identity.role != "platform_admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="X-School-Id is only allowed for platform administrators",
        )
    try:
        school_id = int(x_school_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="X-School-Id must be an integer")
    return OAuthIdentity(
        client=identity.client,
        user=identity.user,
        scopes=identity.scopes,
        school_id=school_id,
        role=identity.role,
        username=identity.username,
        claims=identity.claims,
    )
