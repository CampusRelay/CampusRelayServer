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
    school: str = Field(min_length=1, max_length=150)
    school_address: str | None = Field(default=None, max_length=100)
    class_name: str = Field(min_length=1, max_length=100)

    @field_validator("school", "class_name")
    @classmethod
    def clean_text(cls, value):
        value = value.strip()
        if not value or any(ord(char) < 32 for char in value):
            raise ValueError("字段内容无效")
        return value

    @field_validator("school_address")
    @classmethod
    def clean_address(cls, value):
        if value is None:
            return None
        value = value.strip()
        return value or None
