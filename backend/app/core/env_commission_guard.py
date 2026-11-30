"""app/core/env_commission_guard.py — 身份续接/配置版本纯判定（P0-2 / P0-3）。

边界：本模块不连数据库、不发 MQTT、不渲染 HTTP。输入输出都是 dict（来自真实
F1 wire JSON 或 ORM 行转 dict），因此可以用完整文件体做离线回归。
调用方必须先完成：MQTT 认证、topic/body 身份一致、UID 绑定来源核对、DB 事务。
任何"仅日志后继续 apply"的做法都禁止：本模块返回 reject 时调用方必须 return False。
"""
from __future__ import annotations

import re

from app.core.env_config_hash import parse_upstream_hash

UID_RE = re.compile(r"^[0-9A-F]{24}$")
NONCE_RE = re.compile(r"^[0-9A-F]{16}$")

# 批准请求状态机：CREATED(落库待发布) -> PUBLISHED(在途) -> CONFIRMED(已回执)
# PUBLISH_FAILED / EXPIRED / REJECTED 为终态，不能作为在途匹配。
APPROVAL_CREATED = "CREATED"
APPROVAL_PUBLISHED = "PUBLISHED"
APPROVAL_CONFIRMED = "CONFIRMED"
APPROVAL_PUBLISH_FAILED = "PUBLISH_FAILED"
APPROVAL_EXPIRED = "EXPIRED"
# CREATED 也算在途：批准已落库，回执到达本身证明下行已送达设备；
# 发布失败会显式置 PUBLISH_FAILED 终态，不会被当作在途。
IN_FLIGHT_STATES = frozenset({APPROVAL_CREATED, APPROVAL_PUBLISHED})


def _decision(accept: bool, reason: str, *, new_state=None, write_history=False, stop=False):
    return {
        "accept": accept,
        "reason": reason,
        "new_state": new_state,
        "write_history": write_history,
        "stop": stop,  # True 表示必须立即 return，禁止继续 apply
    }


# ── 回执严格解析：缺/坏 result 一律拒绝，绝不默认成功 ──────────────────
def parse_commission_result(payload):
    if not isinstance(payload, dict):
        raise ValueError("回执不是 JSON 对象")
    device_id = payload.get("device_id")
    if not isinstance(device_id, str) or not device_id:
        raise ValueError("device_id 非法")
    nonce = payload.get("nonce")
    if not isinstance(nonce, str) or not NONCE_RE.fullmatch(nonce):
        raise ValueError("nonce 必须为 16 位大写十六进制")
    if "result" not in payload:
        raise ValueError("缺 result，禁止默认成功")
    result = payload["result"]
    if type(result) is not int:  # bool/字符串/浮点全部拒绝
        raise ValueError("result 必须为整数")
    boot = payload.get("boot_id")
    if type(boot) is not int:
        raise ValueError("boot_id 必须为整数")
    ready = payload.get("identity_ready")
    if type(ready) is not bool:
        raise ValueError("identity_ready 必须为布尔")
    return {
        "device_id": device_id,
        "nonce": nonce,
        "result": result,
        "boot_id": boot,
        "identity_ready": ready,
    }


def evaluate_commission_result(approval, receipt, *, uid_bound_to=None):
    """判定 env_commission_result 是否可生效。

    approval: dict(device_id, uid, nonce, floor, state, operator, ...)
    receipt : parse_commission_result() 的输出
    uid_bound_to: 该 UID 当前已绑定的 device_id；若不是本次设备，立即拒绝。
    """
    # 已绑定 UID 来自其他终端：立即拒绝并停止，不能只 warning 后继续 apply
    if uid_bound_to is not None and uid_bound_to != receipt["device_id"]:
        return _decision(False, "uid_bound_other_device", stop=True)
    if approval is None:
        return _decision(False, "no_inflight_approval", stop=True)
    # 重复回执：已确认批准按同 nonce/floor 幂等返回成功但不重复建 history
    if approval.get("state") == APPROVAL_CONFIRMED:
        return _decision(True, "duplicate_idempotent", new_state=None,
                         write_history=False)
    if approval.get("state") not in IN_FLIGHT_STATES:
        return _decision(False, "approval_not_inflight", stop=True)
    if str(approval.get("device_id")) != receipt["device_id"]:
        return _decision(False, "device_mismatch", stop=True)
    if str(approval.get("nonce")) != receipt["nonce"]:
        return _decision(False, "nonce_mismatch", stop=True)
    if str(approval.get("uid")) != str(receipt.get("uid", approval.get("uid", ""))):
        return _decision(False, "uid_mismatch", stop=True)
    if receipt["result"] not in (0, 1):
        return _decision(False, "result_rejected", stop=True)
    if receipt["identity_ready"] is not True:
        return _decision(False, "identity_not_ready", stop=True)
    floor = approval.get("floor")
    if type(floor) is not int or floor < 1:
        return _decision(False, "approval_floor_invalid", stop=True)
    if receipt["boot_id"] <= floor:
        return _decision(False, "boot_not_above_floor", stop=True)
    return _decision(True, "accepted", new_state=APPROVAL_CONFIRMED,
                     write_history=True)


