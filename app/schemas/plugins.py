import re

from pydantic import BaseModel, Field, field_validator

SLUG_PATTERN = r"^[a-z0-9][a-z0-9._-]{1,49}$"
INSTANCE_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,63}$"


class PluginCreate(BaseModel):
    slug: str = Field(min_length=2, max_length=50)
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=500)
    homepage_url: str = Field(default="", max_length=255)

    @field_validator("slug")
    @classmethod
    def clean_slug(cls, value: str) -> str:
        value = value.strip().lower()
        if not re.fullmatch(SLUG_PATTERN, value):
            raise ValueError("插件标识需为 2–50 位小写字母、数字或 . _ -")
        return value

    @field_validator("name", "description", "homepage_url")
    @classmethod
    def clean_text(cls, value: str) -> str:
        value = value.strip()
        if any(ord(char) < 32 for char in value):
            raise ValueError("内容不能包含控制字符")
        return value

    @field_validator("homepage_url")
    @classmethod
    def clean_url(cls, value: str) -> str:
        if value and not value.startswith(("http://", "https://")):
            raise ValueError("主页地址需以 http:// 或 https:// 开头")
        return value


class PluginUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=500)
    homepage_url: str | None = Field(default=None, max_length=255)
    status: str | None = None

    @field_validator("status")
    @classmethod
    def clean_status(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value not in ("active", "disabled"):
            raise ValueError("状态只能是 active 或 disabled")
        return value

    @field_validator("homepage_url")
    @classmethod
    def clean_url(cls, value: str | None) -> str | None:
        if value and not value.startswith(("http://", "https://")):
            raise ValueError("主页地址需以 http:// 或 https:// 开头")
        return value


class BindCodeCreate(BaseModel):
    plugin_id: int = Field(gt=0)


class BindRequest(BaseModel):
    code: str = Field(min_length=6, max_length=12)
    instance_id: str = Field(min_length=8, max_length=64)
    version: str = Field(default="", max_length=32)
    # 可选：把实例接到一个班级，之后就能像客户端一样收班级消息（一个班级只允许一台客户端）
    classroom_id: int | None = Field(default=None, gt=0)

    @field_validator("instance_id")
    @classmethod
    def clean_instance(cls, value: str) -> str:
        value = value.strip()
        if not re.fullmatch(INSTANCE_PATTERN, value):
            raise ValueError("实例标识需为 8–64 位字母、数字或 . _ - :")
        return value

    @field_validator("code")
    @classmethod
    def clean_code(cls, value: str) -> str:
        value = value.strip().upper()
        if not value.isalnum():
            raise ValueError("绑定码格式不正确")
        return value


class HeartbeatRequest(BaseModel):
    version: str = Field(default="", max_length=32)
