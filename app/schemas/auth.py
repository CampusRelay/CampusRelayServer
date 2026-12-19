from pydantic import BaseModel, Field


class LoginRequest(BaseModel):
    username: str = Field(min_length=3, max_length=32)
    password: str = Field(min_length=1, max_length=256)
    turnstile_token: str | None = Field(default=None, max_length=2048)


class SelectSchoolRequest(BaseModel):
    school_id: int = Field(gt=0)