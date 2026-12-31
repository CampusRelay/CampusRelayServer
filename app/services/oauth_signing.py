"""JWT 签名与验签。

两种后端，按环境变量自动选择，业务代码只认 `sign_jwt` / `verify_jwt` / `jwks`：

- **RS256**（生产推荐）：`OAUTH_RSA_PRIVATE_KEY_PATH` 指向一份 PEM 私钥，
  签名交给系统自带的 OpenSSL 完成（`openssl dgst -sha256 -sign`），验签用
  RSA 公钥运算（e=65537）在进程内完成，约 1ms。公钥通过 `/oauth/jwks.json` 公开，
  第三方不需要共享任何密钥就能验签。
- **临时密钥**（零配置）：既没配私钥、也没有显式指定 `OAUTH_SIGNING_ALG=HS256`
  时，进程启动时用 `openssl genpkey` 生成一把临时 RSA 私钥（0600）并对外提供
  JWKS，保证第三方验签链路随时可用；重启后令牌失效，生产仍应挂长期私钥。
- **HS256**（仅本地调试，需显式 `OAUTH_SIGNING_ALG=HS256`）：对称签名，所有服务
  共用 `OAUTH_TOKEN_SECRET`，此时 JWKS 为空数组，只能走 introspection。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import subprocess
import tempfile
import threading
from datetime import datetime, timezone

from app.services.oauth_errors import OAuthError

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
_CACHE: dict[str, object] = {}
_EPHEMERAL_PATH: str | None = None

# SHA-256 的 DigestInfo 前缀（RFC 8017 §9.2 注 1）
_SHA256_DIGEST_INFO = bytes.fromhex("3031300d060960864801650304020105000420")


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def hs_secret() -> str:
    secret = os.getenv("OAUTH_TOKEN_SECRET", "").strip()
    if not secret:
        raise OAuthError("server_error", "服务端未配置 OAUTH_TOKEN_SECRET", status_code=500)
    return secret


def _hs256_forced() -> bool:
    return os.getenv("OAUTH_SIGNING_ALG", "").strip().upper() == "HS256"


def _ephemeral_key_path() -> str:
    """没配私钥时自动生成一把进程内 RSA 密钥，保证 JWKS 永远可用。

    密钥写到临时文件（权限 600），进程退出即随临时目录回收；令牌在重启后失效，
    所以生产环境仍然应该挂一份长期私钥到 `OAUTH_RSA_PRIVATE_KEY_PATH`。
    """
    global _EPHEMERAL_PATH
    with _LOCK:
        if _EPHEMERAL_PATH and os.path.exists(_EPHEMERAL_PATH):
            return _EPHEMERAL_PATH
        directory = tempfile.mkdtemp(prefix="campusrelay-oauth-")
        path = os.path.join(directory, "oauth-private.pem")
        result = subprocess.run(
            [
                "openssl", "genpkey",
                "-algorithm", "RSA",
                "-pkeyopt", "rsa_keygen_bits:2048",
                "-out", path,
            ],
            capture_output=True,
            check=False,
            timeout=30,
        )
        if result.returncode != 0 or not os.path.exists(path):
            raise OAuthError(
                "server_error",
                "未配置 OAUTH_RSA_PRIVATE_KEY_PATH 且无法自动生成临时密钥："
                + result.stderr.decode("utf-8", "ignore").strip()[:200],
                status_code=500,
            )
        os.chmod(path, 0o600)
        _EPHEMERAL_PATH = path
        logger.warning(
            "OAUTH_RSA_PRIVATE_KEY_PATH 未配置，已生成进程内临时 RSA 密钥（重启后令牌全部失效）：%s",
            path,
        )
        return path


def rsa_key_path() -> str:
    configured = os.getenv("OAUTH_RSA_PRIVATE_KEY_PATH", "").strip()
    if configured:
        return configured
    if _hs256_forced():
        return ""
    return _ephemeral_key_path()


def algorithm() -> str:
    return "RS256" if rsa_key_path() else "HS256"


def _run(args: list[str], data: bytes | None = None) -> bytes:
    result = subprocess.run(
        args, input=data, capture_output=True, check=False, timeout=10
    )
    if result.returncode != 0:
        raise OAuthError(
            "server_error",
            "RSA 签名失败：" + result.stderr.decode("utf-8", "ignore").strip()[:200],
            status_code=500,
        )
    return result.stdout


def _rsa_public_numbers() -> tuple[int, int, bytes]:
    """读取私钥对应的模数，指数按 OpenSSL 默认的 65537 处理。"""
    path = rsa_key_path()
    with _LOCK:
        cached = _CACHE.get(path)
    if cached:
        return cached  # type: ignore[return-value]

    output = _run(["openssl", "rsa", "-in", path, "-noout", "-modulus"])
    text = output.decode("ascii", "ignore").strip()
    if not text.startswith("Modulus="):
        raise OAuthError("server_error", "无法读取 RSA 私钥模数", status_code=500)
    modulus_hex = text.split("=", 1)[1].strip()
    n = int(modulus_hex, 16)
    e = 65537
    n_bytes = n.to_bytes((n.bit_length() + 7) // 8, "big")
    value = (n, e, n_bytes)
    with _LOCK:
        _CACHE[path] = value
    return value


def key_id() -> str:
    if not rsa_key_path():
        return "hs256-1"
    _, _, n_bytes = _rsa_public_numbers()
    return hashlib.sha256(n_bytes).hexdigest()[:16]


def _emsa_pkcs1_v15(message_hash: bytes, modulus_bytes: int) -> bytes:
    digest_info = _SHA256_DIGEST_INFO + message_hash
    padding_len = modulus_bytes - len(digest_info) - 3
    if padding_len < 8:
        raise OAuthError("server_error", "RSA 密钥长度不足", status_code=500)
    return b"\x00\x01" + b"\xff" * padding_len + b"\x00" + digest_info


def sign_segments(header_b64: str, payload_b64: str) -> str:
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")

    if not rsa_key_path():
        digest = hmac.new(hs_secret().encode("utf-8"), signing_input, hashlib.sha256).digest()
        return _b64url(digest)

    signature = _run(["openssl", "dgst", "-sha256", "-sign", rsa_key_path()], signing_input)
    # 自检：签名必须能被自己的公钥验回来，否则宁可失败也不要签发坏令牌
    _verify_rsa(signing_input, signature)
    return _b64url(signature)


def _verify_rsa(signing_input: bytes, signature: bytes) -> None:
    n, e, n_bytes = _rsa_public_numbers()
    if len(signature) > len(n_bytes):
        raise OAuthError("invalid_token", "签名长度异常", status_code=401)
    value = int.from_bytes(signature, "big")
    recovered = pow(value, e, n).to_bytes(len(n_bytes), "big")
    expected = _emsa_pkcs1_v15(hashlib.sha256(signing_input).digest(), len(n_bytes))
    if not hmac.compare_digest(recovered, expected):
        raise OAuthError("invalid_token", "签名校验失败", status_code=401)


def header(alg: str | None = None) -> dict:
    return {"alg": alg or algorithm(), "typ": "JWT", "kid": key_id()}


def encode(claims: dict) -> str:
    header_b64 = _b64url(json.dumps(header(), separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
    return f"{header_b64}.{payload_b64}.{sign_segments(header_b64, payload_b64)}"


def decode(token: str, *, leeway: int = 0) -> dict:
    """验签 + 校验 exp / iss，任何问题都抛 `invalid_token`。"""
    try:
        header_b64, payload_b64, signature_b64 = token.split(".")
        head = json.loads(_b64url_decode(header_b64))
        claims = json.loads(_b64url_decode(payload_b64))
    except (ValueError, json.JSONDecodeError):
        raise OAuthError("invalid_token", "令牌格式不正确", status_code=401)

    alg = head.get("alg")
    if alg == "HS256":
        if rsa_key_path():
            raise OAuthError("invalid_token", "令牌签名算法不被接受", status_code=401)
        expected = hmac.new(
            hs_secret().encode("utf-8"),
            f"{header_b64}.{payload_b64}".encode("ascii"),
            hashlib.sha256,
        ).digest()
        if not hmac.compare_digest(expected, _b64url_decode(signature_b64)):
            raise OAuthError("invalid_token", "签名校验失败", status_code=401)
    elif alg == "RS256":
        if not rsa_key_path():
            raise OAuthError("invalid_token", "令牌签名算法不被接受", status_code=401)
        _verify_rsa(
            f"{header_b64}.{payload_b64}".encode("ascii"), _b64url_decode(signature_b64)
        )
    else:
        raise OAuthError("invalid_token", "不支持的签名算法", status_code=401)

    exp = float(claims.get("exp", 0))
    if exp + leeway <= datetime.now(timezone.utc).timestamp():
        raise OAuthError("invalid_token", "令牌已过期", status_code=401)
    issuer = os.getenv("OAUTH_ISSUER", "https://cr.orlyn.top").rstrip("/")
    if claims.get("iss") != issuer:
        raise OAuthError("invalid_token", "签发方不匹配", status_code=401)
    return claims


def jwks() -> dict:
    """公开的公钥集合；HS256 模式下为空数组（对称密钥无法公开）。"""
    if not rsa_key_path():
        return {"keys": []}
    _, e, n_bytes = _rsa_public_numbers()
    e_bytes = e.to_bytes((e.bit_length() + 7) // 8, "big")
    return {
        "keys": [
            {
                "kty": "RSA",
                "use": "sig",
                "alg": "RS256",
                "kid": key_id(),
                "n": _b64url(n_bytes),
                "e": _b64url(e_bytes),
            }
        ]
    }


def algs_supported() -> list[str]:
    return [algorithm()]
