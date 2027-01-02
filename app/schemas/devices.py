from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    field_validator,
)

ClientType = Literal["campusrelay_client", "classwidgets_plugin"]
UpdateChannel = Literal["stable"]
LogLevel = Literal["info", "debug"]

SEMVER_PATTERN = r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$"
TIME_OF_DAY_PATTERN = r"^([01][0-9]|2[0-3]):[0-5][0-9]$"
MAX_COUNTER = 2_147_483_647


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
    client_type: ClientType | None = None

    @field_validator("enrollment_code")
    @classmethod
    def clean_enrollment_code(cls, value):
        value = value.strip().upper()
        if len(value) != 6 or not value.isascii() or not value.isalnum():
            raise ValueError("设备安装码必须是 6 位字母和数字组合")
        return value


class AutoProvisionRequest(BaseModel):
    enrollment_token: str = Field(min_length=6, max_length=6)
    client_type: ClientType | None = None
    reported_name: str | None = Field(default=None, max_length=100)

    @field_validator("enrollment_token")
    @classmethod
    def clean_enrollment_token(cls, value):
        value = value.strip().upper()
        if (
            len(value) != 6
            or not value.isascii()
            or not value.isalnum()
            or not any(char.isalpha() for char in value)
            or not any(char.isdigit() for char in value)
        ):
            raise ValueError("自动接入令牌必须是 6 位字母和数字组合")
        return value

    @field_validator("reported_name")
    @classmethod
    def clean_reported_name(cls, value):
        if value is None:
            return None
        value = value.strip()
        if not value:
            return None
        if any(ord(char) < 32 for char in value):
            raise ValueError("设备名称无效")
        return value


class AutoEnrollmentTokenCreate(BaseModel):
    name: str | None = Field(default=None, max_length=100)
    daily_limit: int = Field(default=10, ge=1, le=1000)
    expires_in_days: int = Field(default=7, ge=1, le=365)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value):
        if value is None:
            return None
        value = value.strip()
        if not value:
            return None
        if any(ord(char) < 32 for char in value):
            raise ValueError("令牌名称无效")
        return value


class DevicePolicyPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    telemetry_interval_minutes: StrictInt | None = Field(default=None, ge=1, le=60)
    auto_update_enabled: StrictBool | None = None
    update_channel: UpdateChannel | None = None
    target_version: StrictStr | None = Field(
        default=None, max_length=30, pattern=SEMVER_PATTERN
    )
    auto_install_enabled: StrictBool | None = None
    install_window_start: StrictStr | None = Field(
        default=None, pattern=TIME_OF_DAY_PATTERN
    )
    install_window_end: StrictStr | None = Field(
        default=None, pattern=TIME_OF_DAY_PATTERN
    )
    log_level: LogLevel | None = None
    diagnostics_upload_enabled: StrictBool | None = None


class DevicePolicyUpdate(BaseModel):
    policy: DevicePolicyPayload


class DeviceTelemetryCreate(BaseModel):
    app_version: str = Field(default="", max_length=30)
    os_version: str = Field(default="", max_length=50)
    uptime_seconds: int = Field(default=0, ge=0, le=MAX_COUNTER)
    ws_connected: bool = False
    notifications_received: int = Field(default=0, ge=0, le=MAX_COUNTER)
    notifications_failed: int = Field(default=0, ge=0, le=MAX_COUNTER)
    update_status: str = Field(default="", max_length=30)
    pending_version: str | None = Field(default=None, max_length=30)
    policy_revision: int = Field(default=0, ge=0, le=MAX_COUNTER)

    @field_validator("app_version", "os_version", "update_status")
    @classmethod
    def clean_text(cls, value):
        value = value.strip()
        if any(ord(char) < 32 for char in value):
            raise ValueError("字段内容无效")
        return value

    @field_validator("pending_version")
    @classmethod
    def clean_pending_version(cls, value):
        if value is None:
            return None
        value = value.strip()
        if any(ord(char) < 32 for char in value):
            raise ValueError("字段内容无效")
        return value or None