def validate_commission_request(*, hello, approval, device_id, floor, operator):
    """管理员建立批准请求时的前置校验（部署侧，严格于旧 nonce-only 检查）。"""
    if not isinstance(hello, dict):
        raise ValueError("无 hello 记录")
    if hello.get("type") != "env_identity_hello" or hello.get("schema") != 1:
        raise ValueError("hello 类型/schema 非法")
    if hello.get("device_id") != device_id:
        raise ValueError("hello 终端不匹配")
    uid = hello.get("uid")
    if not isinstance(uid, str) or not UID_RE.fullmatch(uid):
        raise ValueError("hello UID 格式非法")
    if hello.get("identity_ready") is not False:
        raise ValueError("设备非待登记状态")
    if hello.get("nonce_ready") is not True:
        raise ValueError("nonce 未就绪，禁止建立批准请求")
    nonce = hello.get("nonce")
    if not isinstance(nonce, str) or not NONCE_RE.fullmatch(nonce):
        raise ValueError("hello nonce 格式非法（现场读取，不用历史值）")
    if type(floor) is not int or not (1 <= floor <= 0xFFFFFFFD):
        raise ValueError("min_boot_id 必须为 1..4294967293 整数，且须现场核定")
    if not isinstance(operator, str) or not operator:
        raise ValueError("操作者必填")
    if approval is not None and approval.get("nonce") == nonce and \
            approval.get("state") in (APPROVAL_CREATED, APPROVAL_PUBLISHED):
        return dict(idempotent=True, uid=uid, nonce=nonce)
    return dict(idempotent=False, uid=uid, nonce=nonce)


# ── P0-3：配置版本/回执决策 ──────────────────────────────────────────────
def next_config_version(cloud_max: int, reported_version: int) -> int:
    """新版本必须高于云端已分配与设备已核实版本；reported=2 -> 至少 3。"""
    for name, value in (("cloud_max", cloud_max), ("reported", reported_version)):
        if type(value) is not int or value < 0:
            raise ValueError(f"{name} 非法")
    return max(cloud_max, reported_version) + 1


def parse_config_up(payload, *, allow_legacy_string=False):
    """解析 env_config_status / env_config_result 的 version/hash。"""
    if not isinstance(payload, dict):
        raise ValueError("报文非对象")
    version = payload.get("version")
    if type(version) is not int or version < 0:
        raise ValueError("version 非法")
    h = parse_upstream_hash(payload.get("hash"),
                            allow_legacy_string=allow_legacy_string)
    return {"version": version, "hash": h, "hash_str": str(h)}


def classify_config_result(result, *, result_version, pending_version,
                           pending_hash_str=None, result_hash_str=None):
    """回执的 version/hash 表示当前生效配置，不是请求版本。

    返回 (release_action, reported_action)：
      release_action ∈ APPLY / REJECT_STALE / KEEP_PENDING / NONE
      旧版本被拒不能让该 release 永久 PENDING。
    """
    if type(result) is not int:
        raise ValueError("result 非法")
    if result in (1, 0):
        # 回执的 version/hash 是设备"当前生效"；生效=在途版本且指纹一致才 APPLY。
        # 不能与库里滞后的 reported_version 比对（同事务内 reported 尚未推进）。
        if pending_version is not None and pending_version == result_version \
                and result_hash_str is not None and result_hash_str == pending_hash_str:
            return "APPLY", "UPSERT"
        # 生效版本高于在途版本 -> 在途已过期，结案而不是卡 PENDING
        if pending_version is not None and result_version > pending_version:
            return "REJECT_STALE", "UPSERT"
        return "NONE", "UPSERT"
    if result in (-1, -2, -3):
        if pending_version is not None:
            return "REJECT_STALE", "UPSERT"
        return "NONE", "UPSERT"
    if result in (-4, -5):
        return "KEEP_PENDING", "UPSERT"
    return "NONE", "UPSERT"
