"""app/schemas/env_config.py — 环境采集配置闭环 API Schema（2026-11-17）

契约：jy.env.config/1.0，下行恰好 11 字段，完整快照，不嵌套，无未知字段。
"""
from __future__ import annotations

from typing import Optional, List
from pydantic import BaseModel, ConfigDict, Field, AliasChoices, field_validator, model_validator
from datetime import datetime

from app.core.env_config_hash import parse_upstream_hash


def _upstream_hash_validator(cls, v, info):
    """上行 hash：默认只收 uint32 JSON 数字；显式 context 才兼容旧十进制字符串。"""
    allow_legacy = bool((info.context or {}).get("allow_hash_string"))
    return str(parse_upstream_hash(v, allow_legacy_string=allow_legacy))


def _strict_uint_validator(cls, v):
    """上行整数：拒绝 bool / 浮点 / 字符串 coercion，避免 0/1 被偷换。"""
    if type(v) is not int:
        raise ValueError("字段必须是 JSON 整数（不接受 bool/浮点/字符串）")
    return v


# ---------- 契约常量（与固件 jy.env.config/1.0 严格同步） ----------
ENV_CONFIG_TYPE = "env_config"
ENV_CONFIG_SCHEMA = 1
MAX_PAYLOAD_BYTES = 320
BOX_PROTOCOLS = {1}
SOIL_PROTOCOLS = {2, 3, 4}  # 2=诊断模板(无工程量) 3=仁科V3-A 4=仁科V3-B
ADDRESS_MIN, ADDRESS_MAX = 1, 247
VERSION_MIN, VERSION_MAX = 1, 4294967294
BOX_MS_MIN, BOX_MS_MAX = 1000, 3_600_000
SOIL_MS_MIN, SOIL_MS_MAX = 1000, 3_600_000
UPLOAD_MS_MIN, UPLOAD_MS_MAX = 5000, 86_400_000


class EnvConfigBase(BaseModel):
    schema_: int = Field(
        ENV_CONFIG_SCHEMA, ge=1, le=1,
        validation_alias=AliasChoices("schema", "schema_"),
        serialization_alias="schema",
    )
    model_config = ConfigDict(populate_by_name=True)
    box_protocol: int = Field(1, ge=1, le=255)
    box_address: int = Field(..., ge=ADDRESS_MIN, le=ADDRESS_MAX)
    box_ms: int = Field(..., ge=BOX_MS_MIN, le=BOX_MS_MAX)
    soil_protocol: int = Field(2, ge=1, le=255)
    soil_address: int = Field(..., ge=ADDRESS_MIN, le=ADDRESS_MAX)
    soil_ms: int = Field(..., ge=SOIL_MS_MIN, le=SOIL_MS_MAX)
    upload_ms: int = Field(..., ge=UPLOAD_MS_MIN, le=UPLOAD_MS_MAX)

    @field_validator("box_protocol", "soil_protocol")
    @classmethod
    def _protocols(cls, v, info):
        if info.field_name == "box_protocol" and v != 1:
            raise ValueError("box_protocol 当前固件仅支持 1")
        if info.field_name == "soil_protocol" and v not in (2, 3, 4):
            raise ValueError("soil_protocol 仅支持 2(诊断)/3(仁科V3-A)/4(仁科V3-B)")
        return v

    @field_validator("box_address", "soil_address")
    @classmethod
    def _addr_485(cls, v):
        if not (ADDRESS_MIN <= v <= ADDRESS_MAX):
            raise ValueError(f"485地址必须在 {ADDRESS_MIN}..{ADDRESS_MAX}")
        return v

    @model_validator(mode="after")
    def _check_addresses_and_periods(self):
        if self.box_address == self.soil_address:
            raise ValueError("百叶箱与土壤 485 地址不能相同")
        if self.upload_ms < max(self.box_ms, self.soil_ms):
            raise ValueError("上传周期必须 >= 两组采集周期")
        return self


class EnvConfigReleaseCreate(EnvConfigBase):
    """管理员发布配置请求：device_id + version；版本由服务端单调分配，客户端指定时必须大于当前最大。"""
    device_id: str = Field(..., min_length=1, max_length=100)
    version: Optional[int] = Field(None, ge=VERSION_MIN, le=VERSION_MAX)
    operator: Optional[str] = Field(None, max_length=100)
    note: Optional[str] = Field(None, max_length=500)


