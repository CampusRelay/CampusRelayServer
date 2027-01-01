from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.auth.dependencies import get_current_session, require_platform_admin
from app.database import get_db
from app.models import (
    Classroom,
    Device,
    DeviceBinding,
    Plugin,
    PluginBinding,
    PluginBindingCode,
    School,
)
from app.routers.devices import get_school_admin
from app.schemas.plugins import (
    BindCodeCreate,
    BindRequest,
    HeartbeatRequest,
    PluginCreate,
    PluginUpdate,
)
from app.services.audit import record_audit
from app.services.plugins import (
    BIND_CODE_MAX_ATTEMPTS,
    BIND_CODE_TTL,
    HEARTBEAT_INTERVAL_SECONDS,
    HEARTBEAT_TIMEOUT_SECONDS,
    STATUS_ONLINE,
    binding_status,
    device_serial,
    generate_bind_code,
    hash_bind_code,
    hash_binding_token,
    hash_client_ip,
    new_binding_token,
    serialize_binding,
    token_hint,
    utc_now,
)

PLUGIN_DEVICE_TYPE = "plugin"

router = APIRouter(tags=["Plugins"])


def get_current_school_admin(
    current: dict = Depends(get_current_session),
    db: Session = Depends(get_db),
):
    """学校管理员（平台管理员也可操作当前选中的学校）。"""
    return get_school_admin(current, db)

PLUGIN_BINDING_TOKEN_HEADER = "Authorization"


def _client_ip(request: Request) -> str:
    return (
        request.headers.get("cf-connecting-ip")
        or (request.client.host if request.client is not None else "unknown")
    )


def _plugin_payload(plugin: Plugin) -> dict:
    return {
        "plugin_id": plugin.id,
        "slug": plugin.slug,
        "name": plugin.name,
        "description": plugin.description,
        "homepage_url": plugin.homepage_url,
        "status": plugin.status,
        "created_at": plugin.created_at.isoformat() if plugin.created_at else None,
    }


def _binding_token(request: Request) -> str:
    authorization = request.headers.get(PLUGIN_BINDING_TOKEN_HEADER) or ""
    scheme, _, token = authorization.partition(" ")
    if not token or scheme.casefold() != "bearer":
        raise HTTPException(status_code=401, detail="插件认证失败")
    return token.strip()


def get_plugin_binding(
    request: Request,
    db: Session = Depends(get_db),
) -> PluginBinding:
    """按 Bearer 绑定令牌定位插件实例（心跳、自查都走这里）。"""
    token = _binding_token(request)
    binding = db.scalar(
        select(PluginBinding)
        .options(joinedload(PluginBinding.plugin))
        .where(PluginBinding.token_hash == hash_binding_token(token))
    )
    if binding is None:
        raise HTTPException(status_code=401, detail="插件认证失败")
    if binding.status == "revoked":
        raise HTTPException(status_code=403, detail="绑定已被解除，请重新绑定")
    if binding.plugin is None or binding.plugin.status != "active":
        raise HTTPException(status_code=403, detail="插件已被停用")
    return binding


# ---------------------------------------------------------------- 平台侧管理


@router.post("/plugins", status_code=201)
def create_plugin(
    payload: PluginCreate,
    current: dict = Depends(require_platform_admin),
    db: Session = Depends(get_db),
):
    existing = db.scalar(select(Plugin).where(Plugin.slug == payload.slug))
    if existing is not None:
        raise HTTPException(status_code=409, detail="插件标识已被占用")

    plugin = Plugin(
        slug=payload.slug,
        name=payload.name,
        description=payload.description,
        homepage_url=payload.homepage_url,
        status="active",
        created_by_user_id=current["user"].id,
    )
    db.add(plugin)
    record_audit(
        db, current["user"], "插件", "登记",
        f"登记插件「{payload.name}」（{payload.slug}）",
    )
    db.commit()
    db.refresh(plugin)
    return _plugin_payload(plugin)


