from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_session
from app.auth.device import authenticate_device_token, device_secret_from_authorization
from app.database import get_db
from app.models import Classroom, Device, DeviceBinding, DeviceDiagnosticReport
from app.routers.devices import get_school_admin
from app.websocket.manager import is_device_online

router = APIRouter(tags=["Device Diagnostics"])


class DiagnosticReportCreate(BaseModel):
    app_version: str = Field(default="", max_length=30)
    logs: str = Field(min_length=1, max_length=50000)

    @field_validator("app_version")
    @classmethod
    def clean_version(cls, value):
        return value.strip()

    @field_validator("logs")
    @classmethod
    def clean_logs(cls, value):
        value = value.strip()
        if not value or "\x00" in value:
            raise ValueError("日志内容无效")
        return value


@router.post("/devices/{device_id}/diagnostics")
def upload_device_diagnostics(
    device_id: int,
    data: DiagnosticReportCreate,
    request: Request,
    db: Session = Depends(get_db),
):
    token = device_secret_from_authorization(request.headers.get("authorization"))
    device = authenticate_device_token(device_id, token, db)
    report = db.scalar(
        select(DeviceDiagnosticReport)
        .where(DeviceDiagnosticReport.device_id == device.id)
        .with_for_update()
    )
    if report is None:
        report = DeviceDiagnosticReport(device_id=device.id, app_version=data.app_version, log_text=data.logs)
        db.add(report)
    else:
        report.app_version = data.app_version
        report.log_text = data.logs
        report.reported_at = datetime.now(timezone.utc)
    db.commit()
    return {"status": "ok", "reported_at": report.reported_at}


@router.get("/school/device-diagnostics")
def list_device_diagnostics(
    limit: int = Query(default=100, ge=1, le=200),
    current=Depends(get_current_session),
    db: Session = Depends(get_db),
):
    _user, school_id = get_school_admin(current, db)
    school_device_ids = (
        select(DeviceBinding.device_id)
        .join(Classroom, Classroom.id == DeviceBinding.classroom_id)
        .where(Classroom.school_id == school_id)
    )
    rows = db.execute(
        select(DeviceDiagnosticReport, Device)
        .join(Device, Device.id == DeviceDiagnosticReport.device_id)
        .where(Device.id.in_(school_device_ids))
        .order_by(DeviceDiagnosticReport.reported_at.desc())
        .limit(limit)
    ).all()
    reports = []
    for report, device in rows:
        binding = db.scalar(
            select(DeviceBinding)
            .join(Classroom, Classroom.id == DeviceBinding.classroom_id)
            .where(
                DeviceBinding.device_id == device.id,
                DeviceBinding.unbound_at.is_(None),
                Classroom.school_id == school_id,
            )
            .limit(1)
        )
        classroom = db.get(Classroom, binding.classroom_id) if binding is not None else None
        reports.append({
            "id": report.id,
            "device_id": device.id,
            "device_name": device.name,
            "classroom_name": classroom.name if classroom is not None else None,
            "app_version": report.app_version,
            "logs": report.log_text,
            "reported_at": report.reported_at,
            "online": is_device_online(device.id),
        })
    return {"status": "ok", "total": len(reports), "reports": reports}