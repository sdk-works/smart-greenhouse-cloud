"""teleop.py — 小车远程手动控制 V1 的 HTTP 接口（契约 jy.robot.teleop/1.0 §2/§附录A）。

安全边界：
  * 所有路由要求登录（路由级依赖）+ control_robot 权限（本文件 check_permission）；
  * 观察者只能读 status，不能创建/续期/操控；
  * operator_id 一律从登录态取，客户端传了也忽略（契约明确禁止客户端传）；
  * 单控制权由数据库部分唯一索引裁决，进程内不做 Map 缓存决策。
"""
from __future__ import annotations

import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import PERMISSIONS, get_current_user
from app.core.company_scope import can_access_company, is_platform
from app.core.database import get_db
from app.core.redis import get_redis
from app.models.models import Device, DeviceType, Greenhouse, TeleopIdempotency, TeleopSession, User
from app.services import teleop_protocol as P
from app.services.teleop_relay import relay

router = APIRouter()

IDEM_TTL_HOURS = 24

# 包A 构建号。云端独立部署，必须以只读方式暴露出来：出问题时先确认
# "云上跑的是哪份 teleop.py"，再谈车端；否则会拿新旧两套逻辑互相解释。
BUILD = "pkgA-20261102.1"


def build_compat(robot_build: Optional[str], cloud_build: Optional[str] = None) -> tuple:
    """版本闸的判定本体，纯函数，便于按线上源码直接验证。

    返回 (状态, 人话说明)，状态取值：
      ok       —— 两侧同一批，允许进入可控制状态；
      mismatch —— 车端上报了 build 但和云端不是同一批；
      unknown  —— 车端没上报（旧车端没有这个字段，或刚上线还没发过 state）。

    SCHEMA 相同**不等于**兼容：本轮新增的 write_status 查询面、停车写出锚点、
    证据字段都是"同一协议下的不同语义"。混版不报错，只会把修复静默退化成旧行为。
    因此 mismatch 与 unknown 一律不放行——宁可拒绝建会话，也不让混版能动。
    """
    cloud = BUILD if cloud_build is None else cloud_build
    if robot_build == cloud:
        return "ok", f"robot/cloud 同为 {cloud}"
    if not robot_build:
        return "unknown", f"车端未上报 build（云端 {cloud}）；多为旧车端或尚未发 state"
    return "mismatch", f"车端 {robot_build} != 云端 {cloud}；必须同批更新"


# ── 请求体 ────────────────────────────────────────────────────
class SessionCreateBody(BaseModel):
    schema_: str = Field(alias="schema")
    request_id: str
    profile_id: str = P.PROFILE_ID
    expected_boot_id: Optional[str] = None
    protocol_hash: str
    mapping_hash: Optional[str] = None

    model_config = {"populate_by_name": True}


class ReqBody(BaseModel):
    schema_: str = Field(alias="schema")
    request_id: str
    reason: Optional[str] = None

    model_config = {"populate_by_name": True}


# ── 工具 ──────────────────────────────────────────────────────
def _fail(code: str, message: str = "", request_id: Optional[str] = None):
    raise HTTPException(status_code=P.ERR.get(code, 400),
                        detail={"code": code, "message": message or code,
                                "request_id": request_id})


def _require_control(user: User):
    """teleop 域内的权限校验：错误体必须是 {code,message,request_id}（契约附录A），
    不复用全局 check_permission 的字符串 detail。"""
    if user.role not in PERMISSIONS.get("control_robot", set()):
        _fail("FORBIDDEN", "control_robot permission required")


def _check_schema(schema: Optional[str], request_id: Optional[str] = None):
    if schema != P.SCHEMA:
        _fail("CONTRACT_MISMATCH", f"schema must be {P.SCHEMA}", request_id)


async def _get_robot(db: AsyncSession, robot_id: str, user: User) -> Device:
    """robot_id 复用台账 devices.device_id（契约 §1、§3）。"""
    dev = (await db.execute(
        select(Device).where(Device.device_id == robot_id,
                             Device.device_type == DeviceType.ROBOT))).scalar_one_or_none()
    if dev is None:
        _fail("ROBOT_NOT_FOUND", f"robot {robot_id} not found")
    if not is_platform(user) and dev.greenhouse_id:
        gh = await db.get(Greenhouse, dev.greenhouse_id)
        if gh is None or not can_access_company(user, gh.company_id):
            _fail("ROBOT_NOT_FOUND", "robot not accessible")   # 不泄露存在性
    return dev


