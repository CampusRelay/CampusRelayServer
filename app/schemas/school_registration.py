import re

from pydantic import BaseModel, Field, field_validator

from app.password_policy import validate_password


class SchoolRegistrationCreate(BaseModel):
    school_name: str = Field(min_length=1, max_length=150)
    district_code: str = Field(min_length=6, max_length=6, pattern=r"^\d{6}$")
    address: str = Field(default="", max_length=100)
    contact: str = Field(default="", max_length=30)
    phone: str = Field(default="", max_length=30)
    username: str = Field(min_length=3, max_length=32)
    display_name: str = Field(min_length=1, max_length=60)
    password: str = Field(min_length=6, max_length=256)
    turnstile_token: str | None = Field(default=None, max_length=2048)

    @field_validator("password")
    @classmethod
    def check_password_policy(cls, value: str) -> str:
        return validate_password(value)

    @field_validator("username")
    @classmethod
    def normalize_username(cls, value: str) -> str:
        value = value.strip().lower()
        if not re.fullmatch(r"[a-z0-9._-]{3,32}", value):
            raise ValueError("账号格式不正确")
        return value

    @field_validator("school_name", "display_name")
    @classmethod
    def clean_required_text(cls, value: str) -> str:
        value = value.strip()
        if not value or any(ord(char) < 32 for char in value):
            raise ValueError("名称不能为空或包含非法字符")
        return value

    @field_validator("address", "contact", "phone")
    @classmethod
    def clean_optional_text(cls, value: str) -> str:
        value = value.strip()
        if any(ord(char) < 32 for char in value):
            raise ValueError("内容不能包含非法字符")
        return value


class SchoolRegistrationReject(BaseModel):
    reason: str = Field(
        default="服务器管理员拒绝学校注册申请",
        max_length=200,
    )