@router.get("/plugins")
def list_plugins(
    current: dict = Depends(require_platform_admin),
    db: Session = Depends(get_db),
):
    plugins = db.scalars(select(Plugin).order_by(Plugin.id)).all()
    bindings = db.scalars(
        select(PluginBinding).options(joinedload(PluginBinding.plugin))
    ).all()
    now = utc_now()

    counts: dict[int, dict[str, int]] = {}
    for binding in bindings:
        bucket = counts.setdefault(binding.plugin_id, {"total": 0, "online": 0})
        bucket["total"] += 1
        if binding_status(binding, now) == STATUS_ONLINE:
            bucket["online"] += 1

    return {
        "total": len(plugins),
        "plugins": [
            {
                **_plugin_payload(plugin),
                "bindings": counts.get(plugin.id, {}).get("total", 0),
                "online": counts.get(plugin.id, {}).get("online", 0),
            }
            for plugin in plugins
        ],
        "heartbeat_interval": HEARTBEAT_INTERVAL_SECONDS,
        "heartbeat_timeout": HEARTBEAT_TIMEOUT_SECONDS,
    }


@router.patch("/plugins/{plugin_id}")
def update_plugin(
    plugin_id: int,
    payload: PluginUpdate,
    current: dict = Depends(require_platform_admin),
    db: Session = Depends(get_db),
):
    plugin = db.get(Plugin, plugin_id)
    if plugin is None:
        raise HTTPException(status_code=404, detail="插件不存在")

    changes: list[str] = []
    if payload.name is not None and payload.name != plugin.name:
        changes.append(f"名称「{plugin.name}」→「{payload.name}」")
        plugin.name = payload.name
    if payload.description is not None and payload.description != plugin.description:
        changes.append("更新简介")
        plugin.description = payload.description
    if payload.homepage_url is not None and payload.homepage_url != plugin.homepage_url:
        changes.append("更新主页地址")
        plugin.homepage_url = payload.homepage_url
    if payload.status is not None and payload.status != plugin.status:
        changes.append(f"状态 {plugin.status} → {payload.status}")
        plugin.status = payload.status
    if not changes:
        return _plugin_payload(plugin)

    record_audit(
        db, current["user"], "插件", "修改",
        f"修改插件「{plugin.name}」：{'、'.join(changes)}",
    )
    db.commit()
    db.refresh(plugin)
    return _plugin_payload(plugin)


# ---------------------------------------------------------------- 学校侧管理


@router.post("/school/plugins/bind-codes", status_code=201)
def create_bind_code(
    payload: BindCodeCreate,
    current: dict = Depends(get_current_school_admin),
    db: Session = Depends(get_db),
):
    user, school_id = current
    plugin = db.get(Plugin, payload.plugin_id)
    if plugin is None:
        raise HTTPException(status_code=404, detail="插件不存在")
    if plugin.status != "active":
        raise HTTPException(status_code=403, detail="插件已被停用")

    school = db.get(School, school_id)
    code = generate_bind_code()
    expires_at = utc_now() + BIND_CODE_TTL
    db.add(
        PluginBindingCode(
            plugin_id=plugin.id,
            school_id=school_id,
            code_hash=hash_bind_code(code),
            created_by_user_id=user.id,
            expires_at=expires_at,
        )
    )
    record_audit(
        db, user, "插件", "签发绑定码",
        f"为学校签发插件「{plugin.name}」绑定码，15 分钟内有效",
        school_id=school_id,
        school_name=school.name if school is not None else None,
    )
    db.commit()

    return {
        "code": code,
        "plugin": _plugin_payload(plugin),
        "school_id": school_id,
        "school_name": school.name if school is not None else "",
        "expires_at": expires_at.isoformat(),
    }


@router.get("/school/plugins")
def list_school_plugins(
    current: dict = Depends(get_current_school_admin),
    db: Session = Depends(get_db),
):
    _, school_id = current
    bindings = db.scalars(
        select(PluginBinding)
        .options(joinedload(PluginBinding.plugin))
        .where(PluginBinding.school_id == school_id)
        .order_by(PluginBinding.id.desc())
    ).all()
    now = utc_now()
    items = [serialize_binding(binding, now) for binding in bindings]
    return {
        "total": len(items),
        "online": sum(1 for item in items if item["status"] == STATUS_ONLINE),
        "bindings": items,
        "heartbeat_interval": HEARTBEAT_INTERVAL_SECONDS,
        "heartbeat_timeout": HEARTBEAT_TIMEOUT_SECONDS,
    }