def _session_payload(row: TeleopSession, request_id: Optional[str] = None,
                     code: Optional[str] = None) -> Dict[str, Any]:
    return {
        "schema": P.SCHEMA,
        "request_id": request_id,
        "code": code or row.state,
        "session": {
            "robot_id": row.robot_id,
            "boot_id": row.boot_id,
            "session_id": row.id,
            "lease_id": row.lease_id,
            "operator_id": row.actor_id,
            "profile_id": row.profile_id,
            "protocol_hash": row.protocol_hash,
            "mapping_hash": row.mapping_hash,
            "state": row.state,
            "renew_seq": row.renew_seq,
            "display_expires_at": row.expires_at.isoformat() if row.expires_at else None,
            "end_reason": row.end_reason,
            "deny_reason": row.deny_reason,
        },
    }


async def _lookup_idem(db: AsyncSession, actor_id: str, robot_id: str, op: str,
                       request_id: str, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """幂等核对：同键同内容返回原对象；同键异内容 409。"""
    row = (await db.execute(select(TeleopIdempotency).where(
        TeleopIdempotency.actor_id == actor_id,
        TeleopIdempotency.robot_id == robot_id,
        TeleopIdempotency.operation == op,
        TeleopIdempotency.request_id == request_id))).scalar_one_or_none()
    if row is None:
        return None
    if row.payload_hash != P.payload_hash(payload):
        _fail("IDEMPOTENCY_CONFLICT", "same request_id with different payload", request_id)
    return row.response


async def _save_idem(db: AsyncSession, actor_id: str, robot_id: str, op: str,
                     request_id: str, payload: Dict[str, Any], response: Dict[str, Any]) -> None:
    db.add(TeleopIdempotency(
        actor_id=actor_id, robot_id=robot_id, operation=op, request_id=request_id,
        payload_hash=P.payload_hash(payload), response=response,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=IDEM_TTL_HOURS)))
    try:
        await db.commit()
    except IntegrityError:
        # 并发同键：回滚即可，另一请求已写入同内容（异内容在 _lookup 阶段已拦）
        await db.rollback()


async def _load_session_for(db: AsyncSession, robot_id: str, session_id: str,
                           user: User) -> TeleopSession:
    row = await db.get(TeleopSession, session_id)
    if row is None or row.robot_id != robot_id:
        _fail("SESSION_REVOKED", "session not found")
    # 持有者本人，或有 control_robot 权限的管理员
    if row.actor_id != user.id and user.role.value not in ("super_admin", "admin"):
        _fail("FORBIDDEN", "not lease holder")
    return row


# ── 1. 状态 ───────────────────────────────────────────────────
def resolve_connection_state(conn_present: bool, dev_age, state_lag, device_cs):
    """把三个独立证据合成连接状态：连接在不在 / state 还来不来 / 串口反馈新不新。

    纯函数，不碰数据库和 relay，便于隔离验收（见 tests/test_cloud_pkg_a.py）。

    关键点：dev_age 是车端在最后一条 state 里自报的串口反馈年龄，它是**快照**，
    不会自己变大。车端一旦不再发 state，它就永久停在最后一次的样子（常见是 0）。
    所以必须先看 state_lag（云端观测的到达间隔）判断"这份快照还算不算数"，
    再拿 dev_age 判断"快照里的数好不好"。原来的写法把 state_lag 降级成
    "仅当 dev_age 为 None 时"的兜底，一旦缓存过新鲜值，兜底就永远不生效，
    60 秒没有新状态也会报 LIVE。
    """
    if not conn_present:
        return "OFFLINE", None
    if state_lag is not None and state_lag > P.STATE_WATCHDOG_MS:
        return "STALE", "state_not_arriving"
    if dev_age is not None and dev_age > P.FEEDBACK_TIMEOUT_MS:
        return "STALE", "serial_feedback_old"
    if device_cs in ("FAULTED", "STALE", "OFFLINE"):
        return device_cs, "device_reported"
    return "LIVE", None


