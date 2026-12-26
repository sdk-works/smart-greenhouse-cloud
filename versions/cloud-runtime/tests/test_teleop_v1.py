"""test_teleop_v1.py — 小车远程手动控制 V1（契约 jy.robot.teleop/1.0）云侧向量。

覆盖原则：每条用例都统计"云端实际发给车端的消息"，不看 HTTP 200 就算通过
（契约 §四.5：必须统计车端输出和假底盘动作次数）。

明确不在本文件验证（属于车端，云端不代偿）：
  V03 左右映射物理语义、V09/V10/V11 挑战有效性与边界、V15 旧 seq 拒绝、
  V17 200ms 看门狗、V18 C2 反馈失联、V25/V26 停车确认与 STOP_CONFIRMED。
云侧只保证"不改写 expires、不伪造挑战、不按上次意图续发"。
"""
import asyncio
import json
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import select, text

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models.models import Device, DeviceStatus, DeviceType, TeleopSession, User, UserRole
from app.services import teleop_protocol as P
from app.services.teleop_relay import relay
from tests.conftest import auth

API = settings.API_PREFIX
ROBOT = "TLR1"
BOOT = "11111111-1111-4111-8111-111111111111"
MAPPING = "337a156be6477bb853ac29c12610aa9a040a5adc6f9935a7ddc317a5e70a2476"

CAPS = {a: {"supported": True, "verified": True, "source": "simulation_fixture"}
        for a in P.ACTIONS}


class FakeDeviceWS:
    """假车端连接：记录云端实际下发的每一帧，供统计"车端输出"。"""

    def __init__(self):
        self.sent = []

    async def send_text(self, payload):
        self.sent.append(json.loads(payload))

    def of_type(self, mtype):
        return [m for m in self.sent if m.get("type") == mtype]

    def motions(self):
        return self.of_type("motion")

    def nonzero_motions(self):
        return [m for m in self.motions() if m.get("action") not in (None, "stop")]


def hello(boot=BOOT, mapping=MAPPING, caps=None):
    return {"schema": P.SCHEMA, "type": "hello", "robot_id": ROBOT, "boot_id": boot,
            "protocol_hash": P.PROTOCOL_HASH, "mapping_hash": mapping,
            "profile_id": P.PROFILE_ID, "robot_uptime_ms": 9000,
            "capabilities": caps or CAPS}


async def _cleanup():
    async with AsyncSessionLocal() as db:
        await db.execute(text("DELETE FROM teleop_sessions WHERE robot_id=:r"), {"r": ROBOT})
        await db.execute(text("DELETE FROM teleop_idempotency WHERE robot_id=:r"), {"r": ROBOT})
        await db.execute(text("DELETE FROM teleop_audit WHERE robot_id=:r"), {"r": ROBOT})
        await db.execute(text("DELETE FROM devices WHERE device_id=:r"), {"r": ROBOT})
        await db.commit()
    relay._devices.pop(ROBOT, None)
    relay._operators.clear()
    relay._last_state.pop(ROBOT, None)


@pytest_asyncio.fixture
async def ctx(schema_ready, make_user):
    """机器人 + 假车端连接 + 管理员 token。"""
    await _cleanup()
    async with AsyncSessionLocal() as db:
        db.add(Device(device_id=ROBOT, name="远程控制测试车", device_type=DeviceType.ROBOT,
                      status=DeviceStatus.OFFLINE, greenhouse_id=None))
        await db.commit()
    user, token = await make_user(role=UserRole.ADMIN)
    ws = FakeDeviceWS()
    await relay.register_device(ROBOT, ws, hello())
    yield {"user": user, "token": token, "ws": ws}
    await _cleanup()


async def _create(client, token, request_id=None, mapping=MAPPING, protocol=P.PROTOCOL_HASH,
                  boot=BOOT, expected=None):
    body = {"schema": P.SCHEMA, "request_id": request_id or str(uuid.uuid4()),
            "profile_id": P.PROFILE_ID, "protocol_hash": protocol, "mapping_hash": mapping}
    if expected:
        body["expected_boot_id"] = expected
    return await client.post(f"{API}/robots/{ROBOT}/teleop/sessions", json=body,
                             headers=auth(token))


