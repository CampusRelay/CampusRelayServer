import hashlib
import hmac
import os


def get_pepper() -> bytes:
    value = os.getenv("JOIN_CODE_PEPPER")
    if not value:
        raise RuntimeError("JOIN_CODE_PEPPER 未配置")
    return value.encode("utf-8")


def hash_registration_ip(ip_address: str) -> str:
    return hmac.new(
        get_pepper(),
        ("registration-ip:" + ip_address).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
