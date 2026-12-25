from pydantic import BaseModel, Field, field_validator


class MessageCreate(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    content: str = Field(min_length=1, max_length=10000)
    message_type: str = Field(default="text", max_length=30)
    duration_seconds: int = Field(default=5, ge=5, le=10)
    requires_confirmation: bool = False
    sender_name: str | None = Field(default=None, max_length=50)

    @field_validator("title", "content", "message_type")
    @classmethod
    def strip_text(cls, value):
        if value is None:
            return value
        value = value.strip()
        if not value:
            raise ValueError("内容不能为空")
        return value
    @field_validator("sender_name")
    @classmethod
    def clean_sender_name(cls, value):
        if value is None:
            return None
        value = value.strip()
        if not value:
            return None
        if any(ord(char) < 32 for char in value):
            raise ValueError("发送人名称包含无效字符")
        return value