@router.post("/school/plugins/bindings/{binding_id}/revoke")
def revoke_binding(
    binding_id: int,
    current: dict = Depends(get_current_school_admin),
    db: Session = Depends(get_db),
):
    user, school_id = current
    binding = db.scalar(
        select(PluginBinding)
        .options(joinedload(PluginBinding.plugin))
        .where(PluginBinding.id == binding_id, PluginBinding.school_id == school_id)
    )
    if binding is None:
        raise HTTPException(status_code=404, detail="绑定不存在")
    if binding.status == "revoked":
        return serialize_binding(binding)

    school = db.get(School, school_id)
    binding.status = "revoked"
    binding.revoked_at = utc_now()
    binding.revoked_by_user_id = user.id
    # 同步停用对应的客户端身份，旧令牌对公司端与客户端接口同时失效
    if binding.device_id is not None:
        device = db.get(Device, binding.device_id)
        if device is not None:
            device.status = "inactive"
            device.secret_hash = None
    record_audit(
        db, user, "插件", "解绑",
        f"解绑插件「{binding.plugin.name if binding.plugin else binding.plugin_id}」实例 {binding.instance_id}",
        school_id=school_id,
        school_name=school.name if school is not None else None,
    )
    db.commit()
    db.refresh(binding)
    return serialize_binding(binding)


# ---------------------------------------------------------------- 插件侧接口



def _ensure_plugin_device(db: Session, plugin: Plugin, binding: PluginBinding, token_digest: str, now):
    """给插件实例补一条客户端身份：device_type='plugin'，令牌同时就是 device_secret。"""
    serial = device_serial(plugin.slug, binding.instance_id)
    device = db.scalar(select(Device).where(Device.serial_number == serial))
    if device is None:
        device = Device(
            serial_number=serial,
            name=f"{plugin.name} · {binding.instance_id}"[:100],
            device_type=PLUGIN_DEVICE_TYPE,
            status="active",
            secret_hash=token_digest,
            enrollment_school_id=binding.school_id,
            last_seen_at=now,
        )
        db.add(device)
        db.flush()
    else:
        device.name = f"{plugin.name} · {binding.instance_id}"[:100]
        device.device_type = PLUGIN_DEVICE_TYPE
        device.status = "active"
        device.secret_hash = token_digest
        device.enrollment_school_id = binding.school_id
        device.last_seen_at = now
    binding.device_id = device.id
    return device


def _bind_plugin_classroom(db: Session, device, binding, classroom_id: int | None, now):
    """可选：把插件实例接到一个班级，之后就能像客户端一样收班级消息。

    注意一个班级只允许一台有效客户端，班级里已经有显示设备时会被占用。
    """
    if classroom_id is None:
        return None

    classroom = db.scalar(
        select(Classroom).where(
            Classroom.id == classroom_id,
            Classroom.school_id == binding.school_id,
            Classroom.status == "active",
        )
    )
    if classroom is None:
        raise HTTPException(status_code=400, detail="班级不存在或不属于这所学校")

    current = db.scalar(
        select(DeviceBinding).where(
            DeviceBinding.device_id == device.id,
            DeviceBinding.unbound_at.is_(None),
        )
    )
    if current is not None:
        if current.classroom_id != classroom.id:
            raise HTTPException(status_code=409, detail="该实例已绑定到其他班级，请先在学校后台解绑")
        return classroom

    occupied = db.scalar(
        select(DeviceBinding.device_id).where(
            DeviceBinding.classroom_id == classroom.id,
            DeviceBinding.unbound_at.is_(None),
        )
    )
    if occupied is not None:
        raise HTTPException(status_code=409, detail="这个班级已经绑定了一台客户端，插件无法占用")

    db.add(DeviceBinding(device_id=device.id, classroom_id=classroom.id))
    return classroom


