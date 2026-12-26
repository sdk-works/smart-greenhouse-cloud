"""telemetry_time.py — 遥测时间元数据契约适配（jy.telemetry.time/1.0）。

2026-12-24 阶段D：将前轮 P2 的主机侧契约（snapshot/previous/contracts/
telemetry_time_contract.py）最小化适配到真实 mqtt_service 遥测入库路径。

规则（与契约一致）：
  * received_at 永远由接收方生成，绝不信任 payload，也绝不被估算覆盖；
  * time_quality==1 且存在合法正整数 UTC 时才写 sampled_at；
    time_quality==0 时 sampled_at 一律 NULL，绝不绘成 1970 或接收时间；
  * 服务端估算只能作为独立对象（basis 明确），永不写进 sampled_at；
  * time_quality 只接受 int 0/1（G6）；quality=1 但 UTC 非法 → 拒绝（G5），
    不回退为当前时间；
  * msg_id 必须等于 "{device_id}/{boot_id}/{seq}"（G7），不满足即坏帧拒绝；
  * 旧协议帧（缺 boot_id/seq/uptime_ms 任一键）走 legacy 宽容路径，
    保持现有行为不变（time_quality 宽松、sampled_at 可解析则用）。

与契约的差异（如实登记）：
  * 本适配只校验时间元数据，不接管通道校验——真实设备存在契约 8 通道之外的
    通道（soil_nitrogen/phosphorus/potassium/ph），接管会拒绝真实帧；
    通道白名单校验列入 blocked_missing_input（真实固件字段清单未提供）。
  * semantic_digest 覆盖时间元数据 + 全部 data 通道（契约 digest 只含 8 通道）。
  * device_receipts.digest 保持 data-only 摘要不变，避免生产存量收据与
    新摘要语义不一致导致旧帧补传被误判"同号异内容"（G4 采用新增列方案）。
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone

CONTRACT_ID = "jy.telemetry.time/1.0"
U32_MOD = 1 << 32
U64_MAX = (1 << 64) - 1

DEVICE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
FORBIDDEN_KEYS = frozenset({
    "command", "cmd", "control", "motion", "actuate", "relay", "teleop",
    "firmware", "write_flash",
})
TIME_META_KEYS = frozenset({
    "type", "schema_version", "device_id", "msg_id", "boot_id", "seq",
    "sampled_at", "time_quality", "uptime_ms",
})


class ValidationError(ValueError):
    """结构化坏帧拒绝，code 用于日志与测试断言。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def is_int(value) -> bool:
    return type(value) is int


def _u32(value, name, *, allow_zero=True):
    if not is_int(value):
        raise ValidationError("bad_type", f"{name} must be an integer")
    if value < 0 or value > U32_MOD - 1:
        raise ValidationError("out_of_range", f"{name} out of uint32 range")
    if not allow_zero and value == 0:
        raise ValidationError("out_of_range", f"{name} must be >= 1")
    return value


def _u64(value, name):
    if not is_int(value):
        raise ValidationError("bad_type", f"{name} must be an integer")
    if value < 0 or value > U64_MAX:
        raise ValidationError("out_of_range", f"{name} out of uint64 range")
    return value


