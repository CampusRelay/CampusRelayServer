import os

import httpx
from fastapi import HTTPException

SITEVERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"


def verify_turnstile(token: str | None) -> None:
    """Validate a Turnstile token when the server has a secret configured."""
    secret = os.getenv("TURNSTILE_SECRET_KEY", "").strip()
    if not secret:
        return
    if not token or not token.strip():
        raise HTTPException(status_code=400, detail="请先完成人机验证")
    data = {"secret": secret, "response": token.strip()}
    try:
        response = httpx.post(SITEVERIFY_URL, data=data, timeout=6.0)
        response.raise_for_status()
        result = response.json()
    except (httpx.HTTPError, ValueError):
        raise HTTPException(status_code=503, detail="人机验证服务暂时不可用，请稍后重试") from None
    if not isinstance(result, dict) or result.get("success") is not True:
        raise HTTPException(status_code=400, detail="人机验证未通过，请刷新后重试")