@router.get("/{robot_id}/teleop/status")
async def teleop_status(robot_id: str, db: AsyncSession = Depends(get_db),
                        user: User = Depends(get_current_user)):
    """只读状态/能力。观察者也可调用（契约 §附录A）。"""
    await _get_robot(db, robot_id, user)
    conn = relay.device_info(robot_id)
    state = relay.last_state(robot_id)
    active = (await db.execute(select(TeleopSession).where(
        TeleopSession.robot_id == robot_id,
        TeleopSession.state.notin_(P.TERMINAL_STATES)))).scalars().first()

    if state:
        payload = dict(state)
        # 判定逻辑集中在 resolve_connection_state：三个证据各自独立、不互相短路。
        dev_age = state.get("feedback_age_ms")
        state_lag = relay.state_lag_ms(robot_id)
        cs, why = resolve_connection_state(
            conn is not None, dev_age, state_lag, (state or {}).get("connection_state"))
        payload["connection_state"] = cs
        if why:
            payload["stale_reason"] = why
        # feedback_age_ms 保持车端自报值（dict(state) 已带），不用云端观测值覆盖
        payload["state_lag_ms"] = state_lag
        # 云端构建号。state 帧本身不带它（车端也不知道云上跑什么），所以在
        # status 响应里补一层：前端和运维都从同一个接口读到"现在是哪套代码"。
        payload["cloud_build"] = BUILD
        # 版本闸结果先在这里暴露，别等点了"申请控制"才看到 409：
        # ok = 两侧同批；mismatch = 车端旧或缺字段，建会话会被拒；
        # unknown = 车端还没上报（刚上线/离线）。
        payload["build_compat"] = build_compat(payload.get("robot_build"))[0]
        if active:
            # 云端控制权会话态单独存放，绝不覆盖车端引擎态 session_state。
            # session_state 来自车端 state 帧（含本轮回填的 READY_ENABLED），是"驱动资格"
            # 的权威来源；云端会话态（READY/ACTIVE/REVOKED）由前端通过 session 对象读取，
            # 二者语义不同，混用会让"零速就绪/保持使能"在轮询路径下到不了页面。
            payload["cloud_session_state"] = active.state
        return payload

    # 未在线：形状照给，值全 null，connection_state=OFFLINE（契约 §附录A）
    return {
        "schema": P.SCHEMA, "type": "state", "robot_id": robot_id,
        "cloud_build": BUILD, "build_compat": "unknown", "robot_build": None,
        "boot_id": conn.boot_id if conn else None,
        "state_seq": None, "robot_uptime_ms": None,
        "session_id": active.id if active else None,
        "lease_id": active.lease_id if active else None,
        # 车端未连接就没有引擎态，必须给 null（不能拿云端会话态顶替），
        # 否则页面会把"离线但云端会话还在"误显成"运动中"。云端控制权会话态见 cloud_session_state。
        "session_state": None,
        "cloud_session_state": active.state if active else None,
        "connection_state": "OFFLINE" if conn is None else "STALE",
        "chassis_control_mode": None, "nav_paused": None,
        "capabilities": (conn.capabilities if conn else None),
        "profile_id": (conn.profile_id if conn else None),
        "mapping_hash": (conn.mapping_hash if conn else None),
        "protocol_hash": (conn.protocol_hash if conn else None),
        "feedback_age_ms": None,
        "velocity": {"vx_mps": None, "vy_mps": None, "wz_radps": None, "valid": False},
        "steering_rad": {"front_left": None, "front_right": None, "rear_left": None,
                         "rear_right": None, "valid": False},
        "battery_percent": None, "fault_codes": None, "zero_homed": None,
        "source_quality": None, "stop_state": None,
        "last_received_seq": None, "last_accepted_seq": None,
        "last_serial_written_seq": None, "last_applied_seq": None,
        "deny_reasons": [],
    }


