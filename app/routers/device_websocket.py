import asyncio
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Device, DeviceBinding
from app.websocket.manager import connect, disconnect

router = APIRouter(tags=["Device WebSocket"])


@router.websocket("/devices/{device_id}/ws")
async def device_websocket(
    websocket: WebSocket,
    device_id: int,
    serial_number: str = Query(min_length=1, max_length=100),
    db: Session = Depends(get_db),
):
    device = db.scalar(
        select(Device).where(
            Device.id == device_id,
            Device.serial_number == serial_number,
            Device.status == "active",
        )
    )

    if device is None:
        await websocket.close(code=1008, reason="Device authentication failed")
        return

    binding = db.scalar(
        select(DeviceBinding).where(
            DeviceBinding.device_id == device_id,
            DeviceBinding.unbound_at.is_(None),
        )
    )
    if binding is None:
        await websocket.close(code=1008, reason="Device is not bound")
        return

    await websocket.accept()
    connect(device_id, websocket, asyncio.get_running_loop())
    device.last_seen_at = datetime.now(timezone.utc)
    db.commit()

    try:
        await websocket.send_json({
            "type": "connected",
            "device_id": device_id,
        })

        while True:
            message = await websocket.receive_text()
            if message.strip().lower() == "ping":
                device.last_seen_at = datetime.now(timezone.utc)
                db.commit()
                await websocket.send_json({
                    "type": "pong",
                    "device_id": device_id,
                    "server_time": device.last_seen_at.isoformat(),
                })
    except WebSocketDisconnect:
        pass
    finally:
        disconnect(device_id, websocket)
        device.last_seen_at = datetime.now(timezone.utc)
        db.commit()