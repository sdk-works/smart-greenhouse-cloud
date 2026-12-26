"""app/api/env_config.py — 环境采集配置闭环管理 API（2026-11-17）

职责：配置发布（desired）/设备身份台账/发布历史与审计。
边界：
  - 只写云端 desired 与审计；实际生效以设备 env_config_result 上行为准（applied）
  - 同一设备一次一个在途版本；并发发布 409；回滚也发布更高版本
  - 下行走设备通道 agri/device/{device_id}/command（env_config / env_commission）
"""
from __future__ import annotations

import json
from typing import Optional, List
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, desc, and_, or_, func
from datetime import datetime, timezone

from app.core.database import get_db
from app.api.auth import get_current_user, check_permission
from app.models.models import Device, Greenhouse, User
from app.models.env_config import (
    DeviceIdentity, EnvConfigRelease, EnvConfigAudit, DeviceIdentityHistory,
    CommissionApproval, DeviceReportedConfig,
    IdentityState, ReleaseStatus,
)
from app.core.company_scope import company_filter
from app.core.env_commission_guard import (
    APPROVAL_CREATED, APPROVAL_PUBLISHED, APPROVAL_PUBLISH_FAILED,
    next_config_version, validate_commission_request,
)
from app.schemas.env_config import (
    EnvConfigReleaseCreate, EnvConfigReleaseOut, EnvConfigAuditOut,
    DeviceConfigStatusOut, IdentityRegister, IdentityOut, CommissionRequest,
)
from app.core.env_config_hash import config_hash
from app.mqtt.mqtt_service import mqtt_service

router = APIRouter(prefix="/env-config", tags=["环境采集配置闭环"])

CONTRACT_PAYLOAD_FIELDS = (
    "box_protocol", "box_address", "box_ms",
    "soil_protocol", "soil_address", "soil_ms", "upload_ms",
)


async def _require_device(db: AsyncSession, device_id: str) -> Device:
    res = await db.execute(select(Device).where(Device.device_id == device_id))
    dev = res.scalar_one_or_none()
    if not dev:
        raise HTTPException(status_code=404, detail=f"设备不存在：{device_id}")
    return dev


# ── P1 租户读隔离：逻辑终端通过 greenhouse.company_id 归属公司 ──────────
def _scoped_devices(user, stmt=None):
    stmt = stmt if stmt is not None else select(Device)
    filt = company_filter(user, Greenhouse.company_id)
    if filt is None:  # 平台运营可跨公司
        return stmt
    return stmt.join(Greenhouse, Device.greenhouse_id == Greenhouse.id).where(filt)


def _scoped_by_device(user, model, stmt):
    """release/audit/identity 表没有 company_id，按 device_id join 到设备归属。"""
    filt = company_filter(user, Greenhouse.company_id)
    if filt is None:
        return stmt
    return (stmt.join(Device, model.device_id == Device.device_id)
                .join(Greenhouse, Device.greenhouse_id == Greenhouse.id)
                .where(filt))


async def _require_device_scoped(db: AsyncSession, device_id: str, user: User) -> Device:
    res = await db.execute(
        _scoped_devices(user, select(Device).where(Device.device_id == device_id)))
    dev = res.scalar_one_or_none()
    if not dev:
        raise HTTPException(status_code=404, detail=f"设备不存在或不在可读范围：{device_id}")
    return dev


