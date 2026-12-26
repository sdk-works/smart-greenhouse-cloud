#!/usr/bin/env python3
"""e2e_teleop.py — teleop V1 全链路验收（模拟车 + 操作者 WS），跑在隔离实例 8100。

判定口径：不看 HTTP 200 / WS 连通，看「车端是否真的收到并写入」——
模拟车输出的 stats.nonzero_output > 0 且云端收到 SERIAL_WRITTEN 才算通过。
"""
import asyncio
import json
import subprocess
import sys
import uuid

import httpx
import websockets

BASE = "http://127.0.0.1:8100/api/v1"
WSBASE = "ws://127.0.0.1:8100/api/v1/robots"
ROBOT = "robot_demo_01"
TOKEN = "e2e-op-token"
PROTOCOL_HASH = "55d850aa817163346177f5c7dbdd14c8c99c76b1208a1379bffff67203be2689"
MAPPING_HASH = "dev-local-mapping"
PROFILE = "slow_v1"
SCHEMA = "jy.robot.teleop/1.0"
VENDOR_PY = "/opt/greenhouse/venv/bin/python"
SIM = "/opt/greenhouse-nightly/teleop-v1/simulator/teleop_device_sim.py"

H = {"Authorization": f"Bearer {TOKEN}"}
_major = int(websockets.__version__.split(".")[0])
HDR_KW = "additional_headers" if _major >= 13 else "extra_headers"

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}", flush=True)
    return ok


async def recv_until(ws, pred, timeout=3.0):
    """收帧直到 pred 命中；返回 (命中帧, 期间收到的所有帧)。"""
    seen = []
    deadline = asyncio.get_event_loop().time() + timeout
    while True:
        left = deadline - asyncio.get_event_loop().time()
        if left <= 0:
            return None, seen
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=left)
        except asyncio.TimeoutError:
            return None, seen
        msg = json.loads(raw)
        seen.append(msg)
        if pred(msg):
            return msg, seen