# ── 2. 申请会话 ────────────────────────────────────────────────
@router.post("/{robot_id}/teleop/sessions", status_code=202)
async def create_session(robot_id: str, body: SessionCreateBody,
                         db: AsyncSession = Depends(get_db),
                         user: User = Depends(get_current_user)):
    _require_control(user)
    _check_schema(body.schema_, body.request_id)
    if body.profile_id != P.PROFILE_ID:
        _fail("CONTRACT_MISMATCH", f"unsupported profile {body.profile_id}", body.request_id)
    if body.protocol_hash != P.PROTOCOL_HASH:
        _fail("CONTRACT_MISMATCH", "protocol_hash mismatch", body.request_id)

    dev = await _get_robot(db, robot_id, user)

    payload = {"op": "create", "profile_id": body.profile_id,
               "expected_boot_id": body.expected_boot_id,
               "protocol_hash": body.protocol_hash, "mapping_hash": body.mapping_hash}
    cached = await _lookup_idem(db, user.id, robot_id, "create", body.request_id, payload)
    if cached:
        return cached

    conn = relay.device_info(robot_id)
    if conn is None:
        _fail("DEVICE_OFFLINE", "robot device ws not connected", body.request_id)
    if body.expected_boot_id and conn.boot_id and body.expected_boot_id != conn.boot_id:
        _fail("BOOT_MISMATCH", "expected_boot_id differs from device boot", body.request_id)
    if body.mapping_hash and conn.mapping_hash and body.mapping_hash != conn.mapping_hash:
        _fail("MAPPING_MISMATCH", "mapping_hash differs from device", body.request_id)

    # 版本闸：两侧构建号必须一致，才允许进入"可控制状态"。
    # SCHEMA 没变不代表兼容——本轮新增的 write_status 查询面、停车写出锚点、
    # 证据字段都是"同一协议下不同语义"：混版不会报错，只会静默退化成旧行为
    # （回执丢、停车按旧口径确认），这种"看起来在跑"比直接失败更难查。
    # 所以宁可在这里拒绝建会话，也不让混版进入可操作状态。
    dev_build = (relay.last_state(robot_id) or {}).get("robot_build")
    _compat, _why = build_compat(dev_build)
    if _compat != "ok":
        _fail("BUILD_MISMATCH", _why, body.request_id)

    gh = await db.get(Greenhouse, dev.greenhouse_id) if dev.greenhouse_id else None
    row = TeleopSession(
        robot_id=robot_id, device_pk=dev.id,
        company_id=(gh.company_id if gh else getattr(user, "company_id", None)),
        actor_id=user.id, lease_id=str(uuid.uuid4()), boot_id=conn.boot_id,
        state="REQUESTED", profile_id=body.profile_id, protocol_hash=body.protocol_hash,
        mapping_hash=body.mapping_hash or conn.mapping_hash,
        requested_at=datetime.now(timezone.utc),
    )
    db.add(row)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        _fail("CONTROL_BUSY", "another operator holds control", body.request_id)

    if not await relay.send_lease_grant(row):
        row.state = "REVOKED"
        row.ended_at = datetime.now(timezone.utc)
        row.end_reason = "device_send_failed"
        await db.commit()
        _fail("DEVICE_OFFLINE", "lease_grant send failed", body.request_id)

    response = _session_payload(row, body.request_id, "REQUESTED")
    await _save_idem(db, user.id, robot_id, "create", body.request_id, payload, response)
    return response


# ── 3. 查询会话 ────────────────────────────────────────────────
@router.get("/{robot_id}/teleop/sessions/{session_id}")
async def get_session(robot_id: str, session_id: str, db: AsyncSession = Depends(get_db),
                      user: User = Depends(get_current_user)):
    _require_control(user)
    row = await _load_session_for(db, robot_id, session_id, user)
    return _session_payload(row)


# ── 4. 续期 ────────────────────────────────────────────────────
@router.post("/{robot_id}/teleop/sessions/{session_id}/renew")
async def renew_session(robot_id: str, session_id: str, body: ReqBody,
                        db: AsyncSession = Depends(get_db),
                        user: User = Depends(get_current_user)):
    _require_control(user)
    _check_schema(body.schema_, body.request_id)
    row = await _load_session_for(db, robot_id, session_id, user)
    if row.state in P.TERMINAL_STATES:
        _fail("SESSION_REVOKED", f"session {row.state.lower()}", body.request_id)
    if row.actor_id != user.id:
        _fail("FORBIDDEN", "only lease holder can renew", body.request_id)

    payload = {"op": "renew"}
    cached = await _lookup_idem(db, user.id, robot_id, "renew", body.request_id, payload)
    if cached:
        return cached
    if row.expires_at and datetime.now(timezone.utc) > row.expires_at + timedelta(
            milliseconds=P.LEASE_RENEW_MS):
        _fail("LEASE_EXPIRED", "lease expired", body.request_id)

    row.renew_seq = (row.renew_seq or 0) + 1
    row.last_renew_at = datetime.now(timezone.utc)
    row.expires_at = row.last_renew_at + timedelta(milliseconds=P.LEASE_VALID_MS)
    await db.commit()
    if not await relay.send_lease_renew(row, row.renew_seq):
        _fail("DEVICE_OFFLINE", "lease_renew send failed", body.request_id)

    response = _session_payload(row, body.request_id)
    await _save_idem(db, user.id, robot_id, "renew", body.request_id, payload, response)
    return response