def _payload_bytes(cfg: dict) -> int:
    return len(json.dumps(cfg, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _to_release_out(r: EnvConfigRelease) -> EnvConfigReleaseOut:
    return EnvConfigReleaseOut.model_validate(r)


# ──────────────────────────── 设备与配置状态 ────────────────────────────

@router.get("/devices", response_model=List[DeviceConfigStatusOut])
async def list_device_config_status(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """所有设备的配置生效/待生效状态快照（工作台右侧复用）。"""
    res = await db.execute(_scoped_devices(user, select(Device).order_by(Device.device_id)))
    devices = res.scalars().all()
    gh_res = await db.execute(select(Greenhouse))
    gh_map = {g.id: g.name for g in gh_res.scalars().all()}
    rel_res = await db.execute(select(EnvConfigRelease).order_by(EnvConfigRelease.device_id, EnvConfigRelease.version))
    releases = rel_res.scalars().all()
    by_dev: dict[str, list[EnvConfigRelease]] = {}
    for r in releases:
        by_dev.setdefault(r.device_id, []).append(r)
    rep_res = await db.execute(select(DeviceReportedConfig))
    reported = {r.device_id: r for r in rep_res.scalars().all()}

    out: List[DeviceConfigStatusOut] = []
    for d in devices:
        rels = by_dev.get(d.device_id, [])
        rep = reported.get(d.device_id)
        pending = max((r for r in rels if r.status == ReleaseStatus.PENDING),
                      key=lambda r: r.version, default=None)
        applied = max((r for r in rels if r.status == ReleaseStatus.APPLIED),
                      key=lambda r: r.version, default=None)
        out.append(DeviceConfigStatusOut(
            device_id=d.device_id,
            device_name=d.name,
            greenhouse_name=gh_map.get(d.greenhouse_id) if d.greenhouse_id else None,
            applied_version=applied.version if applied else None,
            applied_hash=applied.hash if applied else None,
            pending_version=pending.version if pending else None,
            pending_hash=pending.hash if pending else None,
            pending_status=pending.status if pending else None,
            reported_version=rep.reported_version if rep else None,
            reported_hash=rep.reported_hash if rep else None,
            reported_at=rep.reported_at if rep else None,
            last_reported_at=d.last_seen,
            failure_reason=pending.failure_reason if pending and pending.status == ReleaseStatus.FAILED else None,
        ))
    return out


@router.get("/devices/{device_id}", response_model=dict)
async def device_config_detail(
    device_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    dev = await _require_device_scoped(db, device_id, user)
    gh = None
    if dev.greenhouse_id:
        gr = await db.execute(select(Greenhouse).where(Greenhouse.id == dev.greenhouse_id))
        gh = gr.scalar_one_or_none()
    rel_res = await db.execute(
        select(EnvConfigRelease).where(EnvConfigRelease.device_id == device_id)
        .order_by(desc(EnvConfigRelease.version)).limit(50)
    )
    releases = [_to_release_out(r) for r in rel_res.scalars().all()]
    audit_res = await db.execute(
        select(EnvConfigAudit).where(EnvConfigAudit.device_id == device_id)
        .order_by(desc(EnvConfigAudit.created_at)).limit(50)
    )
    audits = [EnvConfigAuditOut.model_validate(a) for a in audit_res.scalars().all()]
    ident_rows = (await db.execute(
        select(DeviceIdentity).where(DeviceIdentity.bound_device_id == device_id)
        .order_by(desc(DeviceIdentity.updated_at))
    )).scalars().all()
    ident = next((i for i in ident_rows if i.state == IdentityState.REGISTERED),
                 ident_rows[0] if ident_rows else None)
    return {
        "device": {
            "device_id": dev.device_id, "name": dev.name, "device_type": dev.device_type,
            "greenhouse_id": dev.greenhouse_id, "greenhouse_name": gh.name if gh else None,
            "status": dev.status, "config_version_synced": dev.config_version_synced,
            "firmware_version": dev.firmware_version, "last_seen": dev.last_seen,
        },
        "identity": {
            "uid": ident.uid if ident else None,
            "state": ident.state if ident else None,
            "firmware": ident.firmware if ident else None,
            "boot_id": ident.boot_id if ident else None,
            "bound_device_id": ident.bound_device_id if ident else None,
            "operator": ident.operator if ident else None,
        } if ident else None,
        "releases": releases,
        "audits": audits,
    }


# ──────────────────────────── 配置发布（desired） ────────────────────────

@router.post("/devices/{device_id}/config", response_model=EnvConfigReleaseOut, status_code=status.HTTP_201_CREATED)
async def publish_config(
    device_id: str,
    payload: EnvConfigReleaseCreate,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    check_permission(user, "device_raw_config")
    await _require_device(db, device_id)

    cfg = {
        "schema": payload.schema_,
        "box_protocol": payload.box_protocol, "box_address": payload.box_address, "box_ms": payload.box_ms,
        "soil_protocol": payload.soil_protocol, "soil_address": payload.soil_address,
        "soil_ms": payload.soil_ms,
        "upload_ms": payload.upload_ms,
        "reserved": 0,
    }
    if _payload_bytes({"type": "env_config", "device_id": device_id, "version": 0, "schema": payload.schema_, **cfg}) > 320:
        raise HTTPException(status_code=400, detail="下行配置超过 320 字节上限")

    # 当前最大版本：云端已分配 与 设备已核实 reported 取较大者（P0-3）
    max_res = await db.execute(
        select(func.max(EnvConfigRelease.version)).where(EnvConfigRelease.device_id == device_id)
    )
    cloud_max = max_res.scalar() or 0
    rep = (await db.execute(
        select(DeviceReportedConfig).where(DeviceReportedConfig.device_id == device_id)
    )).scalar_one_or_none()
    reported_max = rep.reported_version if rep is not None else 0
    new_version = (payload.version if payload.version is not None
                   else next_config_version(cloud_max, reported_max))
    if new_version <= cloud_max or new_version <= reported_max:
        raise HTTPException(
            status_code=409,
            detail=(f"版本必须同时大于云端 {cloud_max} 与设备已核实 {reported_max}；"
                    f"下一次可用版本为 {next_config_version(cloud_max, reported_max)}"))
    # 同设备一次一个在途版本
    pend_res = await db.execute(
        select(EnvConfigRelease).where(
            and_(EnvConfigRelease.device_id == device_id, EnvConfigRelease.status == ReleaseStatus.PENDING)
        ).limit(1)
    )
    if pend_res.scalars().first():
        raise HTTPException(status_code=409, detail="设备已有 PENDING 版本，完成或撤回后方可再发布")
    # 唯一约束兜底
    exists = await db.execute(
        select(EnvConfigRelease).where(
            and_(EnvConfigRelease.device_id == device_id, EnvConfigRelease.version == new_version)
        )
    )
    if exists.scalar_one_or_none():
        raise HTTPException(status_code=409, detail=f"版本 {new_version} 已存在")

    cfg["version"] = new_version
    cfg_hash = config_hash(cfg)

    release = EnvConfigRelease(
        device_id=device_id, version=new_version, schema=payload.schema_,
        box_protocol=cfg["box_protocol"], box_address=cfg["box_address"], box_ms=cfg["box_ms"],
        soil_protocol=cfg["soil_protocol"], soil_address=cfg["soil_address"], soil_ms=cfg["soil_ms"],
        upload_ms=cfg["upload_ms"], hash=str(cfg_hash),
        status=ReleaseStatus.PENDING, operator=payload.operator or user.username,
    )
    db.add(release)

    # 当前 applied 状态，用于审计 old 字段
    applied_res = await db.execute(
        select(EnvConfigRelease).where(
            and_(EnvConfigRelease.device_id == device_id, EnvConfigRelease.status == ReleaseStatus.APPLIED)
        ).order_by(desc(EnvConfigRelease.version)).limit(1)
    )
    applied = applied_res.scalars().first()

    db.add(EnvConfigAudit(
        device_id=device_id, version=new_version, action="publish",
        operator=payload.operator or user.username,
        old_version=applied.version if applied else None,
        old_hash=applied.hash if applied else None,
        new_version=new_version, new_hash=str(cfg_hash),
        note=payload.note,
    ))
    release.retry_count = 1
    release.last_sent_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(release)

    # 下行 MQTT：设备通道 agri/device/{id}/command（失败不回滚，保持 PENDING 供人工重发）
    down = {
        "type": "env_config", "device_id": device_id, "version": new_version, "schema": payload.schema_,
        **{k: cfg[k] for k in CONTRACT_PAYLOAD_FIELDS},
    }
    try:
        ok = await mqtt_service.publish_device_command(device_id, down)
        if not ok:
            raise RuntimeError("MQTT client 未连接")
    except Exception as exc:  # 不吞上层，但记录失败供运营查看
        release.failure_reason = f"下发失败：{exc}"
        db.add(EnvConfigAudit(
            device_id=device_id, version=new_version, action="fail",
            operator=payload.operator or user.username,
            old_version=applied.version if applied else None,
            old_hash=applied.hash if applied else None,
            new_version=new_version, new_hash=str(cfg_hash),
            note=str(exc)[:200],
        ))
        await db.commit()
    return _to_release_out(release)


@router.get("/devices/{device_id}/config/history", response_model=List[EnvConfigReleaseOut])
async def config_history(
    device_id: str,
    limit: int = 100,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    await _require_device_scoped(db, device_id, user)
    res = await db.execute(
        _scoped_by_device(user, EnvConfigRelease,
            select(EnvConfigRelease).where(EnvConfigRelease.device_id == device_id)
            .order_by(desc(EnvConfigRelease.version)).limit(limit))
    )
    return [_to_release_out(r) for r in res.scalars().all()]


@router.get("/audit", response_model=List[EnvConfigAuditOut])
async def config_audit(
    device_id: Optional[str] = None,
    limit: int = 200,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    q = select(EnvConfigAudit).order_by(desc(EnvConfigAudit.created_at)).limit(limit)
    if device_id:
        await _require_device_scoped(db, device_id, user)
        q = q.where(EnvConfigAudit.device_id == device_id)
    res = await db.execute(_scoped_by_device(user, EnvConfigAudit, q))
    return [EnvConfigAuditOut.model_validate(a) for a in res.scalars().all()]


# ──────────────────────────── 身份台账（换板登记） ────────────────────────

@router.post("/identity", response_model=IdentityOut, status_code=status.HTTP_201_CREATED)
async def register_identity(
    payload: IdentityRegister,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    check_permission(user, "device_raw_config")
    if not all(c in "0123456789ABCDEF" for c in payload.uid):
        raise HTTPException(status_code=400, detail="UID 必须为 24 位大写十六进制")
    await _require_device(db, payload.device_id)

    # UID 是否已在台账中（设备首报会产生 PENDING_REGISTER 行）
    existing = (await db.execute(
        select(DeviceIdentity).where(DeviceIdentity.uid == payload.uid)
    )).scalar_one_or_none()
    if existing and existing.bound_device_id and existing.bound_device_id != payload.device_id:
        raise HTTPException(status_code=409, detail=f"UID {payload.uid} 已绑定其他设备，不可重复绑定")

    cur = await db.execute(
        select(DeviceIdentity).where(DeviceIdentity.bound_device_id == payload.device_id)
    )
    cur_ident = cur.scalar_one_or_none()

    if cur_ident and cur_ident.uid == payload.uid and cur_ident.state == IdentityState.REGISTERED:
        return IdentityOut.model_validate(cur_ident)

    now = datetime.now(timezone.utc)
    if cur_ident:
        # 换板：旧绑定结案
        cur_ident.bound_to = now
        cur_ident.state = IdentityState.RETIRED
        db.add(DeviceIdentityHistory(
            device_id=payload.device_id, uid=cur_ident.uid,
            bound_to=now, operator=payload.operator,
            reason=f"被 UID {payload.uid} 替换；{payload.reason}",
        ))
        if existing:
            # 新 UID 已在待登记队列：原行升级为 REGISTERED
            ident = existing
            ident.state = IdentityState.REGISTERED
            ident.bound_device_id = payload.device_id
            ident.previous_uid = cur_ident.uid
            ident.replaced_at = now
            ident.firmware = payload.firmware or ident.firmware
            ident.boot_id = payload.boot_id or ident.boot_id
            ident.operator = payload.operator
            ident.reason = payload.reason
        else:
            ident = DeviceIdentity(
                uid=payload.uid, firmware=payload.firmware, boot_id=payload.boot_id,
                state=IdentityState.REGISTERED, bound_device_id=payload.device_id,
                previous_uid=cur_ident.uid, replaced_at=now,
                operator=payload.operator, reason=payload.reason,
            )
            db.add(ident)
    else:
        if existing:
            # 首次登记，但 UID 已由设备首报进待登记队列：原行升级
            ident = existing
            ident.state = IdentityState.REGISTERED
            ident.bound_device_id = payload.device_id
            ident.firmware = payload.firmware or ident.firmware
            ident.boot_id = payload.boot_id or ident.boot_id
            ident.operator = payload.operator
            ident.reason = payload.reason
        else:
            ident = DeviceIdentity(
                uid=payload.uid, firmware=payload.firmware, boot_id=payload.boot_id,
                state=IdentityState.REGISTERED, bound_device_id=payload.device_id,
                operator=payload.operator, reason=payload.reason,
            )
            db.add(ident)
    db.add(DeviceIdentityHistory(
        device_id=payload.device_id, uid=payload.uid,
        bound_from=now, operator=payload.operator, reason=payload.reason,
    ))
    await db.commit()
    await db.refresh(ident)
    return IdentityOut.model_validate(ident)


@router.get("/identity/pending", response_model=List[IdentityOut])
async def list_pending_identities(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    q = select(DeviceIdentity).where(
        DeviceIdentity.state == IdentityState.PENDING_REGISTER)
    filt = company_filter(user, Greenhouse.company_id)
    if filt is not None:
        # 待登记行可能还没有 bound_device_id；为防跨租户泄露，非平台账号
        # 只能看到已绑定到本租户设备的待登记行，未绑定的一律不可见。
        q = (q.join(Device, DeviceIdentity.bound_device_id == Device.device_id)
              .join(Greenhouse, Device.greenhouse_id == Greenhouse.id)
              .where(filt))
    res = await db.execute(q.order_by(DeviceIdentity.created_at.desc()))
    return [IdentityOut.model_validate(i) for i in res.scalars().all()]


# ──────────────────────────── 人工重发（有边界） ────────────────────────────

RESEND_MAX = 10


@router.post("/devices/{device_id}/config/{version}/resend", response_model=EnvConfigReleaseOut)
async def resend_config(
    device_id: str, version: int,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """对未完成版本重发同一版本下行（不产生新版本）；有次数上限。"""
    check_permission(user, "device_raw_config")
    await _require_device(db, device_id)
    res = await db.execute(
        select(EnvConfigRelease).where(
            and_(EnvConfigRelease.device_id == device_id, EnvConfigRelease.version == version)))
    release = res.scalar_one_or_none()
    if not release:
        raise HTTPException(status_code=404, detail=f"版本不存在：{device_id} v{version}")
    if release.retry_count >= RESEND_MAX:
        raise HTTPException(status_code=409,
                            detail=f"重发次数已达上限 {RESEND_MAX}，请人工核查链路后再续")

    down = {
        "type": "env_config", "device_id": device_id, "version": release.version,
        "schema": release.schema,
        "box_protocol": release.box_protocol, "box_address": release.box_address,
        "box_ms": release.box_ms, "soil_protocol": release.soil_protocol,
        "soil_address": release.soil_address, "soil_ms": release.soil_ms,
        "upload_ms": release.upload_ms,
    }
    ok = await mqtt_service.publish_device_command(device_id, down)
    release.retry_count += 1
    release.last_sent_at = datetime.now(timezone.utc)
    db.add(EnvConfigAudit(
        device_id=device_id, version=release.version, action="resend",
        operator=user.username, new_version=release.version, new_hash=release.hash,
        note=f"人工重发第 {release.retry_count} 次下行，MQTT={'成功' if ok else '失败'}"))
    await db.commit()
    await db.refresh(release)
    return _to_release_out(release)


# ──────────────────────────── 身份续接下发（env_commission） ────────────────────────────

HELLO_MAX_AGE_SECONDS = 900  # 现场窗口内的 hello 才算在途会话；过期须重新握手


@router.post("/identity/commission", status_code=status.HTTP_201_CREATED)
async def commission_identity(
    payload: CommissionRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """管理员建立批准请求 -> 落库 -> 才 publish（P0-2）。

    不再"按 nonce 找任意 hello 就登记"；批准请求绑定
    (device_id, UID, nonce, 已核 floor, 操作者, 状态)，回执必须匹配在途批准。
    """
    check_permission(user, "device_raw_config")
    await _require_device(db, payload.device_id)
    if not all(c in "0123456789ABCDEF" for c in payload.uid):
        raise HTTPException(status_code=400, detail="UID 必须为 24 位大写十六进制")
    if not all(c in "0123456789ABCDEF" for c in payload.nonce):
        raise HTTPException(status_code=400, detail="nonce 必须为 16 位大写十六进制")

    ident = (await db.execute(
        select(DeviceIdentity).where(DeviceIdentity.uid == payload.uid))).scalar_one_or_none()
    if ident is None:
        raise HTTPException(status_code=409,
                            detail="该 UID 尚无 hello 上报，无法核实当前 nonce，拒绝下发")
    if ident.bound_device_id and ident.bound_device_id != payload.device_id:
        # 已绑定 UID 从其他终端报告：立即拒绝，禁止只 warning 后继续 apply
        raise HTTPException(status_code=409, detail="该 UID 已绑定其他设备，拒绝续接")
    hello = {
        "type": "env_identity_hello", "schema": 1,
        "device_id": payload.device_id, "uid": ident.uid,
        "nonce": ident.last_nonce, "identity_ready": ident.identity_ready,
        # 台账无 nonce_ready 列：nonce 已记录即视为就绪（hello handler 只在
        # nonce_ready=true 且格式合法时才落 last_nonce）
        "nonce_ready": bool(ident.last_nonce),
    }
    if ident.last_hello_at is not None:
        age = (datetime.now(timezone.utc) - ident.last_hello_at).total_seconds()
        if age < 0 or age > HELLO_MAX_AGE_SECONDS:
            raise HTTPException(status_code=409, detail="hello 已过期，请设备重新握手后再批准")

    operator = payload.operator or user.username
    try:
        checked = validate_commission_request(
            hello=hello, approval=None, device_id=payload.device_id,
            floor=payload.min_boot_id, operator=operator)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))

    # 同 (device, nonce) 在途批准幂等：直接返回已有记录，不重复 publish
    existing = (await db.execute(
        select(CommissionApproval).where(
            and_(CommissionApproval.device_id == payload.device_id,
                 CommissionApproval.nonce == payload.nonce))
    )).scalar_one_or_none()
    if existing and existing.state in (APPROVAL_CREATED, APPROVAL_PUBLISHED):
        return {"published": existing.state == APPROVAL_PUBLISHED,
                "approval_id": existing.id, "state": existing.state,
                "device_id": payload.device_id, "uid": payload.uid,
                "nonce": payload.nonce, "min_boot_id": existing.floor,
                "idempotent": True}

    # 1) 先落库批准请求（CREATED），提交成功才允许 publish
    approval = CommissionApproval(
        device_id=payload.device_id, uid=checked["uid"], nonce=checked["nonce"],
        floor=payload.min_boot_id, operator=operator,
        reason=payload.reason, state=APPROVAL_CREATED,
    )
    db.add(approval)
    db.add(EnvConfigAudit(
        device_id=payload.device_id, version=0, action="commission_approve",
        operator=operator,
        note=(f"管理员批准登记请求 approval={approval.id} uid={payload.uid} "
              f"nonce={payload.nonce} floor={payload.min_boot_id}；{payload.reason}")))
    await db.commit()
    await db.refresh(approval)

    msg = {
        "type": "env_commission", "schema": 1, "device_id": payload.device_id,
        "action": "resume_legacy_identity", "uid": payload.uid,
        "nonce": payload.nonce, "min_boot_id": payload.min_boot_id,
    }
    if _payload_bytes(msg) > 320:
        approval.state = APPROVAL_PUBLISH_FAILED
        await db.commit()
        raise HTTPException(status_code=400, detail="下行对象超过 320 字节上限")

    # 2) publish 后才把状态推进到 PUBLISHED（在途）。
    # 条件 UPDATE：若回执竞速先到并已 CONFIRMED，不得降级覆盖。
    from sqlalchemy import update as _sa_update
    try:
        ok = await mqtt_service.publish_device_command(payload.device_id, msg)
    except Exception:
        ok = False
    now = datetime.now(timezone.utc)
    if ok:
        res = await db.execute(_sa_update(CommissionApproval)
            .where(CommissionApproval.id == approval.id,
                   CommissionApproval.state == APPROVAL_CREATED)
            .values(state=APPROVAL_PUBLISHED, published_at=now))
        if res.rowcount == 0:
            await db.refresh(approval)
            ok = approval.state == APPROVAL_PUBLISHED  # 已被回执推进则如实报告
    else:
        res = await db.execute(_sa_update(CommissionApproval)
            .where(CommissionApproval.id == approval.id,
                   CommissionApproval.state == APPROVAL_CREATED)
            .values(state=APPROVAL_PUBLISH_FAILED))
        if res.rowcount == 0:
            await db.refresh(approval)  # 回执竞速已 CONFIRMED，保留不覆盖
    db.add(EnvConfigAudit(
        device_id=payload.device_id, version=0, action="commission_publish",
        operator=operator,
        note=(f"approval={approval.id} nonce={payload.nonce} "
              f"MQTT={'已发布' if ok else '发布失败'}；发布失败不得作为在途批准")))
    await db.commit()
    return {"published": ok, "approval_id": approval.id, "state": approval.state,
            "device_id": payload.device_id, "uid": payload.uid,
            "nonce": payload.nonce, "min_boot_id": payload.min_boot_id}
