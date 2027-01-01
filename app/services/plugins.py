"""插件体系的绑定码、绑定令牌与心跳判定。

这里只放与数据库无关的规则，方便路由层、测试和后台任务共用：

* 绑定码：6 位大写字母 + 数字，15 分钟有效、一次性使用、连续失败 5 次作废；
* 客户端令牌：``crp_`` 前缀 + 32 字节随机串，和设备的 ``device_secret`` 用同一种摘要
  （sha256），所以同一个令牌既能打插件接口，也能当客户端凭证调 ``/devices/{id}/...``；
* 心跳：插件每 30 秒发一次，超过 90 秒没来就算离线（读时实时计算，不依赖后台任务）。
"""

import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

from app.services.registration import get_pepper

HEARTBEAT_INTERVAL_SECONDS = 30
HEARTBEAT_TIMEOUT_SECONDS = 90
BIND_CODE_TTL = timedelta(minutes=15)
BIND_CODE_MAX_ATTEMPTS = 5
BIND_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
PLUGIN_TOKEN_PREFIX = "crp_"
PLUGIN_TOKEN_BYTES = 32

STATUS_ONLINE = "online"
STATUS_OFFLINE = "offline"
STATUS_REVOKED = "revoked"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _digest(purpose: str, value: str) -> str:
    payload = (purpose + ":" + value).encode("utf-8")
    return hmac.new(get_pepper(), payload, hashlib.sha256).hexdigest()


def generate_bind_code() -> str:
    """生成绑定码，保证至少含一个字母和一个数字。"""
    while True:
        code = "".join(secrets.choice(BIND_CODE_ALPHABET) for _ in range(6))
        if any(char.isalpha() for char in code) and any(char.isdigit() for char in code):
            return code


def hash_bind_code(code: str) -> str:
    return _digest("plugin-bind-code", code.strip().upper())


def new_binding_token() -> tuple[str, str]:
    """返回 (明文令牌, 令牌摘要)。明文只出现一次，库里只留摘要。"""
    token = PLUGIN_TOKEN_PREFIX + secrets.token_urlsafe(PLUGIN_TOKEN_BYTES)
    return token, hash_binding_token(token)


def hash_binding_token(token: str) -> str:
    """与 ``app.auth.device.hash_device_secret`` 保持一致，令牌可同时用于客户端接口。"""
    return hashlib.sha256(token.strip().encode("utf-8")).hexdigest()


def token_hint(token: str) -> str:
    """给后台列表展示用的提示串，例如 crp_AbCd…，不泄露完整令牌。"""
    visible = token[len(PLUGIN_TOKEN_PREFIX):][:4]
    return PLUGIN_TOKEN_PREFIX + visible


def hash_client_ip(ip_address: str) -> str:
    return _digest("plugin-ip", ip_address)


def binding_status(binding, now: datetime | None = None) -> str:
    """在线 / 离线 / 已解绑。只按最后心跳时间算，状态不需要后台任务维护。"""
    if binding.status == "revoked":
        return STATUS_REVOKED
    last = binding.last_heartbeat_at
    if last is None:
        return STATUS_OFFLINE
    moment = now or utc_now()
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    if moment - last <= timedelta(seconds=HEARTBEAT_TIMEOUT_SECONDS):
        return STATUS_ONLINE
    return STATUS_OFFLINE


def device_serial(plugin_slug: str, instance_id: str) -> str:
    """插件实例在 devices 表里的序列号：固定长度，避免 slug + instance 超长。"""
    digest = hashlib.sha256(instance_id.encode("utf-8")).hexdigest()[:16]
    return f"plugin:{plugin_slug}:{digest}"


def serialize_binding(binding, now: datetime | None = None) -> dict:
    plugin = binding.plugin
    return {
        "binding_id": binding.id,
        "plugin_id": binding.plugin_id,
        "plugin_slug": plugin.slug if plugin is not None else "",
        "plugin_name": plugin.name if plugin is not None else "",
        "school_id": binding.school_id,
        "instance_id": binding.instance_id,
        "device_id": binding.device_id,
        "version": binding.version,
        "status": binding_status(binding, now),
        "token_hint": binding.token_hint,
        "bound_at": binding.bound_at.isoformat() if binding.bound_at else None,
        "last_heartbeat_at": (
            binding.last_heartbeat_at.isoformat() if binding.last_heartbeat_at else None
        ),
        "revoked_at": binding.revoked_at.isoformat() if binding.revoked_at else None,
    }
