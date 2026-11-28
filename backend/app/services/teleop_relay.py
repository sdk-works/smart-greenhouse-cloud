"""teleop_relay.py — 双 WS 中继与会话状态机（契约 jy.robot.teleop/1.0 §4/§5/§6）。

职责边界（防止越权代替车端判断）：
  * 云端只转发，不生成运动：不按"上次按键"续发，不改写 expires_robot_ms；
  * 挑战有效性由车端用自己的单调时钟判定，云端不拿服务器时钟顶替；
  * ACK 只代表阶段，不代表机械已执行（UI 文案在 C3 处理）。

单控制权：数据库中 ux_teleop_active_robot 部分唯一索引保证；
本模块的字典只存"连接"，不承担"谁有控制权"的裁决。
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from sqlalchemy import select, text, update

from app.core.database import AsyncSessionLocal
from app.models.models import Device, DeviceType, TeleopAudit, TeleopSession
from app.services import teleop_protocol as P

log = logging.getLogger("teleop")

SEND_TIMEOUT_S = 1.0
# 关闭旧连接的超时：超时即放弃等待，不能因为一条死连接阻塞重连。
CLOSE_TIMEOUT_S = 2.0


@dataclass
class DeviceConn:
    robot_id: str
    ws: Any
    boot_id: Optional[str] = None
    protocol_hash: Optional[str] = None
    mapping_hash: Optional[str] = None
    profile_id: Optional[str] = None
    capabilities: Dict[str, Any] = field(default_factory=dict)
    connected_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    backlog: bool = False
    # 连接代次：每次注册自增。上行消息必须与当前登记代次一致才被接受，
    # 否则旧连接（未关干净 / 关闭中）仍能把 state、ACK 灌进来。
    generation: int = 0
    # 已被更新的连接取代。置位后本连接的一切上行、清理动作都不得影响新连接。
    superseded: bool = False


@dataclass
class OperatorConn:
    conn_id: str
    session_id: str
    user_id: str
    ws: Any
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class TeleopRelay:
    """单进程中继。部署限制：V1 只允许一个中继 worker（契约 §10 末段）。"""

    def __init__(self) -> None:
        self._devices: Dict[str, DeviceConn] = {}
        self._operators: Dict[str, Dict[str, OperatorConn]] = {}
        self._last_state: Dict[str, Dict[str, Any]] = {}
        # 最近一条 state 的到达时刻（monotonic 秒）。
        # 断链后 last_state 会残留，只有这个时刻能反映"车还在不在说话"。
        self._last_state_at: Dict[str, float] = {}

    # ── 连接注册 ─────────────────────────────────────────────
    async def register_device(self, robot_id: str, ws: Any, hello: Dict[str, Any]) -> DeviceConn:
        old = self._devices.get(robot_id)
        conn = DeviceConn(robot_id=robot_id, ws=ws, boot_id=hello["boot_id"],
                          protocol_hash=hello["protocol_hash"], mapping_hash=hello["mapping_hash"],
                          profile_id=hello["profile_id"], capabilities=hello["capabilities"],
                          generation=(old.generation + 1 if old is not None else 1))
        # 顺序：先把注册表指向新连接（此后全部下行与有效上行都归它），
        # 再让旧连接失活。反过来的话，清理旧连接的动作可能落到新连接上。
        self._devices[robot_id] = conn

        same_boot = old is not None and old.boot_id == conn.boot_id
        if old is not None:
            old.superseded = True
            # 关闭旧 socket 不阻塞新连接建立；超时只记日志。
            asyncio.create_task(self._close_ws(old, reason="superseded"))

        # 车重启（boot 变化）或首次连接：旧会话一律终止，不复活（契约 §4）。
        # 同 boot 重连视为链路抖动：保留会话，但旧连接上行已失效、旧命令不重放，
        # 运动是否继续由车端 watchdog 决定，不依赖云端撤租。
        if not same_boot:
            await self._revoke_all_for_robot(robot_id, reason="device_reconnected")

        await self._audit(robot_id, None, None, "device_connected",
                          {"boot_id": conn.boot_id, "mapping_hash": conn.mapping_hash,
                           "generation": conn.generation, "replaced_prev": old is not None,
                           "same_boot_reconnect": same_boot})
        return conn

    async def _close_ws(self, conn: DeviceConn, reason: str) -> None:
        """关闭一条已被取代/判死的连接。失败与超时都只记日志，不抛给调用方。"""
        try:
            await asyncio.wait_for(conn.ws.close(code=1000), timeout=CLOSE_TIMEOUT_S)
        except Exception as exc:
            log.info("teleop close ws robot=%s gen=%s reason=%s: %s",
                     conn.robot_id, conn.generation, reason, exc)

    async def unregister_device(self, robot_id: str, conn: DeviceConn) -> None:
        # 只清理"自己仍是当前连接"的情况；被取代的旧连接断开不得撤销新会话。
        if self._devices.get(robot_id) is conn:
            self._devices.pop(robot_id, None)
            await self._revoke_all_for_robot(robot_id, reason="device_disconnected")

    def device_online(self, robot_id: str) -> bool:
        return robot_id in self._devices

    def device_info(self, robot_id: str) -> Optional[DeviceConn]:
        return self._devices.get(robot_id)

    def last_state(self, robot_id: str) -> Optional[Dict[str, Any]]:
        return self._last_state.get(robot_id)

    def state_lag_ms(self, robot_id: str) -> Optional[int]:
        """距最近一条车端 state 的毫秒数；从没收到过则 None。

        注意：这是云端观测到的 state 到达间隔，**不是**车端自报的
        feedback_age_ms（后者是串口反馈年龄，随 state 一起送来，是快照）。
        串口掉了但 WS 还连着时，车端不再发 state，只有这个值会变大。
        """
        at = self._last_state_at.get(robot_id)
        if at is None:
            return None
        return max(0, int((time.monotonic() - at) * 1000))

    async def register_operator(self, session_id: str, user_id: str, ws: Any) -> OperatorConn:
        conn = OperatorConn(conn_id=uuid.uuid4().hex, session_id=session_id, user_id=user_id, ws=ws)
        self._operators.setdefault(session_id, {})[conn.conn_id] = conn
        return conn

    def unregister_operator(self, session_id: str, conn: OperatorConn) -> None:
        group = self._operators.get(session_id)
        if not group:
            return
        group.pop(conn.conn_id, None)
        if not group:
            self._operators.pop(session_id, None)

    # ── 下行：云 → 车 / 云 → 浏览器 ──────────────────────────
    async def send_to_device(self, robot_id: str, msg: Dict[str, Any]) -> bool:
        conn = self._devices.get(robot_id)
        if conn is None:
            return False
        try:
            async with conn.lock:
                await asyncio.wait_for(conn.ws.send_text(_dumps(msg)), timeout=SEND_TIMEOUT_S)
            return True
        except Exception as exc:
            # 背压/断线：不积压重放（契约 §C2），直接判离线，让上层撤销
            log.warning("teleop send_to_device failed robot=%s type=%s gen=%s: %s",
                        robot_id, msg.get("type"), conn.generation, exc)
            # 只清理"本次失败所属的那条连接"。等待发送期间车端可能已经重连，
            # 若无条件按 robot_id 删除，会把刚注册的新连接一并抹掉——
            # 表现是车端在线、云端却认为离线，直到车端下一次重连。
            if self._devices.get(robot_id) is conn:
                conn.superseded = True
                self._devices.pop(robot_id, None)
                asyncio.create_task(self._close_ws(conn, reason="send_failed"))
            return False

    async def send_to_operators(self, session_id: str, msg: Dict[str, Any]) -> int:
        sent = 0
        for conn in list(self._operators.get(session_id, {}).values()):
            try:
                async with conn.lock:
                    await asyncio.wait_for(conn.ws.send_text(_dumps(msg)), timeout=SEND_TIMEOUT_S)
                sent += 1
            except Exception:
                self.unregister_operator(session_id, conn)
        return sent

    def operator_count(self, session_id: str) -> int:
        return len(self._operators.get(session_id, {}))

    # ── 上行：车 → 云 ────────────────────────────────────────
    async def handle_device_message(self, robot_id: str, msg: Dict[str, Any],
                                   conn: Optional[DeviceConn] = None) -> None:
        """处理车端上行。

        conn 为消息实际来源连接。一条连接被取代后 socket 未必立刻关净，
        期间它发来的 state/ACK 仍会进到这里；不作来源校验的话，旧连接能把
        过期状态、旧会话回执写进当前登记，页面看到的就成了别人的数据。
        """
        if conn is not None:
            if conn.superseded or self._devices.get(robot_id) is not conn:
                log.info("teleop drop stale device msg robot=%s gen=%s type=%s",
                         robot_id, conn.generation, msg.get("type"))
                return
            claimed = msg.get("robot_id")
            if claimed is not None and claimed != robot_id:
                log.warning("teleop drop cross-robot msg conn=%s claimed=%s", robot_id, claimed)
                return
            claimed_boot = msg.get("boot_id")
            if claimed_boot and conn.boot_id and claimed_boot != conn.boot_id:
                log.warning("teleop drop foreign-boot msg robot=%s conn_boot=%s msg_boot=%s",
                            robot_id, conn.boot_id, claimed_boot)
                return
        mtype = msg.get("type")
        if mtype == "challenge":
            session = await self._load_session(msg.get("session_id"))
            if session is None:
                return
            await self.send_to_operators(session.id, msg)   # 原样转发，不改 expires
            return
        if mtype == "state":
            await self._handle_device_state(robot_id, msg)
            return
        if mtype == "command_ack":
            await self._forward_ack(msg)
            return
        if mtype == "lease_ready":
            await self._handle_lease_ready(robot_id, msg)
            return
        if mtype == "lease_rejected":
            await self._handle_lease_rejected(robot_id, msg)
            return
        if mtype == "lease_revoked":
            await self._handle_lease_revoked(robot_id, msg)
            return
        log.debug("teleop device message ignored type=%s", mtype)

    async def _handle_lease_ready(self, robot_id: str, msg: Dict[str, Any]) -> None:
        session_id = msg.get("session_id")
        async with AsyncSessionLocal() as db:
            row = await db.get(TeleopSession, session_id) if session_id else None
            if row is None or row.robot_id != robot_id or row.state in P.TERMINAL_STATES:
                return
            if row.boot_id and msg.get("boot_id") != row.boot_id:
                return
            if row.state == "REQUESTED":
                row.state = "READY"
                row.ready_at = datetime.now(timezone.utc)
                row.expires_at = row.ready_at + timedelta(milliseconds=P.LEASE_VALID_MS)
                row.boot_id = msg.get("boot_id") or row.boot_id
                await db.commit()
                await self._audit(robot_id, session_id, row.actor_id, "lease_ready", None)
        await self.send_to_operators(session_id, msg)

    async def _handle_lease_rejected(self, robot_id: str, msg: Dict[str, Any]) -> None:
        session_id = msg.get("session_id")
        code = msg.get("code") or "SESSION_NOT_READY"
        async with AsyncSessionLocal() as db:
            row = await db.get(TeleopSession, session_id) if session_id else None
            if row is None:
                return
            row.state = "REVOKED"
            row.ended_at = datetime.now(timezone.utc)
            row.end_reason = code
            row.deny_reason = code
            await db.commit()
            await self._audit(robot_id, session_id, row.actor_id, "lease_rejected", {"code": code})
        await self.send_to_operators(session_id, msg)

    async def _handle_lease_revoked(self, robot_id: str, msg: Dict[str, Any]) -> None:
        """车端主动撤租（现场接管 / 急停 / 自身门禁）。

        原实现只写审计不改状态，页面会一直停在 ACTIVE，操作者看不出
        控制权已经交还给现场。这里必须把会话落到 REVOKED 并原样转发给
        操作者——页面据此置灰，不用等续期失败才发现。
        """
        session_id = msg.get("session_id")
        reason = msg.get("reason") or "device_revoked"
        actor_id = None
        async with AsyncSessionLocal() as db:
            row = await db.get(TeleopSession, session_id) if session_id else None
            if row is not None and row.robot_id == robot_id:
                actor_id = row.actor_id
                if row.state not in P.TERMINAL_STATES:
                    row.state = "REVOKED"
                    row.ended_at = datetime.now(timezone.utc)
                    row.end_reason = f"device_revoked:{reason}"
                    await db.commit()
        await self._audit(robot_id, session_id, actor_id, "lease_revoked_by_device", msg)
        if session_id:
            # 连接还在，前端收到后自行关闭；收不到也不会卡住（有续期兜底）
            await self.send_to_operators(session_id, msg)

    async def _forward_ack(self, msg: Dict[str, Any]) -> None:
        """command_ack 投递：只投原会话，原会话已终止则只归档。

        曾经采用"原会话终止就改投当前活跃会话"的做法，本意是让操作者能看到
        自己的拒绝回执，但会把旧命令的停车确认（STOP_CONFIRMED）投给新会话。
        新操作者刚按下动作就收到一条旧 ACK，页面若只按 phase 更新提示，
        就会把上一次动作的停稳当成这次命令的结果。
        """
        session_id = msg.get("session_id")
        session = await self._load_session(session_id)
        if session is not None and session.state not in P.TERMINAL_STATES:
            await self.send_to_operators(session.id, msg)
            return
        # 原会话已终止（撤销/释放/超时）：迟到 ACK 仅留痕，不改写任何人当前状态。
        await self._audit(msg.get("robot_id"), session_id, None, "ack_archived",
                          {"type": msg.get("type"), "phase": msg.get("phase"),
                           "code": msg.get("code"), "command_id": msg.get("command_id"),
                           "seq": msg.get("seq"), "reason": "session_not_active"})

    async def _handle_device_state(self, robot_id: str, msg: Dict[str, Any]) -> None:
        self._last_state[robot_id] = msg
        self._last_state_at[robot_id] = time.monotonic()
        session_id = msg.get("session_id")
        if session_id:
            await self.send_to_operators(session_id, msg)
            # 车端拒绝原因 / 本地接管：立即撤销远程，绝不继续争夺（契约 §4 优先级）
            deny = set(msg.get("deny_reasons") or [])
            faults = set(msg.get("fault_codes") or [])
            if "LOCAL_OVERRIDE" in deny or "LOCAL_OVERRIDE" in faults:
                await self._revoke_session(session_id, "LOCAL_OVERRIDE")
            elif msg.get("session_state") == "FAULTED":
                await self._revoke_session(session_id, "FAULTED")

    # ── 上行：浏览器 → 云 → 车 ───────────────────────────────
    async def handle_operator_message(self, session_id: str, user_id: str, msg: Dict[str, Any]) -> None:
        try:
            if msg.get("type") == "stop":
                await self._forward_stop(session_id, user_id, msg)
            elif msg.get("type") == "motion":
                await self._forward_motion(session_id, user_id, msg)
            elif msg.get("type") == "set_speed":
                await self._forward_set_speed(session_id, user_id, msg)
            else:
                # 浏览器不得直发 lease_*（契约 §附录 A）
                await self._reject_to_operator(session_id, P.reject_ack(msg, "BAD_MESSAGE"))
        except P.TeleopError as exc:
            await self._reject_to_operator(session_id, P.reject_ack(msg, exc.code))
        except Exception:
            log.exception("teleop operator message failed")
            await self._reject_to_operator(session_id, P.reject_ack(msg, "INTERNAL_ERROR"))

    async def _load_live_session(self, session_id: str, user_id: str) -> TeleopSession:
        async with AsyncSessionLocal() as db:
            row = await db.get(TeleopSession, session_id)
        if row is None:
            raise P.TeleopError("SESSION_REVOKED", "session not found")
        if row.state in P.TERMINAL_STATES:
            raise P.TeleopError("SESSION_REVOKED", f"session {row.state.lower()}")
        if row.actor_id != user_id:
            raise P.TeleopError("FORBIDDEN", "not lease holder")
        return row

    async def _forward_motion(self, session_id: str, user_id: str, msg: Dict[str, Any]) -> None:
        info = P.validate_motion(msg)
        row = await self._load_live_session(session_id, user_id)
        if row.state not in ("READY", "ACTIVE"):
            raise P.TeleopError("SESSION_NOT_READY", f"state={row.state}")
        conn = self._devices.get(row.robot_id)
        if conn is None:
            raise P.TeleopError("DEVICE_OFFLINE", "robot ws not connected")
        if row.boot_id and msg.get("boot_id") != row.boot_id:
            raise P.TeleopError("BOOT_MISMATCH", "boot_id differs from lease")
        if msg.get("lease_id") != row.lease_id:
            raise P.TeleopError("LEASE_EXPIRED", "lease_id mismatch")
        if info["mapping_hash"] != (conn.mapping_hash or ""):
            raise P.TeleopError("MAPPING_MISMATCH", "mapping_hash differs from device")
        action = info["action"]
        cap = (conn.capabilities or {}).get(action) or {}
        if not cap.get("supported") or not cap.get("verified"):
            raise P.TeleopError("ACTION_UNSUPPORTED", f"{action} not verified")
        # 租约到期：云端只做展示级判断，车端仍以自身时钟兜底
        if row.expires_at and datetime.now(timezone.utc) > row.expires_at + timedelta(
                milliseconds=P.LEASE_RENEW_MS):
            raise P.TeleopError("LEASE_EXPIRED", "lease expired")
        ok = await self.send_to_device(row.robot_id, msg)   # 原样转发，不加工
        if not ok:
            raise P.TeleopError("DEVICE_OFFLINE", "device ws send failed")
        if row.state == "READY":
            async with AsyncSessionLocal() as db:
                await db.execute(update(TeleopSession).where(TeleopSession.id == session_id)
                                 .values(state="ACTIVE", activated_at=datetime.now(timezone.utc)))
                await db.commit()

    async def _forward_stop(self, session_id: str, user_id: str, msg: Dict[str, Any]) -> None:
        # 停止独立处理：先转发，再谈校验 —— 缺 seq/旧 seq 都不能挡住停车（契约 §6）
        info = P.validate_stop(msg)
        row = await self._load_live_session(session_id, user_id)
        conn = self._devices.get(row.robot_id)
        reason = info["reason"]
        if conn is None:
            raise P.TeleopError("DEVICE_OFFLINE", "robot ws not connected")
        fwd = dict(msg)
        fwd.update({
            "schema": P.SCHEMA, "type": "stop", "robot_id": row.robot_id,
            "boot_id": row.boot_id, "session_id": row.id, "lease_id": row.lease_id,
            "command_id": info["command_id"], "seq": info["seq"], "reason": reason,
        })
        ok = await self.send_to_device(row.robot_id, fwd)
        if not ok:
            raise P.TeleopError("DEVICE_OFFLINE", "device ws send failed")
        # 停止后回到 ACTIVE：会话仍持有控制权，可继续按键（单次连续运动 5s 由前端计时）
        await self._reject_to_operator(session_id, {
            "schema": P.SCHEMA, "type": "command_ack", "robot_id": row.robot_id,
            "boot_id": row.boot_id, "session_id": row.id, "lease_id": row.lease_id,
            "command_id": info["command_id"], "seq": info["seq"],
            "phase": "STOP_REQUESTED", "code": "OK", "robot_uptime_ms": None,
        })

    async def _forward_set_speed(self, session_id: str, user_id: str, msg: Dict[str, Any]) -> None:
        """档位切换：透传给车端，由 guardian 热生效。

        与 motion 的两点不同：
          * 不校验 challenge —— 档位不是"当下这一下动作"，没有时效概念；
          * 不占用 seq —— 它不参与运动排序，占号会把后续 motion 顶成 OLD_SEQUENCE。
        但仍然必须持有租约：档位决定"这车最快能跑多快"，让没有控制权的人改它，
        等于替别人调油门上限。
        """
        info = P.validate_set_speed(msg)
        row = await self._load_live_session(session_id, user_id)
        if row.state not in ("READY", "ACTIVE"):
            raise P.TeleopError("SESSION_NOT_READY", f"state={row.state}")
        conn = self._devices.get(row.robot_id)
        if conn is None:
            raise P.TeleopError("DEVICE_OFFLINE", "robot ws not connected")
        fwd = dict(msg)
        fwd.update({
            "schema": P.SCHEMA, "type": "set_speed", "robot_id": row.robot_id,
            "boot_id": row.boot_id, "session_id": row.id, "lease_id": row.lease_id,
            "command_id": info["command_id"], "level": info["level"],
        })
        ok = await self.send_to_device(row.robot_id, fwd)
        if not ok:
            raise P.TeleopError("DEVICE_OFFLINE", "device ws send failed")
        # 档位改动要留痕：出事故时得能回答"当时是几档"
        await self._audit(row.robot_id, row.id, user_id, "set_speed",
                          {"level": info["level"]})

    async def _reject_to_operator(self, session_id: str, ack: Dict[str, Any]) -> None:
        await self.send_to_operators(session_id, ack)

    # ── 会话生命周期 ─────────────────────────────────────────
    async def send_lease_grant(self, session: TeleopSession) -> bool:
        msg = {
            "schema": P.SCHEMA, "type": "lease_grant", "robot_id": session.robot_id,
            "boot_id": session.boot_id, "session_id": session.id, "lease_id": session.lease_id,
            "operator_id": session.actor_id, "profile_id": session.profile_id,
            "protocol_hash": session.protocol_hash, "mapping_hash": session.mapping_hash,
            "lease_valid_for_ms": P.LEASE_VALID_MS,
        }
        return await self.send_to_device(session.robot_id, msg)

    async def send_lease_renew(self, session: TeleopSession, renew_seq: int) -> bool:
        msg = {
            "schema": P.SCHEMA, "type": "lease_renew", "robot_id": session.robot_id,
            "boot_id": session.boot_id, "session_id": session.id, "lease_id": session.lease_id,
            "renew_seq": renew_seq, "lease_valid_for_ms": P.LEASE_VALID_MS,
        }
        return await self.send_to_device(session.robot_id, msg)

    async def send_lease_revoke(self, session: TeleopSession, reason: str) -> None:
        msg = {
            "schema": P.SCHEMA, "type": "lease_revoke", "robot_id": session.robot_id,
            "boot_id": session.boot_id, "session_id": session.id, "lease_id": session.lease_id,
            "reason": reason,
        }
        await self.send_to_device(session.robot_id, msg)

    async def on_operator_identity_lost(self, session_id: str, user_id: str, reason: str) -> None:
        """操作者身份失效：撤销其租约并请求停车（不广播给其他会话）。"""
        row = await self._load_session(session_id)
        if row is None or row.actor_id != user_id or row.state in P.TERMINAL_STATES:
            return
        await self._revoke_session(session_id, reason)

    async def _revoke_session(self, session_id: str, reason: str) -> None:
        async with AsyncSessionLocal() as db:
            row = await db.get(TeleopSession, session_id)
            if row is None or row.state in P.TERMINAL_STATES:
                return
            row.state = "REVOKED"
            row.ended_at = datetime.now(timezone.utc)
            row.end_reason = reason
            await db.commit()
            snapshot = row
        await self.send_lease_revoke(snapshot, reason)
        await self.send_to_operators(session_id, {
            "schema": P.SCHEMA, "type": "lease_revoke", "robot_id": snapshot.robot_id,
            "boot_id": snapshot.boot_id, "session_id": snapshot.id,
            "lease_id": snapshot.lease_id, "reason": reason,
        })
        await self._audit(snapshot.robot_id, snapshot.id, snapshot.actor_id, "session_revoked",
                          {"reason": reason})

    async def _revoke_all_for_robot(self, robot_id: str, reason: str) -> None:
        async with AsyncSessionLocal() as db:
            rows = (await db.execute(
                select(TeleopSession).where(
                    TeleopSession.robot_id == robot_id,
                    TeleopSession.state.notin_(P.TERMINAL_STATES)))).scalars().all()
        for row in rows:
            await self._revoke_session(row.id, reason)

    async def revoke_all_on_startup(self) -> int:
        """云重启：存量控制权全部撤销，不自动续租（契约 §4）。"""
        async with AsyncSessionLocal() as db:
            rows = (await db.execute(
                select(TeleopSession).where(
                    TeleopSession.state.notin_(P.TERMINAL_STATES)))).scalars().all()
            for row in rows:
                row.state = "REVOKED"
                row.ended_at = datetime.now(timezone.utc)
                row.end_reason = "cloud_restart"
            await db.commit()
        return len(rows)

    async def _load_session(self, session_id: Optional[str]) -> Optional[TeleopSession]:
        if not session_id:
            return None
        async with AsyncSessionLocal() as db:
            return await db.get(TeleopSession, session_id)

    async def _load_active_session(self, robot_id: Optional[str]) -> Optional[TeleopSession]:
        if not robot_id:
            return None
        async with AsyncSessionLocal() as db:
            return (await db.execute(select(TeleopSession).where(
                TeleopSession.robot_id == robot_id,
                TeleopSession.state.notin_(P.TERMINAL_STATES)))).scalars().first()

    async def _audit(self, robot_id: str, session_id: Optional[str], actor_id: Optional[str],
                     event: str, detail: Any) -> None:
        try:
            async with AsyncSessionLocal() as db:
                db.add(TeleopAudit(robot_id=robot_id, session_id=session_id,
                                   actor_id=actor_id, event=event, detail=detail))
                await db.commit()
        except Exception:
            log.exception("teleop audit write failed")


def _dumps(msg: Dict[str, Any]) -> str:
    import json
    return json.dumps(msg, ensure_ascii=False, separators=(",", ":"))


relay = TeleopRelay()
