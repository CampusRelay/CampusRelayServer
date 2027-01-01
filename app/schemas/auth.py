from pydantic import BaseModel, Field

from app.auth.security import PASSWORD_MAX_LENGTH


class LoginRequest(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    password: str = Field(min_length=1, max_length=256)
    turnstile_token: str | None = Field(default=None, max_length=2048)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=1, max_length=PASSWORD_MAX_LENGTH)
    logout_other_sessions: bool = Field(default=True)


class SelectSchoolRequest(BaseModel):
    school_id: int = Field(gt=0)