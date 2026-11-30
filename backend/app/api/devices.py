"""
devices.py — 设备管理 API
v6 新增：
  - 注册设备后自动触发 MQTT 动态订阅
  - 返回完整的 MQTT topic 信息
  - 支持批量注册
"""
from fastapi import APIRouter, Depends, HTTPException, Response, status, Query
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from typing import List, Optional

from app.core.database import get_db
from app.core.company_scope import company_filter, is_platform, can_access_company
from app.models.models import Greenhouse
from app.api.auth import check_permission, get_current_user
from app.core.redis import CacheService, get_redis
from app.models.models import Device, DeviceLog, Greenhouse
from app.models.models import User
from app.schemas.schemas import (
    DeviceCreate, DeviceUpdate, DeviceResponse,
    DeviceCommand, DeviceLogResponse
)
from app.mqtt.mqtt_service import mqtt_service
from app.services.teleop_relay import relay


def _teleop_runtime(device_id: str):
    """机器人 teleop 运行时快照；链路不通返回 None，绝不影响其它字段。"""
    try:
        conn = relay.device_info(device_id)
        state = relay.last_state(device_id) or {}
    except Exception:
        return None
    if conn is None and not state:
        return None
    fb_age = state.get("feedback_age_ms")
    vel = state.get("velocity") or {}
    steer = state.get("steering_rad") or {}
    return {
        "link": "teleop" if conn else None,
        "online": bool(conn) and (fb_age is None or fb_age <= 3000),
        "battery_percent": state.get("battery_percent"),
        "control_mode": state.get("chassis_control_mode"),
        "connection_state": state.get("connection_state"),
        "session_state": state.get("session_state"),
        "stop_state": state.get("stop_state"),
        "fault_codes": state.get("fault_codes"),
        "feedback_age_ms": fb_age,
        "vx_mps": vel.get("vx_mps"),
        "wz_radps": vel.get("wz_radps"),
        "build": state.get("robot_build"),
    }

router = APIRouter()

async def _scoped_device(db, user, device_id):
    query=select(Device).where(Device.id==device_id)
    if not is_platform(user):
        query=query.join(Greenhouse,Device.greenhouse_id==Greenhouse.id).where(company_filter(user,Greenhouse.company_id))
    device=(await db.execute(query)).scalar_one_or_none()
    if device is None:raise HTTPException(404,"设备不存在")
    return device

async def _scoped_greenhouse(db,user,greenhouse_id):
    gh=(await db.execute(select(Greenhouse).where(Greenhouse.id==greenhouse_id))).scalar_one_or_none()
    if gh is None or not can_access_company(user,gh.company_id):raise HTTPException(404,"大棚不存在")
    return gh



def _build_mqtt_topics(device_id: str, greenhouse_id: str = "", prefix: str = "agri") -> dict:
    """构建设备的标准 MQTT topic 信息"""
    if greenhouse_id:
        base = f"{prefix}/{greenhouse_id}/{device_id}"
    else:
        base = f"{prefix}/{device_id}"
    return {
        "telemetry": f"{base}/telemetry",
        "status":    f"{base}/status",
        "command":   f"{base}/command",
        "base":      base,
    }


def _device_to_response(d: Device, bad_sink: list | None = None) -> DeviceResponse | None:
    """2026-11-17 收紧版。
    - status=NULL（旧记录）由 DeviceResponse 的 Optional 通道正常通过 → 输出 null，前端显示"未知"；
    - 其余任何字段校验失败 = 真实坏记录：不伪造实体、不绕过 schema——
      跳过该条并记录 (device_id, errors) 供响应头/日志追溯。
    """
    try:
        return DeviceResponse.model_validate(d)
    except ValidationError as e:
        if bad_sink is not None:
            bad_sink.append((d.device_id, [str(x.get("msg")) for x in e.errors()[:3]]))
        return None


def _bad_device(d: Device) -> DeviceResponse:
    raise HTTPException(status_code=507, detail=f"device {d.device_id} 记录损坏，响应校验失败")