async def _ready(client, token, ctx):
    r = await _create(client, token)
    assert r.status_code == 202, r.text
    payload = r.json()
    sid = payload["session"]["session_id"]
    lease = payload["session"]["lease_id"]
    await relay.handle_device_message(ROBOT, {
        "schema": P.SCHEMA, "type": "lease_ready", "robot_id": ROBOT, "boot_id": BOOT,
        "session_id": sid, "lease_id": lease, "session_state": "READY",
        "robot_uptime_ms": 9900})
    ctx["ws"].sent.clear()
    return sid, lease


def _motion(sid, lease, action="forward", seq=1, cmd=None, boot=BOOT,
            challenge="44444444-4444-4444-8444-444444444444", expires=10300, deadman=True):
    return {"schema": P.SCHEMA, "type": "motion", "robot_id": ROBOT, "boot_id": boot,
            "session_id": sid, "lease_id": lease, "command_id": cmd or str(uuid.uuid4()),
            "seq": seq, "action": action, "profile_id": P.PROFILE_ID,
            "mapping_hash": MAPPING, "challenge_id": challenge,
            "expires_robot_ms": expires, "deadman": deadman}


# ── V27 非法消息 ──────────────────────────────────────────────
@pytest.mark.asyncio
async def test_v27_bad_messages_rejected():
    cases = [
        ('{"a":1,"a":2}', "BAD_MESSAGE"),                       # 重复键
        ('{"v":NaN}', "BAD_MESSAGE"),                           # NaN
        ('{"v":Infinity}', "BAD_MESSAGE"),                      # Infinity
        ('not json', "BAD_MESSAGE"),
        ('[1,2,3]', "BAD_MESSAGE"),
        ('{"seq":true}', "BAD_MESSAGE"),                        # 布尔 seq
        ('{"seq":1.5}', "BAD_MESSAGE"),                         # 小数 seq
        ('{"seq":-1}', "BAD_MESSAGE"),                          # 负数 seq
        ('{"x":"' + "a" * 3000 + '"}', "TOO_LONG"),             # 超长
    ]
    for raw, code in cases:
        with pytest.raises(P.TeleopError) as exc:
            msg = P.parse(raw)
            P.check_int(msg, "seq", 1, P.SEQ_MAX, required=False) if "seq" in msg else None
        assert exc.value.code == code, f"{raw[:30]} -> {exc.value.code}"


@pytest.mark.asyncio
async def test_v27_unknown_control_field():
    """未知控制字段必须拒绝，不能静默忽略（V1 不接受任意电机/速度字段）。"""
    msg = _motion("s", "l", seq=1)
    msg["motor_rpm"] = 3000
    with pytest.raises(P.TeleopError) as exc:
        P.validate_motion(msg)
    assert exc.value.code == "BAD_MESSAGE"


# ── V12 deadman ──────────────────────────────────────────────
@pytest.mark.asyncio
async def test_v12_deadman_required():
    msg = _motion("s", "l", deadman=False)
    with pytest.raises(P.TeleopError) as exc:
        P.validate_motion(msg)
    assert exc.value.code == "DEADMAN_REQUIRED"


# ── V05 非 READY 不能动 ──────────────────────────────────────
@pytest.mark.asyncio
async def test_v05_motion_before_ready(ctx, client):
    r = await _create(client, ctx["token"])
    assert r.status_code == 202
    sid = r.json()["session"]["session_id"]
    lease = r.json()["session"]["lease_id"]
    ctx["ws"].sent.clear()
    await relay.handle_operator_message(sid, ctx["user"].id, _motion(sid, lease))
    # 车端一帧非零运动都不该收到
    assert ctx["ws"].nonzero_motions() == []