async def main():
    sim = subprocess.Popen(
        [VENDOR_PY, SIM, "--url", WSBASE, "--robot", ROBOT, "--token", "sim-device-token"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)

    async def read_sim_until(marker, timeout=10):
        loop = asyncio.get_event_loop()
        end = loop.time() + timeout
        lines = []
        while loop.time() < end:
            line = await loop.run_in_executor(None, sim.stdout.readline)
            if not line:
                break
            lines.append(line.rstrip())
            if marker in line:
                return True, lines
        return False, lines

    ok, lines = await read_sim_until("[sim] connected")
    if not check("车端 WS 连接并完成 hello", ok, lines[-1] if lines else "no output"):
        sim.kill()
        return

    try:
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.get(f"{BASE}/robots/{ROBOT}/teleop/status", headers=H)
            st = r.json()
            check("status 200 且设备在线",
                  r.status_code == 200 and st.get("connection_state") == "LIVE",
                  f"{r.status_code} conn={st.get('connection_state')}")
            boot_id = st.get("boot_id")

            # 清掉遗留活跃会话，避免 CONTROL_BUSY 干扰
            if st.get("session_id") and st.get("session_state") not in ("IDLE", "RELEASED"):
                await c.post(f"{BASE}/robots/{ROBOT}/teleop/sessions/{st['session_id']}/release",
                             headers=H, json={"schema": SCHEMA,
                                              "request_id": str(uuid.uuid4()),
                                              "reason": "e2e_cleanup"})

            body = {"schema": SCHEMA, "request_id": str(uuid.uuid4()),
                    "profile_id": PROFILE, "protocol_hash": PROTOCOL_HASH,
                    "mapping_hash": MAPPING_HASH, "expected_boot_id": boot_id}
            r = await c.post(f"{BASE}/robots/{ROBOT}/teleop/sessions", headers=H, json=body)
            sess = (r.json() or {}).get("session") or {}
            sid, lease = sess.get("session_id"), sess.get("lease_id")
            check("创建会话 202", r.status_code == 202, f"{r.status_code} {r.text[:120]}")
            if not sid:
                return

            # 等 READY（车端回 lease_ready）
            state = None
            for _ in range(30):
                await asyncio.sleep(0.1)
                g = await c.get(f"{BASE}/robots/{ROBOT}/teleop/sessions/{sid}", headers=H)
                state = ((g.json() or {}).get("session") or {}).get("state")
                if state in ("READY", "ACTIVE"):
                    break
            check("会话进入 READY", state == "READY", f"state={state}")

            r = await c.post(f"{BASE}/robots/{ROBOT}/teleop/sessions/{sid}/ws-ticket",
                             headers=H, json={})
            ticket = (r.json() or {}).get("ticket")
            check("签发 ws-ticket", r.status_code == 200 and bool(ticket), f"{r.status_code}")

            url = f"{WSBASE}/{ROBOT}/teleop/operator-ws"
            async with websockets.connect(url, max_size=64 * 1024,
                                          **{HDR_KW: {}}) as ws:
                await ws.send(json.dumps({"schema": SCHEMA, "type": "auth", "ticket": ticket}))
                ch, seen = await recv_until(ws, lambda m: m.get("type") == "challenge", 4.0)
                check("操作者 WS 鉴权并收到 challenge", ch is not None,
                      f"frames={len(seen)}")
                if ch is None:
                    return

                seq = 1000
                accepted = serial_written = 0
                for i, action in enumerate(["forward", "forward", "left"]):
                    seq += 1
                    frame = {"schema": SCHEMA, "type": "motion", "robot_id": ROBOT,
                             "boot_id": boot_id, "session_id": sid, "lease_id": lease,
                             "command_id": str(uuid.uuid4()), "seq": seq,
                             "action": action, "deadman": True, "profile_id": PROFILE,
                             "mapping_hash": MAPPING_HASH,
                             "challenge_id": ch.get("challenge_id"),
                             "expires_robot_ms": ch.get("expires_robot_ms")}
                    await ws.send(json.dumps(frame))
                    ack, _ = await recv_until(
                        ws, lambda m: (m.get("type") == "command_ack"
                                       and m.get("command_id") == frame["command_id"]
                                       and m.get("phase") in ("ACCEPTED", "REJECTED",
                                                              "SERIAL_WRITTEN")), 2.0)
                    if ack and ack.get("phase") == "REJECTED":
                        check(f"motion[{i}] {action} 被接受", False, f"code={ack.get('code')}")
                        break
                    if ack:
                        accepted += 1
                        # 同 command 的 SERIAL_WRITTEN 紧随其后
                        sw, _ = await recv_until(
                            ws, lambda m: (m.get("type") == "command_ack"
                                           and m.get("command_id") == frame["command_id"]
                                           and m.get("phase") == "SERIAL_WRITTEN"), 1.5)
                        if sw:
                            serial_written += 1
                    # 下一帧用最新 challenge（300ms 有效）
                    ch2, _ = await recv_until(ws, lambda m: m.get("type") == "challenge", 1.0)
                    if ch2:
                        ch = ch2

                check("motion 全部 ACCEPTED", accepted == 3, f"accepted={accepted}/3")
                check("车端确认写入 SERIAL_WRITTEN", serial_written == 3,
                      f"serial_written={serial_written}/3")

                seq += 1
                stop = {"schema": SCHEMA, "type": "stop", "robot_id": ROBOT,
                        "boot_id": boot_id, "session_id": sid, "lease_id": lease,
                        "command_id": str(uuid.uuid4()), "seq": seq, "reason": "e2e_done"}
                await ws.send(json.dumps(stop))
                conf, _ = await recv_until(
                    ws, lambda m: (m.get("type") == "command_ack"
                                   and m.get("phase") == "STOP_CONFIRMED"), 3.0)
                check("停车确认 STOP_CONFIRMED", conf is not None,
                      f"{(conf or {}).get('code')}")

            r = await c.post(f"{BASE}/robots/{ROBOT}/teleop/sessions/{sid}/release",
                             headers=H, json={"schema": SCHEMA,
                                              "request_id": str(uuid.uuid4()),
                                              "reason": "e2e_done"})
            rel = ((r.json() or {}).get("session") or {}).get("state")
            check("释放会话 RELEASED", rel == "RELEASED", f"{r.status_code} state={rel}")

    finally:
        sim.terminate()
        try:
            out, _ = await asyncio.get_event_loop().run_in_executor(None, sim.communicate)
        except Exception:
            out = ""
        stats = None
        for line in (out or "").splitlines():
            if line.startswith("[sim] stats:"):
                stats = json.loads(line.split("[sim] stats:", 1)[1].strip())
        check("车端统计：假底盘非零输出 > 0",
              bool(stats) and stats.get("nonzero_output", 0) > 0, json.dumps(stats))

    total = len(results)
    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\n=== E2E {passed}/{total} PASS ===", flush=True)
    sys.exit(0 if passed == total else 1)


if __name__ == "__main__":
    asyncio.run(main())