class EnvConfigReleaseOut(EnvConfigBase):
    id: str
    device_id: str
    version: int
    hash: str
    status: str
    applied_version: Optional[int] = None
    applied_hash: Optional[str] = None
    failure_reason: Optional[str] = None
    operator: Optional[str] = None
    created_at: datetime
    applied_at: Optional[datetime] = None
    retry_count: int = 0
    last_sent_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class EnvConfigAuditOut(BaseModel):
    id: str
    device_id: str
    version: int
    action: str
    operator: Optional[str]
    old_version: Optional[int]
    old_hash: Optional[str]
    new_version: Optional[int]
    new_hash: Optional[str]
    note: Optional[str]
    created_at: datetime

    model_config = {"from_attributes": True}


class DeviceConfigStatusOut(BaseModel):
    """前端“配置实际版本/待生效状态”快照，用于工作台右侧。"""
    device_id: str
    device_name: Optional[str]
    greenhouse_name: Optional[str]
    applied_version: Optional[int]
    applied_hash: Optional[str]
    pending_version: Optional[int]
    pending_hash: Optional[str]
    pending_status: Optional[str]
    reported_version: Optional[int] = None
    reported_hash: Optional[str] = None
    reported_at: Optional[datetime] = None
    last_reported_at: Optional[datetime]
    failure_reason: Optional[str]

    model_config = {"from_attributes": True}


class IdentityRegister(BaseModel):
    """换板登记：仅管理员；新UID首次上报只进待登记队列，不自动顶替旧板。"""
    device_id: str = Field(..., min_length=1, max_length=100)
    uid: str = Field(..., min_length=24, max_length=24)
    firmware: Optional[str] = None
    boot_id: int = Field(0, ge=0)
    operator: str = Field(..., min_length=1, max_length=100)
    reason: str = Field(..., min_length=1, max_length=500)


class IdentityOut(BaseModel):
    id: str
    uid: str
    firmware: Optional[str]
    boot_id: int
    state: str
    bound_device_id: Optional[str]
    previous_uid: Optional[str]
    replaced_at: Optional[datetime]
    operator: Optional[str]
    reason: Optional[str]
    last_nonce: Optional[str]
    last_hello_at: Optional[datetime]
    identity_ready: Optional[bool]
    created_at: datetime

    model_config = {"from_attributes": True}


# ---------- 设备上行回执（MQTT 体，非 HTTP，此处仅作文档与验收向量） ----------
class CommissionRequest(BaseModel):
    """换板/身份续接下发：仅管理员；nonce 必须与最近一次 hello 一致。"""
    device_id: str = Field(..., min_length=1, max_length=100)
    uid: str = Field(..., min_length=24, max_length=24)
    nonce: str = Field(..., min_length=16, max_length=16)
    min_boot_id: int = Field(..., ge=1, le=4294967293)
    operator: str = Field(..., min_length=1, max_length=100)
    reason: str = Field(..., min_length=1, max_length=500)


class EnvConfigStatusUp(BaseModel):
    """固件上电与每60秒上报：UID/firmware/boot_id/version/hash/schema"""
    type: str = "env_config_status"
    device_id: str
    uid: str
    firmware: str
    boot_id: int
    version: int
    hash: str
    schema_: int = Field(..., validation_alias=AliasChoices("schema", "schema_"))

    _hash = field_validator("hash", mode="before")(_upstream_hash_validator)
    _ints = field_validator("version", "boot_id", mode="before")(_strict_uint_validator)


class EnvConfigResultUp(BaseModel):
    """固件回执：version/hash 表示当前实际生效配置，非“我刚请求的版本”"""
    type: str = "env_config_result"
    device_id: str
    version: int
    hash: str
    result: int  # 1新生效 0重复免写 -1参数 -2旧版本 -3同版本冲突 -4持久化失败 -5身份不匹配

    _hash = field_validator("hash", mode="before")(_upstream_hash_validator)
    _ints = field_validator("version", "result", mode="before")(_strict_uint_validator)
