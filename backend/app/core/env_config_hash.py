"""app/core/env_config_hash.py — jy.env.config/1.0 配置指纹 FNV-1a32（2026-11-17）

算法：10 个 uint32 字段按小端顺序逐字节喂入 FNV-1a 32 位。
字段顺序：version, schema, box_protocol, box_address, box_ms,
           soil_protocol, soil_address, soil_ms, upload_ms, reserved(=0)
C/Python/后端三端必须位相同；示例配置 hash 必须等于 2254179136。
"""
from __future__ import annotations

FNV_OFFSET = 2166136261
FNV_PRIME = 16777619
MASK32 = 0xFFFFFFFF

_CONFIG_FIELDS = (
    "version", "schema", "box_protocol", "box_address", "box_ms",
    "soil_protocol", "soil_address", "soil_ms", "upload_ms", "reserved",
)


def fnv1a_32_uint32_le(values) -> int:
    h = FNV_OFFSET
    for v in values:
        v = int(v) & MASK32
        for i in range(4):
            byte = (v >> (8 * i)) & 0xFF
            h ^= byte
            h = (h * FNV_PRIME) & MASK32
    return h


def config_hash(config: dict) -> int:
    vals = [int(config.get(name, 0)) & MASK32 for name in _CONFIG_FIELDS]
    return fnv1a_32_uint32_le(vals)


def config_hash_str(config: dict) -> str:
    return str(config_hash(config))


# ── 上行 hash 严格解析（P0-1）────────────────────────────────────────────
# F1 固件 snprintf 发的是 JSON uint32 数字；云端历史 schema 写成 hash:str，
# 导致真实报文被 Pydantic 拒绝。这里提供唯一的、可单测的解析入口：
#   * 默认只接受 int（且排除 bool，因为 bool 是 int 子类）且 0 <= v <= 0xFFFFFFFF；
#   * 旧字符串兼容必须显式 allow_legacy_string=True，且只允许规范十进制（无符号、
#     无前导 +、无空白、无 0x、值在 uint32 范围内）；
#   * 一律拒绝 bool / float / 负数 / 溢出 / NaN / 其他类型。
UINT32_MAX = MASK32


def parse_upstream_hash(value, *, allow_legacy_string: bool = False) -> int:
    """把设备上行 hash 解析为 uint32 int；非法输入抛 ValueError。"""
    if isinstance(value, bool):
        raise ValueError("hash 不接受 bool")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and allow_legacy_string:
        # 只允许规范十进制字符串，禁止 str(anything) 掩盖非法类型。
        if not value or not value.isascii() or not value.isdigit():
            raise ValueError("hash 字符串必须为规范十进制")
        if value != str(int(value)):  # 拒绝前导零/空白/符号
            raise ValueError("hash 字符串含前导零或非法字符")
        parsed = int(value)
    else:
        raise ValueError("hash 类型非法（仅接受 uint32 int，字符串需显式兼容）")
    if parsed < 0 or parsed > UINT32_MAX:
        raise ValueError("hash 超出 uint32 范围")
    return parsed


if __name__ == "__main__":  # 向量自验
    example = {
        "version": 1, "schema": 1, "box_protocol": 1, "box_address": 8, "box_ms": 5000,
        "soil_protocol": 2, "soil_address": 18, "soil_ms": 30000, "upload_ms": 60000,
        "reserved": 0,
    }
    got = config_hash(example)
    expect = 2254179136
    print(f"example hash = {got} (expect {expect}) {'OK' if got == expect else 'MISMATCH'}")
    assert got == expect, f"hash 向量不一致: {got} != {expect}"
