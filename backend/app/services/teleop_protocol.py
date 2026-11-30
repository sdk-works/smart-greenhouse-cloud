"""teleop_protocol.py — 契约 jy.robot.teleop/1.0 的消息解析与校验（纯函数层）。

为什么单独一层：契约 §3 要求拒绝 NaN/Infinity、重复 JSON 键、布尔 seq、未知控制字段、
超长消息。这些判断必须集中一处，HTTP/WS/测试三处共用，避免各写一套导致"测试过了线上漏"。
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, Optional, Tuple

SCHEMA = "jy.robot.teleop/1.0"
PROTOCOL_HASH = "55d850aa817163346177f5c7dbdd14c8c99c76b1208a1379bffff67203be2689"
PROFILE_ID = "slow_v1"

ACTIONS = ("forward", "reverse", "left", "right", "stop")
MOTION_ACTIONS = ("forward", "reverse", "left", "right")

LEASE_VALID_MS = 5000
LEASE_RENEW_MS = 1000
MAX_CONTINUOUS_MOTION_MS = 5000
COMMAND_WATCHDOG_MS = 200
FEEDBACK_TIMEOUT_MS = 300
# 云端对 state 帧本身到达间隔的兜底阈值。
# 契约不规定 state 频率（引擎空闲 1Hz 合法），所以不能拿它判 STALE；
# 只防"WS 挂着但车端彻底死了"这种极端情况，阈值放宽到 10s。
STATE_WATCHDOG_MS = 10_000
OPERATOR_STATE_STALE_MS = 500
CLOUD_OFFLINE_MS = 1000
CHALLENGE_VALID_MS = 300
STOP_CONFIRM_TIMEOUT_MS = 2000
WS_TICKET_VALID_MS = 30000
WS_AUTH_TIMEOUT_MS = 3000
TOKEN_RECHECK_MAX_MS = 5000
MAX_CONTROL_BYTES = 2048
MAX_STATE_BYTES = 16384
SEQ_MAX = 2147483647
UPTIME_MAX = 9007199254740991

TERMINAL_STATES = ("RELEASED", "REVOKED", "FAULTED")

# 各类型消息允许的顶层字段（白名单）。契约 §3：未知控制字段必须拒绝，不能静默忽略。
_FIELDS_COMMON = ("schema", "robot_id", "boot_id", "session_id", "lease_id", "type")

FIELDS = {
    "hello": _FIELDS_COMMON + (
        "protocol_hash", "mapping_hash", "profile_id", "capabilities", "robot_uptime_ms"),
    "challenge": _FIELDS_COMMON + (
        "challenge_id", "challenge_seq", "issued_robot_ms", "expires_robot_ms"),
    "state": _FIELDS_COMMON + (
        "state_seq", "robot_uptime_ms", "session_state", "connection_state",
        "chassis_control_mode", "nav_paused", "capabilities", "profile_id",
        "mapping_hash", "protocol_hash", "feedback_age_ms", "velocity", "steering_rad",
        "battery_percent", "fault_codes", "zero_homed", "source_quality", "stop_state",
        "last_received_seq", "last_accepted_seq", "last_serial_written_seq",
        "last_applied_seq", "deny_reasons"),
    "motion": _FIELDS_COMMON + (
        "command_id", "seq", "action", "profile_id", "mapping_hash",
        "challenge_id", "expires_robot_ms", "deadman"),
    "stop": _FIELDS_COMMON + ("command_id", "seq", "reason"),
    # 车端扩展帧（不在契约 v1 正表里）：档位切换。不带 seq，不参与运动排序闸。
    "set_speed": _FIELDS_COMMON + ("command_id", "level"),
    "command_ack": _FIELDS_COMMON + (
        "command_id", "seq", "phase", "code", "robot_uptime_ms"),
    "lease_grant": _FIELDS_COMMON + (
        "operator_id", "profile_id", "protocol_hash", "mapping_hash", "lease_valid_for_ms"),
    "lease_ready": _FIELDS_COMMON + ("session_state", "robot_uptime_ms"),
    "lease_rejected": _FIELDS_COMMON + ("code",),
    "lease_renew": _FIELDS_COMMON + ("renew_seq", "lease_valid_for_ms"),
    "lease_revoke": _FIELDS_COMMON + ("reason",),
    "lease_revoked": _FIELDS_COMMON + ("reason",),
    "auth": ("schema", "type", "ticket"),
}

ACK_PHASES = ("ACCEPTED", "REJECTED", "SERIAL_WRITTEN", "STOP_REQUESTED", "STOP_CONFIRMED",
              "SPEED_SET")

# 契约 §8 错误码
ERR = {
    "UNAUTHENTICATED": 401, "FORBIDDEN": 403, "ROBOT_NOT_FOUND": 404,
    "DEVICE_OFFLINE": 409, "CONTROL_BUSY": 409, "SESSION_NOT_READY": 409,
    "SESSION_REVOKED": 409, "LEASE_EXPIRED": 409, "BOOT_MISMATCH": 409,
    "CONTRACT_MISMATCH": 409, "MAPPING_MISMATCH": 409, "IDEMPOTENCY_CONFLICT": 409,
    "ACTION_UNSUPPORTED": 422, "BAD_MESSAGE": 422, "TOO_LONG": 413,
    "OLD_SEQUENCE": 409, "COMMAND_EXPIRED": 409, "CHALLENGE_INVALID": 409,
    "DEADMAN_REQUIRED": 422, "FEEDBACK_STALE": 409, "LOCAL_OVERRIDE": 409,
    "SAFETY_BLOCKED": 409, "STOP_UNCONFIRMED": 409, "INTERNAL_ERROR": 500,
    # 两侧构建号不一致：不属于协议/映射不匹配，单独一个码，现场一眼能分清
    # "契约没对齐"还是"文件没换全"。
    "BUILD_MISMATCH": 409,
}


class TeleopError(Exception):
    """协议/业务拒绝。code 取 ERR 的键；detail 形状按契约附录 A：{code, message, request_id}。"""

    def __init__(self, code: str, message: str = "", request_id: Optional[str] = None):
        self.code = code
        self.message = message or code
        self.request_id = request_id
        super().__init__(f"{code}: {self.message}")

    @property
    def http_status(self) -> int:
        return ERR.get(self.code, 400)

    def detail(self) -> Dict[str, Any]:
        return {"code": self.code, "message": self.message, "request_id": self.request_id}


def _no_duplicate_keys(pairs):
    seen = set()
    for k, _ in pairs:
        if k in seen:
            raise TeleopError("BAD_MESSAGE", f"duplicate json key: {k}")
        seen.add(k)
    return dict(pairs)


def _reject_constant(name):
    raise TeleopError("BAD_MESSAGE", f"invalid json constant: {name}")


def parse(raw: str | bytes, max_bytes: int = MAX_CONTROL_BYTES) -> Dict[str, Any]:
    """严格解析：超长、重复键、NaN/Infinity、非对象一律拒绝（契约 §3、§8）。"""
    if isinstance(raw, bytes):
        size = len(raw)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise TeleopError("BAD_MESSAGE", "not utf-8")
    else:
        text = raw
        size = len(raw.encode("utf-8"))
    if size > max_bytes:
        raise TeleopError("TOO_LONG", f"{size} > {max_bytes}")
    try:
        value = json.loads(text, object_pairs_hook=_no_duplicate_keys,
                           parse_constant=_reject_constant)
    except TeleopError:
        raise
    except Exception as exc:
        raise TeleopError("BAD_MESSAGE", f"invalid json: {exc}")
    if not isinstance(value, dict):
        raise TeleopError("BAD_MESSAGE", "message must be a json object")
    return value


def _is_int(value: Any) -> bool:
    """bool 是 int 子类，必须排除（契约 §3 明确不接受 bool）。"""
    return isinstance(value, int) and not isinstance(value, bool)


def check_int(msg: Dict[str, Any], field: str, lo: int, hi: int, required: bool = True):
    if field not in msg or msg[field] is None:
        if required:
            raise TeleopError("BAD_MESSAGE", f"missing {field}")
        return None
    value = msg[field]
    if not _is_int(value):
        raise TeleopError("BAD_MESSAGE", f"{field} must be integer")
    if value < lo or value > hi:
        raise TeleopError("BAD_MESSAGE", f"{field} out of range [{lo},{hi}]")
    return value


def check_str(msg: Dict[str, Any], field: str, max_len: int, required: bool = True) -> Optional[str]:
    if field not in msg or msg[field] is None:
        if required:
            raise TeleopError("BAD_MESSAGE", f"missing {field}")
        return None
    value = msg[field]
    if not isinstance(value, str):
        raise TeleopError("BAD_MESSAGE", f"{field} must be string")
    if len(value) > max_len:
        raise TeleopError("TOO_LONG", f"{field} too long")
    return value


def validate_envelope(msg: Dict[str, Any], expected_type: Optional[str] = None) -> str:
    """校验 schema/type/robot_id/白名单字段，返回 type。"""
    if msg.get("schema") != SCHEMA:
        raise TeleopError("CONTRACT_MISMATCH", f"schema must be {SCHEMA}")
    mtype = msg.get("type")
    if not isinstance(mtype, str) or mtype not in FIELDS:
        raise TeleopError("BAD_MESSAGE", f"unknown type {mtype!r}")
    if expected_type and mtype != expected_type:
        raise TeleopError("BAD_MESSAGE", f"expected type {expected_type}, got {mtype}")
    allowed = set(FIELDS[mtype])
    unknown = set(msg) - allowed
    if unknown and mtype not in ("hello", "state", "capabilities"):
        raise TeleopError("BAD_MESSAGE", f"unknown fields: {sorted(unknown)}")
    robot_id = check_str(msg, "robot_id", 64, required=(mtype != "auth"))
    if robot_id is not None and not _robot_id_ok(robot_id):
        raise TeleopError("BAD_MESSAGE", "robot_id charset [A-Za-z0-9_-]")
    return mtype


def _robot_id_ok(robot_id: str) -> bool:
    return all(c.isalnum() or c in "-_" for c in robot_id) and 1 <= len(robot_id) <= 64


def validate_hello(msg: Dict[str, Any]) -> Dict[str, Any]:
    validate_envelope(msg, "hello")
    boot_id = check_str(msg, "boot_id", 36)
    protocol_hash = check_str(msg, "protocol_hash", 64)
    if protocol_hash != PROTOCOL_HASH:
        raise TeleopError("CONTRACT_MISMATCH", "protocol_hash mismatch")
    profile_id = check_str(msg, "profile_id", 32)
    if profile_id != PROFILE_ID:
        raise TeleopError("CONTRACT_MISMATCH", f"unsupported profile {profile_id}")
    mapping_hash = check_str(msg, "mapping_hash", 64)
    check_int(msg, "robot_uptime_ms", 0, UPTIME_MAX)
    caps = msg.get("capabilities")
    if not isinstance(caps, dict):
        raise TeleopError("BAD_MESSAGE", "capabilities must be object")
    return {"boot_id": boot_id, "protocol_hash": protocol_hash,
            "mapping_hash": mapping_hash, "profile_id": profile_id, "capabilities": caps}


def validate_motion(msg: Dict[str, Any]) -> Dict[str, Any]:
    """motion 校验。注意：挑战有效性由车端判定，云端只做形状与身份校验。"""
    validate_envelope(msg, "motion")
    action = check_str(msg, "action", 16)
    if action not in ACTIONS:
        raise TeleopError("BAD_MESSAGE", f"unknown action {action}")
    if action not in MOTION_ACTIONS:
        raise TeleopError("BAD_MESSAGE", "motion 不接受 stop，stop 必须走独立 stop 消息")
    if msg.get("deadman") is not True:
        raise TeleopError("DEADMAN_REQUIRED", "non-stop action requires deadman=true")
    profile_id = check_str(msg, "profile_id", 32)
    if profile_id != PROFILE_ID:
        raise TeleopError("CONTRACT_MISMATCH", f"unsupported profile {profile_id}")
    return {
        "action": action,
        "command_id": check_str(msg, "command_id", 36),
        "seq": check_int(msg, "seq", 1, SEQ_MAX),
        "challenge_id": check_str(msg, "challenge_id", 36),
        "expires_robot_ms": check_int(msg, "expires_robot_ms", 0, UPTIME_MAX),
        "mapping_hash": check_str(msg, "mapping_hash", 64),
        "profile_id": profile_id,
    }


def validate_stop(msg: Dict[str, Any]) -> Dict[str, Any]:
    validate_envelope(msg, "stop")
    if msg.get("deadman") is not None and msg.get("deadman") is not False:
        raise TeleopError("BAD_MESSAGE", "stop requires deadman=false")
    return {
        "command_id": check_str(msg, "command_id", 36),
        "seq": check_int(msg, "seq", 1, SEQ_MAX),
        "reason": check_str(msg, "reason", 120, required=False) or "operator_stop",
    }


def validate_set_speed(msg: Dict[str, Any]) -> Dict[str, Any]:
    """速度档位切换（车端扩展帧）。

    刻意不带 seq、challenge_id：
      * seq 是运动帧的排序闸，档位帧占号会让后续 motion 被判 OLD_SEQUENCE；
      * challenge 是"这条动作现在还准不准"的时效凭证，档位不是动作，没有时效性。
    真正切不切得动由车端判定——云端只做形状与身份校验，与 motion 的分工一致。
    """
    validate_envelope(msg, "set_speed")
    # 上限 9 只是形状防护，不是档数。权威在车端 guardian.SPEED_LEVELS：
    # 车端加第 4 档时云端不该跟着发版，越界档位由车端回 SPEED_LEVEL_INVALID。
    level = check_int(msg, "level", 1, 9)
    return {"command_id": check_str(msg, "command_id", 36), "level": level}


def payload_hash(payload: Any) -> str:
    """幂等键的内容指纹：按键排序后序列化，浮点/顺序差异不影响。"""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def reject_ack(msg: Dict[str, Any], code: str, robot_uptime_ms: Optional[int] = None) -> Dict[str, Any]:
    """构造拒绝 ACK（契约 §8：运动流错误用 REJECTED+code，不用 HTTP 状态代替）。"""
    ack = {
        "schema": SCHEMA, "type": "command_ack", "robot_id": msg.get("robot_id"),
        "boot_id": msg.get("boot_id"), "session_id": msg.get("session_id"),
        "lease_id": msg.get("lease_id"), "command_id": msg.get("command_id"),
        "seq": msg.get("seq") if _is_int(msg.get("seq")) else None,
        "phase": "REJECTED", "code": code,
        "robot_uptime_ms": robot_uptime_ms,
    }
    return ack
