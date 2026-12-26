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
    class_name: str = Field(min_length=1, max_length=100)

    @field_validator("class_name")
    @classmethod
    def clean_text(cls, value):
        value = value.strip()
        if not value or any(ord(char) < 32 for char in value):
            raise ValueError("字段内容无效")
        return value


class DeviceEnrollmentRequest(DeviceClassConfigUpdate):
    enrollment_code: str = Field(min_length=6, max_length=6)

    @field_validator("enrollment_code")
    @classmethod
    def clean_enrollment_code(cls, value):
        value = value.strip().upper()
        if len(value) != 6 or not value.isascii() or not value.isalnum():
            raise ValueError("设备安装码必须是 6 位字母和数字组合")
        return value