# ── V01 正常转发，字段原样（不改写挑战有效期）────────────────
@pytest.mark.asyncio
async def test_v01_motion_forwarded_verbatim(ctx, client):
    sid, lease = await _ready(client, ctx["token"], ctx)
    msg = _motion(sid, lease, action="forward", challenge="cccccccc-cccc-4ccc-8ccc-cccccccccccc",
                  expires=12345)
    await relay.handle_operator_message(sid, ctx["user"].id, msg)
    got = ctx["ws"].motions()
    assert len(got) == 1
    assert got[0]["challenge_id"] == "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    assert got[0]["expires_robot_ms"] == 12345          # 云端不得改写
    assert got[0]["action"] == "forward"
    async with AsyncSessionLocal() as db:
        row = await db.get(TeleopSession, sid)
        assert row.state == "ACTIVE"


# ── V04 未验证动作 ──────────────────────────────────────────
@pytest.mark.asyncio
async def test_v04_unverified_action(ctx, client):
    caps = {k: dict(v) for k, v in CAPS.items()}
    caps["left"] = {"supported": True, "verified": False, "source": "simulation_fixture"}
    relay._devices[ROBOT].capabilities = caps
    sid, lease = await _ready(client, ctx["token"], ctx)
    await relay.handle_operator_message(sid, ctx["user"].id, _motion(sid, lease, action="left"))
    assert ctx["ws"].nonzero_motions() == []


# ── V06 旧 boot ─────────────────────────────────────────────
@pytest.mark.asyncio
async def test_v06_boot_mismatch(ctx, client):
    sid, lease = await _ready(client, ctx["token"], ctx)
    await relay.handle_operator_message(
        sid, ctx["user"].id, _motion(sid, lease, boot="99999999-9999-4999-8999-999999999999"))
    assert ctx["ws"].nonzero_motions() == []


# ── V07 过期租约 ────────────────────────────────────────────
@pytest.mark.asyncio
async def test_v07_lease_expired(ctx, client):
    sid, lease = await _ready(client, ctx["token"], ctx)
    async with AsyncSessionLocal() as db:
        row = await db.get(TeleopSession, sid)
        row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=10)
        await db.commit()
    await relay.handle_operator_message(sid, ctx["user"].id, _motion(sid, lease))
    assert ctx["ws"].nonzero_motions() == []


# ── V16 停止不能被旧 seq 挡住 ───────────────────────────────
@pytest.mark.asyncio
async def test_v16_stop_forwarded_despite_old_seq(ctx, client):
    sid, lease = await _ready(client, ctx["token"], ctx)
    await relay.handle_operator_message(sid, ctx["user"].id, _motion(sid, lease, seq=9))
    ctx["ws"].sent.clear()
    # 旧 seq=2 的 stop 必须照样下发
    await relay.handle_operator_message(sid, ctx["user"].id, {
        "schema": P.SCHEMA, "type": "stop", "robot_id": ROBOT, "boot_id": BOOT,
        "session_id": sid, "lease_id": lease, "command_id": str(uuid.uuid4()),
        "seq": 2, "reason": "operator_release"})
    stops = ctx["ws"].of_type("stop")
    assert len(stops) == 1 and stops[0]["reason"] == "operator_release"
    async with AsyncSessionLocal() as db:      # 会话仍存活，没有被 stop 弄死
        assert (await db.get(TeleopSession, sid)).state in ("READY", "ACTIVE")


# ── V19 单控制权（数据库裁决，两个并发请求）──────────────────
@pytest.mark.asyncio
async def test_v19_single_controller_db_level(ctx, client):
    sid1, _ = await _ready(client, ctx["token"], ctx)
    r2 = await _create(client, ctx["token"])
    assert r2.status_code == 409
    assert r2.json()["detail"]["code"] == "CONTROL_BUSY"

    # 直接并发插入两行，验证唯一索引真的挡（不是靠应用层先查后插）
    from sqlalchemy.exc import IntegrityError
    async def _insert():
        async with AsyncSessionLocal() as db:
            db.add(TeleopSession(robot_id=ROBOT, device_pk="x", actor_id="a",
                                 lease_id=str(uuid.uuid4()), state="REQUESTED",
                                 protocol_hash=P.PROTOCOL_HASH))
            try:
                await db.commit()
                return True
            except IntegrityError:
                await db.rollback()
                return False
    results = await asyncio.gather(_insert(), _insert())
    assert results.count(True) <= 1, "唯一索引未生效：同时存在多个未终止会话"