def canonical_digest(fields: dict) -> str:
    blob = json.dumps(fields, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def is_legacy_frame(payload: dict) -> bool:
    """旧协议判定：缺 boot_id/seq/uptime_ms 任一键。"""
    return not ({"boot_id", "seq", "uptime_ms"} <= set(payload))


def normalize_time_metadata(payload, topic_device_id=None) -> dict:
    """校验并归一化时间元数据。

    返回 dict：
      mode: 'v1'（契约帧）| 'legacy'（旧协议帧）
      device_id, msg_id, boot_id, sample_seq, sample_mono_ms,
      time_quality, sampled_at(datetime|None), utc_epoch(int|None),
      sample_time_source: 'device_utc' | 'unknown' | 'legacy',
      semantic_digest
    legacy 模式仅做最小整理，不做契约级拒绝。
    """
    if not isinstance(payload, dict):
        raise ValidationError("bad_frame", "telemetry frame must be an object")
    forbidden = FORBIDDEN_KEYS & set(payload)
    if forbidden:
        raise ValidationError("forbidden_field", f"forbidden fields: {sorted(forbidden)}")
    if payload.get("type") != "telemetry":
        raise ValidationError("bad_type", "type must be telemetry")

    device_id = payload.get("device_id")
    if not isinstance(device_id, str) or not DEVICE_RE.fullmatch(device_id):
        raise ValidationError("bad_device_id", "invalid device_id")
    if topic_device_id is not None and topic_device_id != device_id:
        raise ValidationError("device_mismatch", "topic device_id != body device_id")

    if is_legacy_frame(payload):
        # 旧协议：不引入新拒绝规则，保持现网行为（G：旧协议兼容）。
        tq_raw = payload.get("time_quality", 0)
        try:
            time_quality = int(tq_raw or 0)
        except (TypeError, ValueError):
            time_quality = 0
        sampled_at = None
        if time_quality and payload.get("sampled_at"):
            raw = payload.get("sampled_at")
            if isinstance(raw, (int, float)) and raw > 0:
                sampled_at = datetime.fromtimestamp(raw, tz=timezone.utc)
        return {
            "mode": "legacy", "device_id": device_id,
            "msg_id": payload.get("msg_id"), "boot_id": None, "sample_seq": None,
            "sample_mono_ms": None, "time_quality": time_quality,
            "sampled_at": sampled_at, "utc_epoch": None,
            "sample_time_source": "legacy",
            "semantic_digest": canonical_digest(
                {"device_id": device_id, "data": payload.get("data", {}),
                 "time_quality": time_quality}),
        }

    msg_id = payload.get("msg_id")
    if not isinstance(msg_id, str) or not (1 <= len(msg_id) <= 100):
        raise ValidationError("bad_msg_id", "msg_id required (1..100 chars)")
    boot_id = _u32(payload.get("boot_id"), "boot_id", allow_zero=False)
    sample_seq = _u32(payload.get("seq"), "seq")
    mono = _u64(payload.get("uptime_ms"), "uptime_ms")

    time_quality = payload.get("time_quality")
    if not is_int(time_quality) or time_quality not in (0, 1):
        raise ValidationError("bad_time_quality", "time_quality must be 0 or 1")

    expected_msg_id = f"{device_id}/{boot_id}/{sample_seq}"
    if msg_id != expected_msg_id:
        raise ValidationError(
            "msg_id_mismatch", f"msg_id must be {expected_msg_id!r}")

    utc_raw = payload.get("sampled_at")
    utc_epoch = None
    sampled_at = None
    if time_quality == 1:
        if not is_int(utc_raw) or utc_raw <= 0 or utc_raw > U32_MOD - 1:
            # G5：拒绝非法可信 UTC，绝不回退为当前时间。
            raise ValidationError(
                "missing_trusted_utc",
                "time_quality=1 requires a positive uint32 UTC epoch")
        sampled_at = datetime.fromtimestamp(utc_raw, tz=timezone.utc)
        utc_epoch = utc_raw
    # quality=0：sampled_at 即使非 0 也忽略，绝不提升为采样时间。

    semantic = {
        "contract": CONTRACT_ID,
        "device_id": device_id, "boot_id": boot_id, "sample_seq": sample_seq,
        "sample_mono_ms": mono, "utc_epoch": utc_epoch,
        "time_quality": time_quality, "data": payload.get("data", {}),
    }
    return {
        "mode": "v1", "device_id": device_id, "msg_id": msg_id,
        "boot_id": boot_id, "sample_seq": sample_seq, "sample_mono_ms": mono,
        "time_quality": time_quality, "sampled_at": sampled_at,
        "utc_epoch": utc_epoch,
        "sample_time_source": "device_utc" if time_quality == 1 else "unknown",
        "semantic_digest": canonical_digest(semantic),
    }


# ---- 32 位序号环辅助（与契约一致，供查询排序使用） ----

def seq_delta(a: int, b: int) -> int:
    return ((a - b + (1 << 31)) % U32_MOD) - (1 << 31)


def seq_before(a: int, b: int) -> bool:
    d = seq_delta(b, a)
    return 0 < d < (1 << 31)


def ring_order(seq_values) -> list:
    uniq = sorted(set(seq_values))
    if len(uniq) <= 1:
        return uniq
    best_gap = -1
    start_idx = 0
    for i, cur in enumerate(uniq):
        nxt = uniq[(i + 1) % len(uniq)]
        gap = (nxt - cur) % U32_MOD
        if gap > best_gap:
            best_gap = gap
            start_idx = (i + 1) % len(uniq)
    return uniq[start_idx:] + uniq[:start_idx]
