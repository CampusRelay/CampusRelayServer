import asyncio
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect
from sqlalchemy.orm import Session

from app.auth.device import authenticate_device_token, device_secret_from_authorization
from app.database import get_db
from app.websocket.manager import connect, disconnect

router = APIRouter(tags=["Device WebSocket"])


@router.websocket("/devices/{device_id}/ws")
async def device_websocket(
    websocket: WebSocket,
    device_id: int,
    db: Session = Depends(get_db),
):
    token = device_secret_from_authorization(websocket.headers.get("authorization"))
    try:
        device = authenticate_device_token(device_id, token, db)
    except HTTPException:
        await websocket.close(code=1008, reason="Device authentication failed")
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