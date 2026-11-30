"""teleop_ws.py — 两条 WebSocket（契约 §2/§附录A）。

  * device-ws：车端主动连接，Authorization: Bearer <device_token>；
  * operator-ws：浏览器连接，第一帧 auth 携带一次性 ticket（30s、一次消费）。

共同约束：认证前不转发任何状态/控制；3 秒不认证关闭 4401；身份失效最长 5 秒内复查并撤销。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from typing import Any, Dict, Optional

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from sqlalchemy import select

from app.core.database import AsyncSessionLocal
from app.core.redis import get_redis
from app.models.models import Device, TeleopSession, User
from app.services import teleop_protocol as P
from app.services.teleop_relay import relay

log = logging.getLogger("teleop.ws")
router = APIRouter()

AUTH_TIMEOUT_S = P.WS_AUTH_TIMEOUT_MS / 1000
TOKEN_RECHECK_S = P.TOKEN_RECHECK_MAX_MS / 1000


async def _consume_ticket(ticket: str) -> Optional[Dict[str, Any]]:
    """一次性消费：GETDEL 原子的取走即失效（契约 §2）。"""
    redis = await get_redis()
    key = f"teleop:ticket:{ticket}"
    try:
        raw = await redis.getdel(key)
    except Exception:
        raw = await redis.get(key)
        if raw:
            await redis.delete(key)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def _device_token_ok(device: Device, presented: str) -> bool:
    """设备凭据校验：优先 devices.config.teleop_token（存 sha256），其次环境变量（模拟/台架）。
    绝不复用人类 admin 口令（契约 §2）。"""
    if not presented:
        return False
    cfg = device.config or {}
    digest = (cfg.get("teleop_token_sha256") or "").lower()
    if digest:
        return hashlib.sha256(presented.encode("utf-8")).hexdigest() == digest
    fallback = os.getenv("TELEOP_DEVICE_TOKEN", "")
    return bool(fallback) and presented == fallback


async def _load_robot(robot_id: str) -> Optional[Device]:
    async with AsyncSessionLocal() as db:
        return (await db.execute(
            select(Device).where(Device.device_id == robot_id))).scalar_one_or_none()


async def _unified_control_allowed(user, robot_id):
    from app.core.config import settings
    if not settings.UNIFIED_PLATFORM_ENABLED:
        return True
    from app.models.platform_access import PlatformAccess
    from app.models.models import Greenhouse
    from app.core.platform_policy import principal_for
    async with AsyncSessionLocal() as db:
        policy=await db.get(PlatformAccess,user.id)
        p=principal_for(user,policy)
        if "operations.control" not in p.capabilities:
            return False
        robot=(await db.execute(select(Device).where(Device.device_id==robot_id))).scalars().first()
        if not robot or (p.greenhouse_ids is not None and robot.greenhouse_id not in p.greenhouse_ids):
            return False
        gh=await db.get(Greenhouse,robot.greenhouse_id) if robot.greenhouse_id else None
        return p.platform_operator or bool(gh and (gh.company_id or "c0000000-0000-0000-0000-000000000001")==p.company_id)


# ── 设备侧 ────────────────────────────────────────────────────
@router.websocket("/{robot_id}/teleop/device-ws")
async def device_ws(websocket: WebSocket, robot_id: str):
    auth_header = websocket.headers.get("authorization") or ""
    presented = auth_header[7:].strip() if auth_header.lower().startswith("bearer ") else ""
    robot = await _load_robot(robot_id)
    await websocket.accept()
    if robot is None or not _device_token_ok(robot, presented):
        await websocket.close(code=4401)
        return

    conn = None
    try:
        raw = await asyncio.wait_for(websocket.receive_text(), timeout=AUTH_TIMEOUT_S)
        msg = P.parse(raw, max_bytes=P.MAX_STATE_BYTES)
        if msg.get("type") != "hello":
            await websocket.close(code=4401)
            return
        hello = P.validate_hello(msg)
        if hello["boot_id"] is None:
            await websocket.close(code=4401)
            return
        conn = await relay.register_device(robot_id, websocket, hello)
        log.info("teleop device connected robot=%s boot=%s", robot_id, hello["boot_id"])

        while True:
            raw = await websocket.receive_text()
            try:
                msg = P.parse(raw, max_bytes=P.MAX_STATE_BYTES)
                P.validate_envelope(msg)
            except P.TeleopError as exc:
                # 畸形/超长：契约 §8 关闭 1008/1009
                await websocket.close(code=1009 if exc.code == "TOO_LONG" else 1008)
                return
            await relay.handle_device_message(robot_id, msg, conn)
    except (WebSocketDisconnect, asyncio.TimeoutError, asyncio.CancelledError):
        pass
    except P.TeleopError as exc:
        try:
            await websocket.close(code=1008 if exc.code != "TOO_LONG" else 1009)
        except Exception:
            pass
    except Exception:
        log.exception("teleop device ws error robot=%s", robot_id)
    finally:
        if conn is not None:
            await relay.unregister_device(robot_id, conn)
            log.info("teleop device disconnected robot=%s gen=%s closed_superseded=%s",
                     robot_id, conn.generation, conn.superseded)


# ── 操作者侧 ──────────────────────────────────────────────────
@router.websocket("/{robot_id}/teleop/operator-ws")
async def operator_ws(websocket: WebSocket, robot_id: str):
    await websocket.accept()
    ticket_raw = None
    try:
        raw = await asyncio.wait_for(websocket.receive_text(), timeout=AUTH_TIMEOUT_S)
        first = P.parse(raw)
        if first.get("type") != "auth":
            await websocket.close(code=4401)
            return
        ticket_raw = first.get("ticket")
        if not isinstance(ticket_raw, str) or not ticket_raw:
            await websocket.close(code=4401)
            return
        grant = await _consume_ticket(ticket_raw)
        if not grant or grant.get("robot_id") != robot_id:
            await websocket.close(code=4401)          # 过期/已消费/串机器人
            return

        # 会话与租约必须仍然有效，否则不给开（旧 ticket 不能复活旧会话）
        async with AsyncSessionLocal() as db:
            row = await db.get(TeleopSession, grant.get("session_id"))
            user = await db.get(User, grant.get("user_id"))
        if row is None or row.state in P.TERMINAL_STATES or row.lease_id != grant.get("lease_id"):
            await websocket.close(code=4403)
            return
        if user is None or not user.is_active or not await _unified_control_allowed(user, robot_id):
            await websocket.close(code=4401)
            return

        conn = await relay.register_operator(row.id, user.id, websocket)
        log.info("teleop operator connected robot=%s session=%s user=%s",
                 robot_id, row.id, user.id)

        stop_recheck = asyncio.Event()

        async def _recheck_token():
            """身份失效最长 5 秒内撤销（契约 §2）。"""
            while True:
                await asyncio.sleep(TOKEN_RECHECK_S)
                try:
                    async with AsyncSessionLocal() as db:
                        cur = await db.get(User, user.id)
                        sess = await db.get(TeleopSession, row.id)
                    if cur is None or not cur.is_active or not await _unified_control_allowed(cur, robot_id):
                        await relay.on_operator_identity_lost(row.id, user.id, "user_disabled")
                        await websocket.close(code=4401)
                        stop_recheck.set()
                        return
                    if sess is None or sess.state in P.TERMINAL_STATES:
                        await websocket.close(code=4403)
                        stop_recheck.set()
                        return
                except Exception:
                    log.exception("teleop token recheck failed")

        task = asyncio.create_task(_recheck_token())
        try:
            while not stop_recheck.is_set():
                raw = await websocket.receive_text()
                try:
                    msg = P.parse(raw)                 # 控制帧 ≤2048B
                except P.TeleopError as exc:
                    await websocket.close(code=1009 if exc.code == "TOO_LONG" else 1008)
                    return
                async with AsyncSessionLocal() as db:
                    current_user=await db.get(User,user.id)
                if current_user is None or not current_user.is_active or not await _unified_control_allowed(current_user,robot_id):
                    await websocket.close(code=4403)
                    return
                await relay.handle_operator_message(row.id, user.id, msg)
        finally:
            task.cancel()
            relay.unregister_operator(row.id, conn)
    except (WebSocketDisconnect, asyncio.TimeoutError, asyncio.CancelledError):
        pass
    except P.TeleopError:
        try:
            await websocket.close(code=4401)
        except Exception:
            pass
    except Exception:
        log.exception("teleop operator ws error robot=%s", robot_id)