# ── 5. 停止 ────────────────────────────────────────────────────
@router.post("/{robot_id}/teleop/sessions/{session_id}/stop")
async def stop_session(robot_id: str, session_id: str, body: ReqBody,
                       db: AsyncSession = Depends(get_db),
                       user: User = Depends(get_current_user)):
    """独立停止：不依赖 seq、不受页面 busy 影响（契约 §6）。"""
    _require_control(user)
    _check_schema(body.schema_, body.request_id)
    row = await _load_session_for(db, robot_id, session_id, user)
    if row.state in P.TERMINAL_STATES:
        return {"schema": P.SCHEMA, "request_id": body.request_id,
                "code": "already_terminal", "session_id": row.id, "state": row.state}

    if relay.device_info(robot_id) is None:
        _fail("DEVICE_OFFLINE", "robot device ws not connected", body.request_id)
    await relay.send_lease_revoke(row, "operator_stop")
    payload = {"op": "stop", "reason": (body.reason or "")[:120]}
    response = {"schema": P.SCHEMA, "request_id": body.request_id, "code": "STOP_REQUESTED",
                "session_id": row.id, "state": row.state}
    await _save_idem(db, user.id, robot_id, "stop", body.request_id, payload, response)
    return response


# ── 6. 释放 ────────────────────────────────────────────────────
@router.post("/{robot_id}/teleop/sessions/{session_id}/release")
async def release_session(robot_id: str, session_id: str, body: ReqBody,
                          db: AsyncSession = Depends(get_db),
                          user: User = Depends(get_current_user)):
    """撤销租约并停车；不恢复自主导航（契约 §4）。"""
    _require_control(user)
    _check_schema(body.schema_, body.request_id)
    row = await _load_session_for(db, robot_id, session_id, user)
    if row.state in P.TERMINAL_STATES:
        return {"schema": P.SCHEMA, "request_id": body.request_id,
                "code": "already_terminal", "session_id": row.id, "state": row.state}

    row.state = "RELEASED"
    row.ended_at = datetime.now(timezone.utc)
    row.end_reason = (body.reason or "operator_release")[:64]
    await db.commit()
    await relay.send_lease_revoke(row, row.end_reason)
    response = _session_payload(row, body.request_id, "RELEASED")
    payload = {"op": "release", "reason": (body.reason or "")[:120]}
    await _save_idem(db, user.id, robot_id, "release", body.request_id, payload, response)
    return response


# ── 7. WS 一次性 ticket ────────────────────────────────────────
@router.post("/{robot_id}/teleop/sessions/{session_id}/ws-ticket")
async def ws_ticket(robot_id: str, session_id: str, db: AsyncSession = Depends(get_db),
                    user: User = Depends(get_current_user)):
    _require_control(user)
    row = await _load_session_for(db, robot_id, session_id, user)
    if row.state in P.TERMINAL_STATES:
        _fail("SESSION_REVOKED", f"session {row.state.lower()}")
    if row.actor_id != user.id:
        _fail("FORBIDDEN", "only lease holder can open operator ws")

    ticket = secrets.token_urlsafe(32)
    redis = await get_redis()
    import json as _json
    # 一次性：SET NX + 30s 过期；消费时 GETDEL（契约 §2）
    await redis.set(f"teleop:ticket:{ticket}", _json.dumps({
        "user_id": user.id, "robot_id": robot_id,
        "session_id": row.id, "lease_id": row.lease_id,
    }), ex=P.WS_TICKET_VALID_MS // 1000, nx=True)
    return {"ticket": ticket, "expires_in_ms": P.WS_TICKET_VALID_MS}
