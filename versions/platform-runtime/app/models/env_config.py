"""app/models/env_config.py — 环境采集配置闭环与身份台账模型（2026-11-17）

设计原则：
  - 只增表，不改既有列/表；JY001 历史、来源、告警原封不动保留
  - 新增表幂等、向后兼容；迁移 SQL 使用 IF NOT EXISTS，无 DROP/CREATE 重建
  - 逻辑终端(devices.device_id) 与 DTU/MCU 身份(uid) 分开：uid 是部件身份，
    device_id 是业务主键；两者通过 device_identity_registry 显式绑定
"""
from __future__ import annotations

from sqlalchemy import (
    Column, String, Integer, DateTime, Text, Boolean, ForeignKey,
    UniqueConstraint, Index, func,
)
from sqlalchemy.orm import relationship
from app.core.database import Base
from app.models.models import gen_uuid


class IdentityState(str):
    PENDING_REGISTER = "PENDING_REGISTER"
    REGISTERED = "REGISTERED"
    RETIRED = "RETIRED"


class ReleaseStatus(str):
    PENDING = "PENDING"
    APPLIED = "APPLIED"
    REJECTED = "REJECTED"
    FAILED = "FAILED"


class DeviceIdentity(Base):
    """MCU UID 台账：24位大写hex UID 与逻辑终端 device_id 的显式绑定。"""
    __tablename__ = "device_identity_registry"

    id = Column(String(36), primary_key=True, default=gen_uuid)
    uid = Column(String(24), unique=True, nullable=False, index=True)  # 24位大写hex
    firmware = Column(String(50))
    boot_id = Column(Integer, default=0)
    last_nonce = Column(String(16))                # 最近一次 hello 的随机数
    last_hello_at = Column(DateTime(timezone=True))  # 最近一次 hello 时间
    identity_ready = Column(Boolean)              # 设备自报身份已生效
    state = Column(String(20), nullable=False, default=IdentityState.PENDING_REGISTER)
    bound_device_id = Column(String(100), ForeignKey("devices.device_id"), nullable=True, index=True)
    previous_uid = Column(String(24))          # 换板时旧板 UID，用于溯源
    replaced_at = Column(DateTime(timezone=True))
    operator = Column(String(100))
    reason = Column(Text)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    device = relationship("Device", foreign_keys=[bound_device_id], post_update=True)


class DeviceIdentityHistory(Base):
    """绑定变更审计历史：谁在何时把哪块 MCU 绑到了哪个逻辑终端。"""
    __tablename__ = "device_identity_history"

    id = Column(String(36), primary_key=True, default=gen_uuid)
    device_id = Column(String(100), ForeignKey("devices.device_id"), nullable=False, index=True)
    uid = Column(String(24), nullable=False, index=True)
    bound_from = Column(DateTime(timezone=True), server_default=func.now())
    bound_to = Column(DateTime(timezone=True))
    operator = Column(String(100))
    reason = Column(Text)


class EnvConfigRelease(Base):
    """云端 desired：对设备下发的配置版本（完整快照，11字段）。"""
    __tablename__ = "env_config_releases"

    id = Column(String(36), primary_key=True, default=gen_uuid)
    device_id = Column(String(100), nullable=False, index=True)
    version = Column(Integer, nullable=False)
    schema = Column(Integer, nullable=False, default=1)
    box_protocol = Column(Integer, nullable=False)
    box_address = Column(Integer, nullable=False)
    box_ms = Column(Integer, nullable=False)
    soil_protocol = Column(Integer, nullable=False)
    soil_address = Column(Integer, nullable=False)
    soil_ms = Column(Integer, nullable=False)
    upload_ms = Column(Integer, nullable=False)
    hash = Column(String(16), nullable=False, index=True)  # FNV-1a32 十进制字符串
    status = Column(String(20), nullable=False, default=ReleaseStatus.PENDING)
    retry_count = Column(Integer, nullable=False, default=0)   # 下行尝试次数
    last_sent_at = Column(DateTime(timezone=True))             # 最近下行时间
    applied_version = Column(Integer, nullable=True)
    applied_hash = Column(String(16), nullable=True)
    failure_reason = Column(Text, nullable=True)
    operator = Column(String(100), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    applied_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("device_id", "version", name="uq_env_config_release_device_version"),
    )


class CommissionApproval(Base):
    """P0-2：持久化的管理员批准登记请求。

    先落库（CREATED），再 publish；回执只匹配 PUBLISHED 在途记录。
    (device_id, nonce) 唯一 + 同设备至多一条在途，数据库级兜底幂等。
    """
    __tablename__ = "env_commission_approvals"

    id = Column(String(36), primary_key=True, default=gen_uuid)
    device_id = Column(String(100), nullable=False, index=True)
    uid = Column(String(24), nullable=False)
    nonce = Column(String(16), nullable=False)
    floor = Column(Integer, nullable=False)          # 已核 min_boot_id
    operator = Column(String(100), nullable=False)
    reason = Column(Text)
    state = Column(String(20), nullable=False, default="CREATED")
    published_at = Column(DateTime(timezone=True))
    confirmed_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("device_id", "nonce", name="uq_env_commission_device_nonce"),
        Index("ix_env_commission_state", "state"),
    )


class DeviceReportedConfig(Base):
    """P0-3：可信 status/result 上报的设备当前生效版本/指纹。

    没有 release 记录的 reported=2 也必须可见，不能当"没有配置"而从 1 开始发。
    """
    __tablename__ = "env_config_reported"

    device_id = Column(String(100), primary_key=True)
    uid = Column(String(24), nullable=True)
    reported_version = Column(Integer, nullable=False, default=0)
    reported_hash = Column(String(16), nullable=False, default="0")
    boot_id = Column(Integer, nullable=False, default=0)
    source = Column(String(20), nullable=False, default="status")  # status/result
    reported_at = Column(DateTime(timezone=True), server_default=func.now())


class EnvConfigAudit(Base):
    """配置发布/应用全量审计：谁、何时、从哪个版本到哪个版本、结果。"""
    __tablename__ = "env_config_audit"

    id = Column(String(36), primary_key=True, default=gen_uuid)
    device_id = Column(String(100), nullable=False, index=True)
    version = Column(Integer, nullable=False)
    action = Column(String(20), nullable=False)  # publish / apply / reject / fail / rollback
    operator = Column(String(100), nullable=True)
    old_version = Column(Integer, nullable=True)
    old_hash = Column(String(16), nullable=True)
    new_version = Column(Integer, nullable=True)
    new_hash = Column(String(16), nullable=True)
    note = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
