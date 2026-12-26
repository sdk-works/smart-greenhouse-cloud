#!/usr/bin/env python3
"""teleop_device_sim.py — 假车端（契约 jy.robot.teleop/1.0），C2 验收用。

它不是安全认证工具，只用于证明云端链路；实车另按试验卡验证。

行为：hello → 收 lease_grant 回 lease_ready → 10Hz challenge / state →
收到 motion 校验挑战后回 ACCEPTED→SERIAL_WRITTEN（模拟写入假底盘）→
收到 stop 回 STOP_REQUESTED 并按速度阈值回 STOP_CONFIRMED。

注入：--delay-ms（下行延迟）、--drop-every N（每 N 帧丢 1）、--dup-every N（重复帧）、
      --no-feedback（不发 state，验证 FEEDBACK_STALE 路径）、--boot 变化（模拟重启）。

统计：打印运动帧 Received/Accepted/Rejected 与假底盘非零输出次数，
      满足契约"不能只看 200 或 WS 连通"。
"""
import argparse
import asyncio
import json
import signal
import random
import time
import uuid

import websockets

SCHEMA = "jy.robot.teleop/1.0"
PROTOCOL_HASH = "55d850aa817163346177f5c7dbdd14c8c99c76b1208a1379bffff67203be2689"
MAPPING_HASH = "dev-local-mapping"
PROFILE = "slow_v1"

ACTIONS = {"forward": (0.05, 0.0), "reverse": (-0.05, 0.0),
           "left": (0.0, 0.08), "right": (0.0, -0.08), "stop": (0.0, 0.0)}


