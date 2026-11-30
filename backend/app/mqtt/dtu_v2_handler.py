"""云端 v2 DTU 身份/遥测处理（生产候选，2026-11-24）。
独立文件，mqtt_service.py 只加 3 行调用，不动现有 v1 任何逻辑。
v2 协议：agri/dtu/{dtu_id}/up，dtu_id 固定物理身份；device_id 由云端批准下发。
"""
import json
import logging
from datetime import datetime, timezone

from sqlalchemy import text
from app.core.database import AsyncSessionLocal

logger = logging.getLogger(__name__)

# 建表幂等（原生 SQL，不依赖 ORM 模型文件，保护他人改动）
# asyncpg 不允许单条语句里放多条 DDL，拆成独立语句顺序执行
DDL_STATEMENTS = [
    """CREATE TABLE IF NOT EXISTS dtu_v2_binding (
    dtu_id          VARCHAR(64) PRIMARY KEY,
    uid             VARCHAR(24) NOT NULL,
    device_id       VARCHAR(100) UNIQUE,
    assignment_version INTEGER NOT NULL DEFAULT 0,
    state           VARCHAR(20) NOT NULL DEFAULT 'DISCOVERED',
    last_nonce      VARCHAR(32),
    operator        VARCHAR(100),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
)""",
    "CREATE INDEX IF NOT EXISTS ix_dtu_v2_device ON dtu_v2_binding(device_id)",
]

UID_RE = __import__("re").compile(r"^[0-9A-F]{24}$")
NONCE_RE = __import__("re").compile(r"^[0-9A-F]{16}$")


def matches_pending_hello(row, payload):
    """Confirm only an existing approval, using the same boot challenge and exact identity."""
    uid, state, code, version, nonce = row
    return (state == "ASSIGNMENT_PENDING" and bool(code)
            and payload.get("schema") == 2
            and payload.get("identity_ready") is True
            and payload.get("nonce_ready") is True
            and payload.get("uid") == uid
            and bool(nonce) and NONCE_RE.fullmatch(str(nonce)) is not None
            and payload.get("nonce") == nonce
            and payload.get("device_id") == code
            and type(payload.get("identity_version")) is int
            and payload["identity_version"] == version and version > 0)


DEVICE_RE = __import__("re").compile(r"^[A-Za-z0-9_-]{1,64}$")


_table_ready = False


async def ensure_table():
    """幂等建表：逐条执行，成功后进程内缓存，避免每条报文都跑 DDL。"""
    global _table_ready
    if _table_ready:
        return
    async with AsyncSessionLocal() as db:
        for stmt in DDL_STATEMENTS:
            await db.execute(text(stmt))
        await db.commit()
    _table_ready = True


async def handle_v2(topic: str, payload: dict, svc) -> bool:
    """入口：由 mqtt_service._dispatch_payload_one 在 topic 以 agri/dtu/ 开头时调用。
    svc = mqtt_service 实例（复用 _handle_device_telemetry 落库）。
    """
    parts = topic.split("/")
    if len(parts) < 4 or parts[0] != "agri" or parts[1] != "dtu":
        return False
    dtu_id = parts[2]
    if not __import__("re").fullmatch(r"[A-Za-z0-9_-]{1,64}", dtu_id):
        logger.warning("[DTU-V2] 非法 dtu_id topic: %s", topic)
        return False
    msg_type = payload.get("type", "")
    await ensure_table()

    if msg_type == "env_identity_hello_v2":
        return await _hello(dtu_id, payload)
    if msg_type == "env_identity_result_v2":
        return await _result(dtu_id, payload)
    if msg_type == "telemetry":
        return await _telemetry(dtu_id, payload, svc)
    logger.warning("[DTU-V2] 未识别消息类型 dtu=%s type=%s", dtu_id, msg_type)
    return False


async def _hello(dtu_id, payload):
    """首报只登记待审批，绝不自动绑定 device/棚区。"""
    uid = str(payload.get("uid") or "").strip().upper()
    nonce = str(payload.get("nonce") or "").strip().upper()
    if payload.get("schema") != 2 or not UID_RE.fullmatch(uid):
        logger.warning("[DTU-V2] hello 非法 schema/uid dtu=%s uid=%r", dtu_id, uid)
        return False
    now = datetime.now(timezone.utc)
    async with AsyncSessionLocal() as db:
        row = (await db.execute(text(
            "SELECT uid,state FROM dtu_v2_binding WHERE dtu_id=:d"), {"d": dtu_id})).first()
        if row and row[0] != uid:
            logger.warning("[DTU-V2] dtu_id 对应 UID 变更，拒绝 dtu=%s", dtu_id)
            return False
        if not row:
            await db.execute(text(
                "INSERT INTO dtu_v2_binding(dtu_id,uid,state,last_nonce,created_at,updated_at) "
                "VALUES(:d,:u,'DISCOVERED',:n,:t,:t)"),
                {"d": dtu_id, "u": uid, "n": nonce or None, "t": now})
        else:
            await db.execute(text(
                "UPDATE dtu_v2_binding SET last_nonce=:n,updated_at=:t WHERE dtu_id=:d"),
                {"n": nonce or None, "t": now, "d": dtu_id})
        await db.commit()
    logger.info("[DTU-V2] hello 已登记待审批 dtu=%s uid=%s", dtu_id, uid)
    return True