@router.post("/plugins/bind")
def bind_plugin(
    payload: BindRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    now = utc_now()
    code = db.scalar(
        select(PluginBindingCode)
        .where(PluginBindingCode.code_hash == hash_bind_code(payload.code))
        .with_for_update()
    )
    if code is None:
        raise HTTPException(status_code=401, detail="绑定码无效")

    # 每次拿这个码来换令牌都算一次尝试，超过上限就作废，避免被反复猜实例标识
    code.attempts += 1
    if code.attempts > BIND_CODE_MAX_ATTEMPTS:
        db.commit()
        raise HTTPException(status_code=409, detail="绑定码尝试次数过多，已作废，请重新签发")
    if code.used_at is not None:
        db.commit()
        raise HTTPException(status_code=409, detail="绑定码已被使用")
    if code.expires_at <= now:
        db.commit()
        raise HTTPException(status_code=409, detail="绑定码已过期，请重新签发")

    plugin = db.get(Plugin, code.plugin_id)
    if plugin is None or plugin.status != "active":
        raise HTTPException(status_code=403, detail="插件已被停用")

    existing = db.scalar(
        select(PluginBinding).where(
            PluginBinding.plugin_id == code.plugin_id,
            PluginBinding.instance_id == payload.instance_id,
        )
    )

    token, token_digest = new_binding_token()
    ip_hash = hash_client_ip(_client_ip(request))

    if existing is not None and existing.status == "active":
        # 同一个实例重复换令牌会留下两份有效凭证，直接拒绝并要求先解绑
        db.commit()
        raise HTTPException(status_code=409, detail="该实例已绑定，请先在学校后台解绑")

    if existing is not None:
        # 之前被解绑过的实例允许重新绑定：复用原记录，换发新令牌
        binding = existing
        binding.token_hash = token_digest
        binding.token_hint = token_hint(token)
        binding.version = payload.version
        binding.status = "active"
        binding.bound_by_user_id = code.created_by_user_id
        binding.bound_at = now
        binding.last_heartbeat_at = now
        binding.last_ip_hash = ip_hash
        binding.revoked_at = None
        binding.revoked_by_user_id = None
    else:
        binding = PluginBinding(
            plugin_id=code.plugin_id,
            school_id=code.school_id,
            instance_id=payload.instance_id,
            token_hash=token_digest,
            token_hint=token_hint(token),
            version=payload.version,
            status="active",
            bound_by_user_id=code.created_by_user_id,
            last_heartbeat_at=now,
            last_ip_hash=ip_hash,
        )
        db.add(binding)
        db.flush()

    device = _ensure_plugin_device(db, plugin, binding, token_digest, now)
    classroom = _bind_plugin_classroom(db, device, binding, payload.classroom_id, now)

    code.used_at = now
    code.used_by_binding_id = binding.id

    school = db.get(School, code.school_id)
    record_audit(
        db, None, "插件", "绑定",
        f"插件「{plugin.name}」实例 {payload.instance_id} 绑定成功"
        + (f"，版本 {payload.version}" if payload.version else ""),
        school_id=code.school_id,
        school_name=school.name if school is not None else None,
    )
    db.commit()
    db.refresh(binding)

    return {
        "token": token,
        "binding": serialize_binding(binding, now),
        "device_id": device.id,
        "device_type": PLUGIN_DEVICE_TYPE,
        "classroom_id": classroom.id if classroom is not None else None,
        "classroom_name": classroom.name if classroom is not None else None,
        "school_id": code.school_id,
        "school_name": school.name if school is not None else "",
        "plugin": _plugin_payload(plugin),
        "heartbeat_interval": HEARTBEAT_INTERVAL_SECONDS,
        "heartbeat_timeout": HEARTBEAT_TIMEOUT_SECONDS,
    }


@router.post("/plugins/heartbeat")
def plugin_heartbeat(
    payload: HeartbeatRequest,
    request: Request,
    binding: PluginBinding = Depends(get_plugin_binding),
    db: Session = Depends(get_db),
):
    now = utc_now()
    if payload.version:
        binding.version = payload.version
    binding.last_heartbeat_at = now
    binding.last_ip_hash = hash_client_ip(_client_ip(request))
    # 同一实例也是一条客户端设备记录，心跳同步刷新 last_seen_at，设备列表里同样显示在线
    if binding.device_id is not None:
        device = db.get(Device, binding.device_id)
        if device is not None and device.status == "active":
            device.last_seen_at = now
    db.commit()
    db.refresh(binding)

    return {
        "ok": True,
        "binding_id": binding.id,
        "status": binding_status(binding, now),
        "school_id": binding.school_id,
        "plugin_slug": binding.plugin.slug if binding.plugin else "",
        "server_time": now.isoformat(),
        "heartbeat_interval": HEARTBEAT_INTERVAL_SECONDS,
        "heartbeat_timeout": HEARTBEAT_TIMEOUT_SECONDS,
    }


@router.get("/plugins/me")
def plugin_self(
    binding: PluginBinding = Depends(get_plugin_binding),
    db: Session = Depends(get_db),
):
    school = db.get(School, binding.school_id)
    return {
        "binding": serialize_binding(binding),
        "school_name": school.name if school is not None else "",
        "plugin": _plugin_payload(binding.plugin) if binding.plugin else None,
        "heartbeat_interval": HEARTBEAT_INTERVAL_SECONDS,
        "heartbeat_timeout": HEARTBEAT_TIMEOUT_SECONDS,
    }