# ── V20 幂等 ────────────────────────────────────────────────
@pytest.mark.asyncio
async def test_v20_idempotency(ctx, client):
    rid = str(uuid.uuid4())
    r1 = await _create(client, ctx["token"], request_id=rid)
    assert r1.status_code == 202
    # 同键同内容：返回同一会话，不新建
    r2 = await _create(client, ctx["token"], request_id=rid)
    assert r2.status_code == 202
    assert r2.json()["session"]["session_id"] == r1.json()["session"]["session_id"]
    # 同键异内容：409
    r3 = await _create(client, ctx["token"], request_id=rid, mapping="f" * 64)
    assert r3.status_code == 409
    assert r3.json()["detail"]["code"] in ("IDEMPOTENCY_CONFLICT", "MAPPING_MISMATCH")


# ── V22 车端重连（新 boot）终止旧会话 ────────────────────────
@pytest.mark.asyncio
async def test_v22_device_reconnect_revokes(ctx, client):
    sid, _ = await _ready(client, ctx["token"], ctx)
    new_ws = FakeDeviceWS()
    await relay.register_device(ROBOT, new_ws, hello(boot="22222222-2222-4222-8222-222222222222"))
    async with AsyncSessionLocal() as db:
        row = await db.get(TeleopSession, sid)
        assert row.state == "REVOKED" and row.end_reason == "device_reconnected"
    # 旧会话不能再发运动
    new_ws.sent.clear()
    await relay.handle_operator_message(sid, ctx["user"].id, _motion(sid, "x"))
    assert new_ws.nonzero_motions() == []


# ── V21 现场接管 → 撤销远程 ─────────────────────────────────
@pytest.mark.asyncio
async def test_v21_local_override_revokes(ctx, client):
    sid, lease = await _ready(client, ctx["token"], ctx)
    await relay.handle_device_message(ROBOT, {
        "schema": P.SCHEMA, "type": "state", "robot_id": ROBOT, "boot_id": BOOT,
        "session_id": sid, "lease_id": lease, "state_seq": 1, "session_state": "ACTIVE",
        "connection_state": "LIVE", "deny_reasons": ["LOCAL_OVERRIDE"], "fault_codes": []})
    async with AsyncSessionLocal() as db:
        row = await db.get(TeleopSession, sid)
        assert row.state == "REVOKED" and row.end_reason == "LOCAL_OVERRIDE"


# ── V28 契约/映射不匹配 ────────────────────────────────────
@pytest.mark.asyncio
async def test_v28_contract_mismatch(ctx, client):
    r = await _create(client, ctx["token"], protocol="0" * 64)
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "CONTRACT_MISMATCH"
    r2 = await _create(client, ctx["token"], mapping="1" * 64)
    assert r2.status_code == 409
    assert r2.json()["detail"]["code"] == "MAPPING_MISMATCH"


# ── V29 权限：观察者不能控 ─────────────────────────────────
@pytest.mark.asyncio
async def test_v29_viewer_cannot_control(ctx, client, make_user):
    viewer, vtoken = await make_user(role=UserRole.VIEWER)
    r = await _create(client, vtoken)
    assert r.status_code == 403
    assert r.json()["detail"]["code"] == "FORBIDDEN"
    # 观察者可以读状态
    s = await client.get(f"{API}/robots/{ROBOT}/teleop/status", headers=auth(vtoken))
    assert s.status_code == 200


# ── 停止/释放走 HTTP 也要真的下发给车 ───────────────────────
@pytest.mark.asyncio
async def test_http_release_revokes_device_lease(ctx, client):
    sid, lease = await _ready(client, ctx["token"], ctx)
    r = await client.post(f"{API}/robots/{ROBOT}/teleop/sessions/{sid}/release",
                          json={"schema": P.SCHEMA, "request_id": str(uuid.uuid4())},
                          headers=auth(ctx["token"]))
    assert r.status_code == 200, r.text
    assert r.json()["session"]["state"] == "RELEASED"
    assert len(ctx["ws"].of_type("lease_revoke")) == 1
    async with AsyncSessionLocal() as db:
        assert (await db.get(TeleopSession, sid)).state == "RELEASED"


