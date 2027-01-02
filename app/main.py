import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.routers import auth, health, schools, school_registration
from app.routers import device_websocket
from app.routers import classroom_requests, device_configuration, devices, messages
from app.routers import device_platform
from app.routers import audit_logs, device_diagnostics, platform_admins, platform_users, school_admins, school_users, teacher_registration
from app.services.retention import message_retention_loop


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    stop = asyncio.Event()
    task = asyncio.create_task(message_retention_loop(stop))
    try:
        yield
    finally:
        stop.set()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


app = FastAPI(
    title="CampusRelay API",
    description="CampusRelay Backend Service",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router)
app.include_router(auth.router)
app.include_router(schools.router)


@app.get("/")
def root():
    return {
        "name": "CampusRelay",
        "message": "CampusRelay API is running",
    }

app.include_router(teacher_registration.router)

app.include_router(school_registration.router)

app.include_router(classroom_requests.router)

app.include_router(devices.router)

app.include_router(messages.router)

app.include_router(device_websocket.router)

app.include_router(device_configuration.router)

app.include_router(device_platform.router)

app.include_router(platform_users.router)
app.include_router(school_users.router)
app.include_router(platform_admins.router)
app.include_router(school_admins.router)
app.include_router(audit_logs.router)
app.include_router(device_diagnostics.router)