@router.get("/", response_model=List[DeviceResponse])
async def list_devices(
    response: Response,
    greenhouse_id: Optional[str] = Query(None),
    device_type:   Optional[str] = Query(None),
    unbound: bool = Query(False, description="true=只返回未绑定大棚的设备（绑定候选池，需 manage_robots）"),
    skip: int = 0,
    limit: int = 100,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    query = select(Device)
    if unbound:
        # 未绑定大棚的设备不属于任何公司，仅供设备管理员作为绑定候选查看
        from app.api.auth import check_permission
        check_permission(user, "manage_robots")
        query = query.where(Device.greenhouse_id.is_(None))
    elif not is_platform(user):
        query = query.join(Greenhouse, Device.greenhouse_id == Greenhouse.id).where(
            company_filter(user, Greenhouse.company_id))
    if greenhouse_id and not unbound:
        query = query.where(Device.greenhouse_id == greenhouse_id)
    if device_type:
        query = query.where(Device.device_type == device_type)
    result  = await db.execute(query.offset(skip).limit(limit))
    devices = result.scalars().all()

    redis = await get_redis()
    cache = CacheService(redis)
    out = []
    bad: list = []
    for d in devices:
        r = _device_to_response(d, bad)
        if r is None:
            continue
        r.is_online = await cache.get_device_online(d.device_id)
        rt = _teleop_runtime(d.device_id)
        if rt:
            r.runtime = rt
            # 巡检车的在线证据在 teleop 通道：MQTT 遥测停了不能直接算离线
            if rt["online"]:
                r.is_online = True
        out.append(r)
    if bad:
        import logging
        logging.getLogger(__name__).warning("devices 列表存在坏记录已跳过: %s", bad[:5])
        response.headers["X-Device-Skipped"] = str(len(bad))
        response.headers["X-Device-Skipped-Ids"] = ",".join(str(b[0]) for b in bad[:5])
    return out


@router.post("/", response_model=DeviceResponse, status_code=status.HTTP_201_CREATED)
async def register_device(payload: DeviceCreate, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    check_permission(user, "manage_robots")
    """
    注册新设备
    注册成功后自动：
      1. 触发 MQTT 动态订阅（无需重启服务）
      2. 返回该设备的完整 MQTT topic 信息
    """
    # 检查 device_id 唯一性
    existing = await db.execute(select(Device).where(Device.device_id == payload.device_id))
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=409,
            detail=f"设备ID '{payload.device_id}' 已存在，请使用不同的 device_id"
        )

    # 验证大棚存在（如果提供了 greenhouse_id）
    if payload.greenhouse_id:
        await _scoped_greenhouse(db,user,payload.greenhouse_id)
    elif not is_platform(user):
        raise HTTPException(422,"请选择所属棚区")

    device = Device(**payload.model_dump())
    db.add(device)
    await db.commit()
    await db.refresh(device)

    # ── 关键：注册后自动订阅该设备的 MQTT topic ──────────────
    asyncio.create_task(
        mqtt_service.subscribe_device(device.device_id, device.greenhouse_id or "")
    )

    resp = _device_to_response(device) or _bad_device(device)
    resp.is_online = False
    # 附加 MQTT topic 信息（方便前端/机器人开发者参考）
    resp.mqtt_topics = _build_mqtt_topics(
        device.device_id,
        device.greenhouse_id or "",
        "agri"
    )
    return resp


@router.get("/{device_id}", response_model=DeviceResponse)
async def get_device(device_id: str, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    device = await _scoped_device(db,user,device_id)
    redis = await get_redis()
    cache = CacheService(redis)
    r = _device_to_response(device) or _bad_device(device)
    r.is_online = await cache.get_device_online(device.device_id)
    r.mqtt_topics = _build_mqtt_topics(device.device_id, device.greenhouse_id or "")
    rt = _teleop_runtime(device.device_id)
    if rt:
        r.runtime = rt
        if rt["online"]:
            r.is_online = True
    return r


@router.put("/{device_id}", response_model=DeviceResponse)
async def update_device(device_id: str, payload: DeviceUpdate, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    check_permission(user, "manage_robots")
    device = await _scoped_device(db,user,device_id)

    if payload.greenhouse_id:await _scoped_greenhouse(db,user,payload.greenhouse_id)
    elif payload.greenhouse_id is None and "greenhouse_id" in payload.model_fields_set and not is_platform(user):
        raise HTTPException(403,"仅平台管理员可解除棚区绑定")
    old_gh = device.greenhouse_id
    for k, v in payload.model_dump(exclude_unset=True).items():
        setattr(device, k, v)
    await db.commit()
    await db.refresh(device)

    # 如果更换了大棚，重新订阅新 topic
    if payload.greenhouse_id and payload.greenhouse_id != old_gh:
        asyncio.create_task(
            mqtt_service.subscribe_device(device.device_id, device.greenhouse_id or "")
        )

    return _device_to_response(device) or _bad_device(device)


@router.delete("/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_device(device_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    check_permission(user, "manage_robots")
    device = await _scoped_device(db,user,device_id)
    await db.delete(device)
    await db.commit()


@router.post("/{device_id}/command")
async def send_command(device_id: str, command: DeviceCommand, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    check_permission(user, "manage_robots")
    device = await _scoped_device(db,user,device_id)

    cmd = command.model_dump(exclude_none=True)
    sent = await mqtt_service.publish_command(
        device.device_id, device.greenhouse_id or "", cmd
    )
    if not sent:
        raise HTTPException(status_code=503, detail="MQTT 未连接，指令发送失败")

    log = DeviceLog(
        device_id=device.id, level="info",
        event="command_sent",
        message=f"指令 '{command.command}' 已发送",
        meta_data=cmd,
    )
    db.add(log)
    await db.commit()
    return {"success": True, "message": f"指令已发送到 {device.device_id}"}


@router.get("/{device_id}/logs", response_model=List[DeviceLogResponse])
async def get_device_logs(
    device_id: str,
    skip: int = 0, limit: int = 50,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    await _scoped_device(db,user,device_id)
    logs = await db.execute(
        select(DeviceLog).where(DeviceLog.device_id == device_id)
        .order_by(DeviceLog.created_at.desc()).offset(skip).limit(limit)
    )
    return logs.scalars().all()


@router.get("/{device_id}/mqtt-topics")
async def get_device_mqtt_topics(device_id: str, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    """获取设备的 MQTT topic 信息（供机器人端参考）"""
    device = await _scoped_device(db,user,device_id)
    return {
        "device_id":    device.device_id,
        "greenhouse_id":device.greenhouse_id,
        "topics":       _build_mqtt_topics(device.device_id, device.greenhouse_id or ""),
        "broker":       f"{__import__('app.core.config', fromlist=['settings']).settings.MQTT_BROKER_HOST}:1883",
        "qos_telemetry": 0,
        "qos_status":    1,
        "qos_command":   1,
    }


@router.get("/{device_id}/status")
async def get_device_realtime_status(device_id: str, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)):
    device = await _scoped_device(db,user,device_id)
    redis = await get_redis()
    cache = CacheService(redis)
    return {
        "device_id":  device.device_id,
        "is_online":  await cache.get_device_online(device.device_id),
        "last_status":await cache.get_device_status(device.device_id),
        "db_status":  device.status,
        "last_seen":  device.last_seen.isoformat() if device.last_seen else None,
    }


import asyncio