class Sim:
    def __init__(self, args):
        self.args = args
        self.boot_id = args.boot or str(uuid.uuid4())
        self.robot_id = args.robot
        self.session_id = None
        self.lease_id = None
        self.uptime0 = time.monotonic()
        self.challenges = {}          # id -> expires_robot_ms
        self.challenge_seq = 0
        self.state_seq = 0
        self.last_nonzero_seq = 0
        self.last_valid_nonzero_ms = None
        self.stop_deadline = None
        self.velocity = (0.0, 0.0)
        self.tasks = []
        self.stats = {"motion_rx": 0, "accepted": 0, "rejected": 0,
                      "nonzero_output": 0, "stops": 0, "stop_confirmed": 0}
        self.stop_flag = asyncio.Event()

    def uptime_ms(self):
        return int((time.monotonic() - self.uptime0) * 1000)

    async def send(self, ws, msg):
        if self.args.drop_every and random.randrange(self.args.drop_every) == 0:
            return
        await ws.send(json.dumps(msg))
        if self.args.dup_every and random.randrange(self.args.dup_every) == 0:
            await ws.send(json.dumps(msg))

    async def ticker_challenge(self, ws):
        while not self.stop_flag.is_set():
            if self.session_id:
                self.challenge_seq += 1
                cid = str(uuid.uuid4())
                issued = self.uptime_ms()
                self.challenges[cid] = issued + 300
                if len(self.challenges) > 8:
                    self.challenges.pop(next(iter(self.challenges)))
                await self.send(ws, {
                    "schema": SCHEMA, "type": "challenge", "robot_id": self.robot_id,
                    "boot_id": self.boot_id, "session_id": self.session_id,
                    "lease_id": self.lease_id, "challenge_id": cid,
                    "challenge_seq": self.challenge_seq,
                    "issued_robot_ms": issued, "expires_robot_ms": issued + 300})
            await asyncio.sleep(0.1)

    async def ticker_state(self, ws):
        if self.args.no_feedback:
            return
        while not self.stop_flag.is_set():
            self.state_seq += 1
            now = self.uptime_ms()
            # 停车看门狗：200ms 无新有效非零帧 → 主动停（契约 §7）
            if (self.last_valid_nonzero_ms is not None
                    and self.velocity != (0.0, 0.0)
                    and now - self.last_valid_nonzero_ms > 200):
                self.velocity = (0.0, 0.0)
            if self.stop_deadline and now >= self.stop_deadline:
                self.velocity = (0.0, 0.0)
                self.stop_deadline = None
            await self.send(ws, {
                "schema": SCHEMA, "type": "state", "robot_id": self.robot_id,
                "boot_id": self.boot_id, "session_id": self.session_id,
                "lease_id": self.lease_id, "state_seq": self.state_seq,
                "robot_uptime_ms": now,
                "session_state": "ACTIVE" if self.session_id else "IDLE",
                "connection_state": "LIVE", "chassis_control_mode": 34,
                "nav_paused": True,
                "capabilities": {a: {"supported": True, "verified": True,
                                     "source": "simulation_fixture"} for a in ACTIONS},
                "profile_id": PROFILE, "mapping_hash": MAPPING_HASH,
                "protocol_hash": PROTOCOL_HASH, "feedback_age_ms": 10,
                "velocity": {"vx_mps": self.velocity[0], "vy_mps": 0.0,
                             "wz_radps": self.velocity[1], "valid": True},
                "steering_rad": {"front_left": 0, "front_right": 0,
                                 "rear_left": 0, "rear_right": 0, "valid": True},
                "battery_percent": 70, "fault_codes": [], "zero_homed": True,
                "source_quality": {"zero_homed": "user_reported", "state": "simulation_fixture"},
                "stop_state": "STOP_CONFIRMED" if self.velocity == (0.0, 0.0) else "MOVING",
                "last_received_seq": self.last_nonzero_seq or None,
                "last_accepted_seq": self.last_nonzero_seq or None,
                "last_serial_written_seq": self.last_nonzero_seq or None,
                "last_applied_seq": None, "deny_reasons": []})
            await asyncio.sleep(0.1)

    async def handle(self, ws, msg):
        mtype = msg.get("type")
        if mtype == "lease_grant":
            self.session_id = msg["session_id"]
            self.lease_id = msg["lease_id"]
            await self.send(ws, {
                "schema": SCHEMA, "type": "lease_ready", "robot_id": self.robot_id,
                "boot_id": self.boot_id, "session_id": self.session_id,
                "lease_id": self.lease_id, "session_state": "READY",
                "robot_uptime_ms": self.uptime_ms()})
        elif mtype == "lease_renew":
            pass
        elif mtype == "lease_revoke":
            self.session_id = None
            self.velocity = (0.0, 0.0)
            await self.send(ws, {
                "schema": SCHEMA, "type": "lease_revoked", "robot_id": self.robot_id,
                "boot_id": self.boot_id, "session_id": msg.get("session_id"),
                "lease_id": msg.get("lease_id"), "reason": msg.get("reason")})
        elif mtype == "motion":
            await self.on_motion(ws, msg)
        elif mtype == "stop":
            await self.on_stop(ws, msg)
        elif mtype == "hello":
            pass

    async def on_motion(self, ws, msg):
        self.stats["motion_rx"] += 1
        if self.args.delay_ms:
            await asyncio.sleep(self.args.delay_ms / 1000)
        action = msg.get("action")
        cid = msg.get("challenge_id")
        expires = msg.get("expires_robot_ms")
        now = self.uptime_ms()
        code = None
        if msg.get("session_id") != self.session_id or msg.get("boot_id") != self.boot_id:
            code = "BOOT_MISMATCH"
        elif msg.get("lease_id") != self.lease_id:
            code = "LEASE_EXPIRED"
        elif self.challenges.get(cid) != expires:
            code = "CHALLENGE_INVALID"
        elif now >= expires:
            code = "COMMAND_EXPIRED"
        elif msg.get("seq", 0) <= self.last_nonzero_seq:
            code = "OLD_SEQUENCE"
        elif not msg.get("deadman"):
            code = "DEADMAN_REQUIRED"

        ack = {"schema": SCHEMA, "type": "command_ack", "robot_id": self.robot_id,
               "boot_id": self.boot_id, "session_id": msg.get("session_id"),
               "lease_id": msg.get("lease_id"), "command_id": msg.get("command_id"),
               "seq": msg.get("seq"), "phase": "REJECTED" if code else "ACCEPTED",
               "code": code or "OK", "robot_uptime_ms": now}
        if code:
            self.stats["rejected"] += 1
            await self.send(ws, ack)
            return
        self.stats["accepted"] += 1
        self.last_nonzero_seq = msg.get("seq")
        self.last_valid_nonzero_ms = now
        self.velocity = ACTIONS.get(action, (0.0, 0.0))
        self.stats["nonzero_output"] += 1
        await self.send(ws, ack)
        ack2 = dict(ack, phase="SERIAL_WRITTEN")
        await self.send(ws, ack2)

    async def on_stop(self, ws, msg):
        self.stats["stops"] += 1
        self.velocity = (0.0, 0.0)
        self.last_valid_nonzero_ms = None
        self.stop_deadline = self.uptime_ms() + 300
        base = {"schema": SCHEMA, "type": "command_ack", "robot_id": self.robot_id,
                "boot_id": self.boot_id, "session_id": msg.get("session_id"),
                "lease_id": msg.get("lease_id"), "command_id": msg.get("command_id"),
                "seq": msg.get("seq"), "robot_uptime_ms": self.uptime_ms()}
        await self.send(ws, dict(base, phase="STOP_REQUESTED", code="OK"))
        await asyncio.sleep(0.32)
        await self.send(ws, dict(base, phase="STOP_CONFIRMED", code="OK",
                                 robot_uptime_ms=self.uptime_ms()))
        self.stats["stop_confirmed"] += 1

    async def shutdown(self):
        """SIGTERM 时走正常收尾：关 ws → async for 退出 → finally 打印 stats。"""
        ws = getattr(self, "ws", None)
        if ws is not None:
            await ws.close()

    async def run(self):
        url = self.args.url.rstrip("/") + f"/{self.robot_id}/teleop/device-ws"
        headers = {"Authorization": f"Bearer {self.args.token}"}
        # websockets 13+ 用 additional_headers；12.x 的 connect 仍是 legacy 实现，参数名为 extra_headers
        major = int(websockets.__version__.split(".")[0])
        hdr_kw = "additional_headers" if major >= 13 else "extra_headers"
        async with websockets.connect(url, max_size=64 * 1024,
                                      **{hdr_kw: headers}) as ws:
            self.ws = ws
            await self.send(ws, {
                "schema": SCHEMA, "type": "hello", "robot_id": self.robot_id,
                "boot_id": self.boot_id, "protocol_hash": PROTOCOL_HASH,
                "mapping_hash": MAPPING_HASH, "profile_id": PROFILE,
                "robot_uptime_ms": self.uptime_ms(),
                "capabilities": {a: {"supported": True, "verified": True,
                                     "source": "simulation_fixture"} for a in ACTIONS}})
            print(f"[sim] connected robot={self.robot_id} boot={self.boot_id}", flush=True)
            self.tasks = [asyncio.create_task(self.ticker_challenge(ws)),
                          asyncio.create_task(self.ticker_state(ws))]
            try:
                async for raw in ws:
                    await self.handle(ws, json.loads(raw))
            finally:
                self.stop_flag.set()
                for t in self.tasks:
                    t.cancel()
                print("[sim] stats:", json.dumps(self.stats), flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="ws://127.0.0.1:8000/api/v1/robots")
    ap.add_argument("--robot", default="robot_demo_01")
    ap.add_argument("--token", default="sim-device-token")
    ap.add_argument("--boot", default=None)
    ap.add_argument("--delay-ms", type=int, default=0)
    ap.add_argument("--drop-every", type=int, default=0)
    ap.add_argument("--dup-every", type=int, default=0)
    ap.add_argument("--no-feedback", action="store_true")
    args = ap.parse_args()
    sim = Sim(args)

    async def _amain():
        try:
            asyncio.get_event_loop().add_signal_handler(
                signal.SIGTERM, lambda: asyncio.ensure_future(sim.shutdown()))
        except (NotImplementedError, RuntimeError):
            pass
        await sim.run()

    try:
        asyncio.run(_amain())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