@pytest.mark.asyncio
async def test_renew_sequence_increments(ctx, client):
    sid, lease = await _ready(client, ctx["token"], ctx)
    for _ in range(2):
        r = await client.post(f"{API}/robots/{ROBOT}/teleop/sessions/{sid}/renew",
                              json={"schema": P.SCHEMA, "request_id": str(uuid.uuid4())},
                              headers=auth(ctx["token"]))
        assert r.status_code == 200, r.text
    renews = ctx["ws"].of_type("lease_renew")
    assert [m["renew_seq"] for m in renews] == [1, 2]


# ── status 断链后不得仍报 LIVE（last_state 残留陷阱）─────────
@pytest.mark.asyncio
async def test_status_offline_after_device_disconnect(ctx, client):
    sid, lease = await _ready(client, ctx["token"], ctx)
    await relay.handle_device_message(ROBOT, {
        "schema": P.SCHEMA, "type": "state", "robot_id": ROBOT, "boot_id": BOOT,
        "session_id": sid, "lease_id": lease, "state_seq": 1, "session_state": "ACTIVE",
        "connection_state": "LIVE", "deny_reasons": [], "fault_codes": []})

    r = await client.get(f"{API}/robots/{ROBOT}/teleop/status", headers=auth(ctx["token"]))
    assert r.json()["connection_state"] == "LIVE"

    # 生产侧传的是 register_device 返回的 DeviceConn，不是底层 ws
    await relay.unregister_device(ROBOT, relay.device_info(ROBOT))

    r = await client.get(f"{API}/robots/{ROBOT}/teleop/status", headers=auth(ctx["token"]))
    assert r.json()["connection_state"] == "OFFLINE", "断链后仍报 LIVE 会误导操作者"

    async with AsyncSessionLocal() as db:
        row = await db.get(TeleopSession, sid)
        assert row.state == "REVOKED" and row.end_reason == "device_disconnected"

# ────────────────────────────────────────────────────────────────
# 车端交接 §5 三条差异的回归（2026-10-31 硬化）
# 原则同全文：断言云端真正做出来的事（DB 状态 / 投递给了谁），不看 200。
# ────────────────────────────────────────────────────────────────

class FakeOperatorWS:
    """假浏览器连接：记录云端投给操作者的每一帧。"""

    def __init__(self):
        self.sent = []

    async def send_text(self, payload):
        self.sent.append(json.loads(payload))

    def of_type(self, mtype):
        return [m for m in self.sent if m.get("type") == mtype]


@pytest.mark.asyncio
async def test_h1_lease_revoked_updates_session(ctx, client):
    """车端主动撤租必须改会话状态并通知操作者。

    原实现只写审计：页面停在 ACTIVE，操作者以为还握着控制权，
    实际上现场已经接管——这是最危险的一种"看起来正常"。
    """
    sid, lease = await _ready(client, ctx["token"], ctx)
    op = FakeOperatorWS()
    await relay.register_operator(sid, ctx["user"].id, op)

    await relay.handle_device_message(ROBOT, {
        "schema": P.SCHEMA, "type": "lease_revoked", "robot_id": ROBOT, "boot_id": BOOT,
        "session_id": sid, "lease_id": lease, "reason": "local_override",
    })

    async with AsyncSessionLocal() as db:
        row = await db.get(TeleopSession, sid)
        assert row.state == "REVOKED", "车端撤租后会话仍停在 %s" % row.state
        assert row.end_reason == "device_revoked:local_override"
        assert row.ended_at is not None
    assert op.of_type("lease_revoked"), "操作者没收到撤租通知，页面不会置灰"


