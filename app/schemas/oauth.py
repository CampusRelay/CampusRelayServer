"""OAuth 客户端登记相关的请求/响应模型。"""

from __future__ import annotations

from pydantic import BaseModel, Field


class ClientCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    client_type: str = Field(default="confidential")
    redirect_uris: list[str] = Field(min_length=1, max_length=10)
    allowed_scopes: list[str] = Field(min_length=1)
    description: str | None = None
    homepage_url: str | None = None
    logo_url: str | None = None
    allowed_origins: list[str] = Field(default_factory=list)
    # 跳过域名归属校验（仅超级管理员可用，会写审计）
    skip_domain_check: bool = False


class ClientUpdateRequest(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    description: str | None = None
    homepage_url: str | None = None
    logo_url: str | None = None
    redirect_uris: list[str] | None = None
    allowed_scopes: list[str] | None = None
    allowed_origins: list[str] | None = None
    status: str | None = Field(default=None, pattern="^(active|suspended|revoked)$")
    skip_domain_check: bool = False


class DomainTokenRequest(BaseModel):
    domain: str = Field(min_length=3, max_length=253)


class DomainTokenResponse(BaseModel):
    domain: str
    url: str
    token: str
    instruction: str