async def _result(dtu_id, payload):
    """回执：校验 dtu_id/uid/version/nonce 后标记 REGISTERED。"""
    uid = str(payload.get("uid") or "").strip().upper()
    nonce = str(payload.get("nonce") or "").strip().upper()
    ver = payload.get("assignment_version")
    result = str(payload.get("result") or "").lower()
    if payload.get("schema") != 2 or not UID_RE.fullmatch(uid) or type(ver) is not int or ver < 1 or not NONCE_RE.fullmatch(nonce):
        logger.warning("[DTU-V2] result 非法 dtu=%s", dtu_id)
        return False
    async with AsyncSessionLocal() as db:
        row = (await db.execute(text(
            "SELECT uid,device_id,assignment_version,last_nonce,state FROM dtu_v2_binding WHERE dtu_id=:d FOR UPDATE"),
            {"d": dtu_id})).first()
        if not row:
            logger.warning("[DTU-V2] result 无待审批记录 dtu=%s", dtu_id)
            return False
        if row[0] != uid or nonce != (row[3] or "") or payload.get("dtu_id") != dtu_id:
            logger.warning("[DTU-V2] result UID/nonce 不符 dtu=%s", dtu_id)
            return False
        if ver != row[2] or row[4] not in ("ASSIGNMENT_PENDING", "REGISTERED"):
            logger.warning("[DTU-V2] result 版本倒退 dtu=%s got=%s have=%s", dtu_id, ver, row[2])
            return False
        if row[4] == "REGISTERED":
            return result == "ok" and payload.get("device_id") == row[1]
        if result != "ok":
            await db.execute(text(
                "UPDATE dtu_v2_binding SET state='APPROVED',updated_at=now() WHERE dtu_id=:d"),
                {"d": dtu_id})
            await db.commit()
            return True
        if not row[1] or payload.get("device_id") != row[1]:
            logger.warning("[DTU-V2] result=ok 但无绑定 device_id dtu=%s", dtu_id)
            return False
        dev = (await db.execute(text("SELECT id FROM devices WHERE device_id=:c"),
                                {"c": row[1]})).first()
        if not dev:
            logger.warning("[DTU-V2] result 缺少业务台账，保持待确认 dtu=%s", dtu_id)
            return False
        await db.execute(text(
            "UPDATE dtu_v2_binding SET state='REGISTERED',assignment_version=:v,updated_at=now() "
            "WHERE dtu_id=:d"), {"v": ver, "d": dtu_id})
        await db.commit()
    logger.info("[DTU-V2] 身份已生效 dtu=%s device=%s ver=%s", dtu_id, row[1], ver)
    return True


async def _telemetry(dtu_id, payload, svc):
    """遥测：从绑定表取 device_id（不信任 payload 自报归属），复用 v1 落库逻辑。"""
    async with AsyncSessionLocal() as db:
        row = (await db.execute(text(
            "SELECT device_id,state FROM dtu_v2_binding WHERE dtu_id=:d"), {"d": dtu_id})).first()
    if not row or row[1] != "REGISTERED" or not row[0]:
        logger.warning("[DTU-V2] 未登记/未绑定 dtu 上报遥测，拒绝 dtu=%s state=%s", dtu_id, row[1] if row else "none")
        return False
    device_id = row[0]
    body_dev = str(payload.get("device_id") or "").strip()
    if body_dev and body_dev != device_id:
        logger.warning("[DTU-V2] 遥测 device_id 与绑定不符 dtu=%s body=%s bound=%s", dtu_id, body_dev, device_id)
        return False
    return await svc._handle_device_telemetry(device_id, payload)


async def assign_device(dtu_id, device_id, operator):
    """管理员审批：把 dtu_id 绑定到 device_code（本公司 JY002..006）。
    生成 assign 包由上层 API 调用；nonce 用该 dtu 最近 hello 的 nonce。
    """
    if not DEVICE_RE.fullmatch(device_id):
        raise ValueError("bad device_id")
    async with AsyncSessionLocal() as db:
        row = (await db.execute(text(
            "SELECT state,assignment_version,last_nonce,uid FROM dtu_v2_binding WHERE dtu_id=:d"),
            {"d": dtu_id})).first()
        if not row or row[0] not in ("DISCOVERED", "APPROVED"):
            raise ValueError("dtu not in assignable state")
        exist = (await db.execute(text(
            "SELECT dtu_id FROM dtu_v2_binding WHERE device_id=:d"), {"d": device_id})).first()
        if exist and exist[0] != dtu_id:
            raise ValueError("device_id occupied")
        ver = row[1] + 1
        await db.execute(text(
            "UPDATE dtu_v2_binding SET device_id=:dev,assignment_version=:v,state='ASSIGNMENT_PENDING',"
            "operator=:op,updated_at=now() WHERE dtu_id=:d"),
            {"dev": device_id, "v": ver, "op": operator, "d": dtu_id})
        await db.commit()
        nonce = row[2]
        uid = row[3]
    return {"type": "env_identity_assign_v2", "schema": 2, "dtu_id": dtu_id,
            "uid": uid, "target_device_id": device_id, "nonce": nonce,
            "assignment_version": ver, "assignment_id": f"asg-{dtu_id}-{ver}"}
