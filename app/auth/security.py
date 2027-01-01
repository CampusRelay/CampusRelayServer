import hashlib
import secrets

from pwdlib import PasswordHash

password_hash = PasswordHash.recommended()


def hash_password(password: str) -> str:
    return password_hash.hash(password)


def verify_password(password: str, hashed_password: str) -> bool:
    return password_hash.verify(password, hashed_password)


PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 128
# 常见弱口令，命中即拒绝
WEAK_PASSWORDS = {
    "12345678",
    "123456789",
    "1234567890",
    "password",
    "password1",
    "password123",
    "admin123",
    "admin1234",
    "qwertyui",
    "qwerty123",
    "abc12345",
    "abcd1234",
    "1qaz2wsx",
    "iloveyou",
    "11111111",
    "00000000",
    "a1234567",
}


def validate_password_strength(password: str, username: str | None = None) -> str | None:
    """返回错误说明；通过则返回 None。规则刻意保守：只拦明显不安全的密码。"""
    if len(password) < PASSWORD_MIN_LENGTH:
        return f"密码至少 {PASSWORD_MIN_LENGTH} 位"
    if len(password) > PASSWORD_MAX_LENGTH:
        return f"密码不能超过 {PASSWORD_MAX_LENGTH} 位"
    if password.strip() != password:
        return "密码首尾不能有空格"
    if len(set(password)) < 4:
        return "密码太单调，请换用更有区分度的密码"
    if password.lower() in WEAK_PASSWORDS:
        return "这个密码太常见了，请换一个"
    if username:
        lowered = password.lower()
        if lowered == username.lower() or username.lower() in lowered:
            return "密码里不要包含登录账号"
    return None


def create_session_token() -> str:
    return secrets.token_urlsafe(32)


def hash_session_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()