@pytest.mark.asyncio
async def test_h2_ack_routes_to_current_session(ctx, client):
    """旧会话的 command_ack 要改投到当前活跃会话。

    车端 ack 捎的是发起命令时的 session_id。会话被撤销后操作者开了新会话，
    按旧 id 投递 → 当前操作者看不到"我这条被拒了"，只会觉得车不听话。
    """
    old_sid, _ = await _ready(client, ctx["token"], ctx)
    await relay._revoke_session(old_sid, "operator_release")

    new_sid, _ = await _ready(client, ctx["token"], ctx)
    op_new = FakeOperatorWS()
    await relay.register_operator(new_sid, ctx["user"].id, op_new)

    await relay.handle_device_message(ROBOT, {
        "schema": P.SCHEMA, "type": "command_ack", "robot_id": ROBOT, "boot_id": BOOT,
        "session_id": old_sid, "lease_id": "stale", "command_id": "cmd-1", "seq": 7,
        "phase": "REJECTED", "code": "COMMAND_EXPIRED", "robot_uptime_ms": 10000,
    })

    codes = [m.get("code") for m in op_new.of_type("command_ack")]
    assert codes == ["COMMAND_EXPIRED"], "旧会话的拒绝回执没有改投给当前操作者：%s" % codes


@pytest.mark.asyncio
async def test_h3_status_feedback_age_and_faulted(ctx, client):
    """status 的 connection_state 判据（契约对齐版）：

    - 车端自报 feedback_age_ms 是主判据；契约不规定 state 频率，
      引擎空闲 1Hz 合法，不能拿云端观测的 state 到达间隔判 STALE。
    - 兜底：state 彻底停发超过 STATE_WATCHDOG_MS(10s) 才算 STALE。
    - 车端自报 FAULTED 不能被云端 LIVE 覆盖。
    """
    sid, lease = await _ready(client, ctx["token"], ctx)

    def state_msg(conn_state="LIVE", dev_age=None):
        m = {"schema": P.SCHEMA, "type": "state", "robot_id": ROBOT, "boot_id": BOOT,
             "session_id": sid, "lease_id": lease, "state_seq": 1,
             "robot_uptime_ms": 10000, "session_state": "ACTIVE",
             "connection_state": conn_state, "deny_reasons": []}
        if dev_age is not None:
            m["feedback_age_ms"] = dev_age
        return m

    url = f"{API}/robots/{ROBOT}/teleop/status"

    # 1) 1Hz 空闲设备：state 停发 1s，但车端自报反馈新鲜 → 必须 LIVE
    await relay.handle_device_message(ROBOT, state_msg(dev_age=20))
    relay._last_state_at[ROBOT] = time.monotonic() - 1.0
    j = (await client.get(url, headers=auth(ctx["token"]))).json()
    assert j["connection_state"] == "LIVE", "1Hz 合法设备被误判 %s" % j["connection_state"]
    assert j["feedback_age_ms"] == 20, "feedback_age_ms 应为车端自报值，实际 %s" % j["feedback_age_ms"]
    assert j["state_lag_ms"] >= 900, "state_lag_ms 应反映云端观测间隔"

    # 2) 车端自报反馈过期（串口掉了）→ STALE，即使 state 还在 1Hz 发
    await relay.handle_device_message(ROBOT, state_msg(dev_age=1000))
    j = (await client.get(url, headers=auth(ctx["token"]))).json()
    assert j["connection_state"] == "STALE", "自报 1000ms 未判 STALE：%s" % j["connection_state"]

    # 3) 兜底：设备不报 feedback_age_ms 且 state 停发超 10s → STALE
    await relay.handle_device_message(ROBOT, state_msg(dev_age=None))
    relay._last_state_at[ROBOT] = time.monotonic() - P.STATE_WATCHDOG_MS / 1000 - 1.0
    j = (await client.get(url, headers=auth(ctx["token"]))).json()
    assert j["connection_state"] == "STALE", "停发 >10s 未触发兜底：%s" % j["connection_state"]

    # 4) 车端自己报 FAULTED：不能被云端的 LIVE 覆盖回去
    relay._last_state_at[ROBOT] = time.monotonic()
    await relay.handle_device_message(ROBOT, state_msg("FAULTED", dev_age=20))
    j = (await client.get(url, headers=auth(ctx["token"]))).json()
    assert j["connection_state"] == "FAULTED"
