#!/usr/bin/env python3
"""e2e_teleop_neg.py — teleop V1 异常/安全路径验收（隔离实例 8100）。

覆盖：单控制权互斥、ticket 一次性、错误 ticket 拒绝、设备断链撤权 + status 不再假 LIVE。
"""
import asyncio
import json
import signal
import subprocess
import sys
import uuid

import httpx
import websockets

BASE = "http://127.0.0.1:8100/api/v1"
WSBASE = "ws://127.0.0.1:8100/api/v1/robots"
ROBOT = "robot_demo_01"
SCHEMA = "jy.robot.teleop/1.0"
PROTOCOL_HASH = "55d850aa817163346177f5c7dbdd14c8c99c76b1208a1379bffff67203be2689"
MAPPING_HASH = "dev-local-mapping"
PROFILE = "slow_v1"
VENDOR_PY = "/opt/greenhouse/venv/bin/python"
SIM = "/opt/greenhouse-nightly/teleop-v1/simulator/teleop_device_sim.py"

OP1 = "e2e-op-token"
OP2 = "e2e-op-token2"
H1 = {"Authorization": f"Bearer {OP1}"}
H2 = {"Authorization": f"Bearer {OP2}"}
_major = int(websockets.__version__.split(".")[0])
HDR_KW = "additional_headers" if _major >= 13 else "extra_headers"
URL = f"{WSBASE}/{ROBOT}/teleop/operator-ws"
results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {detail}", flush=True)
    return ok


def start_sim():
    return subprocess.Popen(
        [VENDOR_PY, SIM, "--url", WSBASE, "--robot", ROBOT, "--token", "sim-device-token"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


async def wait_online(c, timeout=8.0):
    end = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < end:
        r = await c.get(f"{BASE}/robots/{ROBOT}/teleop/status", headers=H1)
        st = r.json()
        if st.get("connection_state") == "LIVE":
            return st
        await asyncio.sleep(0.2)
    return None


async def wait_offline(c, timeout=8.0):
    end = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < end:
        r = await c.get(f"{BASE}/robots/{ROBOT}/teleop/status", headers=H1)
        if r.json().get("connection_state") == "OFFLINE":
            return True
        await asyncio.sleep(0.2)
    return False


async def try_ticket(ticket, timeout=4.0):
    """连 operator-ws 并等结果：返回 ('open'|'closed', code)。"""
    try:
        async with websockets.connect(URL, max_size=64 * 1024, **{HDR_KW: {}}) as ws:
            await ws.send(json.dumps({"schema": SCHEMA, "type": "auth", "ticket": ticket}))
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
                return "open", json.loads(raw).get("type")
            except websockets.exceptions.ConnectionClosed as e:
                return "closed", (e.rcvd.code if e.rcvd else None)
    except websockets.exceptions.ConnectionClosed as e:
        return "closed", (e.rcvd.code if e.rcvd else None)
    except Exception as e:                       # noqa: BLE001
        return "error", str(e)


async def main():
    sim = start_sim()
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            st = await wait_online(c)
            if not check("设备上线（准备）", st is not None):
                return
            boot = st.get("boot_id")

            # 清遗留
            if st.get("session_id"):
                await c.post(f"{BASE}/robots/{ROBOT}/teleop/sessions/{st['session_id']}/release",
                             headers=H1, json={"schema": SCHEMA,
                                               "request_id": str(uuid.uuid4()),
                                               "reason": "neg_cleanup"})

            def create_body():
                return {"schema": SCHEMA, "request_id": str(uuid.uuid4()),
                        "profile_id": PROFILE, "protocol_hash": PROTOCOL_HASH,
                        "mapping_hash": MAPPING_HASH, "expected_boot_id": boot}

            r1 = await c.post(f"{BASE}/robots/{ROBOT}/teleop/sessions", headers=H1,
                              json=create_body())
            s1 = (r1.json() or {}).get("session") or {}
            check("操作者1 取得控制权", r1.status_code == 202, f"{r1.status_code}")
            if not s1.get("session_id"):
                return

            # 单控制权
            r2 = await c.post(f"{BASE}/robots/{ROBOT}/teleop/sessions", headers=H2,
                              json=create_body())
            code2 = ((r2.json() or {}).get("detail") or {})
            code2 = code2.get("code") if isinstance(code2, dict) else None
            check("操作者2 被拒绝 CONTROL_BUSY", r2.status_code == 409 and code2 == "CONTROL_BUSY",
                  f"{r2.status_code} code={code2}")

            # ticket 一次性
            t = await c.post(f"{BASE}/robots/{ROBOT}/teleop/sessions/{s1['session_id']}/ws-ticket",
                             headers=H1, json={})
            ticket = (t.json() or {}).get("ticket")
            k1, v1 = await try_ticket(ticket)
            check("首次使用 ticket 可开 WS", k1 == "open", f"{k1}/{v1}")
            k2, v2 = await try_ticket(ticket)
            check("同一 ticket 二次使用被拒 4401", k2 == "closed" and v2 == 4401, f"{k2}/{v2}")

            k3, v3 = await try_ticket("bogus-ticket-value")
            check("伪造 ticket 被拒 4401", k3 == "closed" and v3 == 4401, f"{k3}/{v3}")

            # 断链撤权 + status 不再假 LIVE
            sim.send_signal(signal.SIGTERM)
            sim.wait(timeout=10)
            off = await wait_offline(c)
            check("车端断链后 status=OFFLINE", off, "")

            g = await c.get(f"{BASE}/robots/{ROBOT}/teleop/sessions/{s1['session_id']}",
                            headers=H1)
            sess = (g.json() or {}).get("session") or {}
            check("断链后会话被撤销 REVOKED", sess.get("state") == "REVOKED",
                  f"state={sess.get('state')} reason={sess.get('end_reason')}")
    finally:
        try:
            sim.kill()
        except Exception:
            pass

    total, passed = len(results), sum(1 for _, ok, _ in results if ok)
    print(f"\n=== NEG {passed}/{total} PASS ===", flush=True)
    sys.exit(0 if passed == total else 1)


if __name__ == "__main__":
    asyncio.run(main())
