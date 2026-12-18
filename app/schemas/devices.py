from pydantic import BaseModel, Field, field_validator


class DeviceCreate(BaseModel):
    serial_number: str = Field(min_length=1, max_length=100)
    name: str = Field(min_length=1, max_length=100)
    device_type: str = Field(default="display", min_length=1, max_length=50)
    classroom_id: int = Field(gt=0)

    @field_validator("serial_number", "name", "device_type")
    @classmethod
    def clean_text(cls, value):
        value = value.strip()
        if not value or any(ord(char) < 32 for char in value):
            raise ValueError("字段内容无效")
        return value


class DeviceBind(BaseModel):
    classroom_id: int = Field(gt=0)

class DeviceClassConfigUpdate(BaseModel):
    setup_token: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=150)
    class_name: str = Field(min_length=1, max_length=100)

    @field_validator("password")
    @classmethod
    def clean_password(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("学校密码不能为空")
        return value

    @field_validator("class_name")
    @classmethod
    def clean_text(cls, value):
        value = value.strip()
        if not value or any(ord(char) < 32 for char in value):
            raise ValueError("字段内容无效")
        return value