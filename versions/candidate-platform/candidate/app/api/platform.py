"""One identity, account entitlement editor and scoped AI data contract."""
from datetime import datetime, timezone
from typing import Optional, List
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select, desc
from sqlalchemy.ext.asyncio import AsyncSession
from app.api.auth import get_current_user
from app.core.database import get_db
from app.core.platform_policy import CAPABILITIES, AI_DOMAINS, principal_for
from app.core.company_scope import can_access_company
from app.models.models import User, UserRole, Greenhouse, Telemetry, AuditLog
from app.models.platform_access import PlatformAccess

router = APIRouter()
METRICS = {
    "air_temperature": ("temperature", "°C"), "air_humidity": ("humidity", "%"),
    "soil_moisture": ("soil_moisture", "%"), "soil_temperature": ("soil_temperature", "°C"),
    "soil_ec": ("soil_ec", "mS/cm"), "soil_ph": ("ph_value", "pH"),
    "light_intensity": ("light_intensity", "lux"), "co2_level": ("co2_level", "ppm"),
}


def principal(user):
    return getattr(user, "_platform_principal", None) or principal_for(user)


async def target_user(db, actor, target_id):
    target = await db.get(User, target_id)
    if target is None or not can_access_company(actor, target.company_id):
        raise HTTPException(404, "账号不存在")
    if target.role == UserRole.SUPER_ADMIN and actor.role != UserRole.SUPER_ADMIN:
        raise HTTPException(403, "不能修改平台管理员")
    return target


@router.get("/principal")
async def identity(user: User = Depends(get_current_user)):
    return principal(user).public()


@router.get("/capabilities")
async def capability_catalog(user: User = Depends(get_current_user)):
    p = principal(user)
    return {"items": [{"key": k, "label": v, "grantable": k in p.capabilities}
                      for k, v in CAPABILITIES.items()], "ai_domains": AI_DOMAINS}


@router.get("/users")
async def accounts(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    principal(user).require("accounts.manage")
    users = (await db.execute(select(User).order_by(User.created_at))).scalars().all()
    items = []
    for target in users:
        if not can_access_company(user, target.company_id):
            continue
        policy = await db.get(PlatformAccess, target.id)
        items.append({**principal_for(target, policy).public(), "active": target.is_active,
                      "custom_access": policy is not None})
    return {"items": items}


class AccessIn(BaseModel):
    capabilities: List[str] = Field(max_length=30)
    greenhouse_ids: Optional[List[str]] = Field(default=None, max_length=500)
    ai_role: str = "employee"
    ai_domains: List[str] = Field(default_factory=lambda: list(AI_DOMAINS), max_length=len(AI_DOMAINS))


@router.put("/users/{user_id}/access")
async def set_access(user_id: str, body: AccessIn, actor: User = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)):
    p = principal(actor)
    p.require("accounts.manage")
    target = await target_user(db, actor, user_id)
    caps = set(body.capabilities)
    if not caps <= set(CAPABILITIES) or not caps <= p.capabilities:
        raise HTTPException(403, "不能授予自己没有的功能权限")
    if body.ai_role not in {"employee", "expert", "manager", "admin"}:
        raise HTTPException(422, "AI 角色无效")
    if (body.ai_role == "admin" or "ai.models" in caps) and actor.role != UserRole.SUPER_ADMIN:
        raise HTTPException(403, "模型和平台管理权限仅平台管理员可授予")
    if body.ai_role in {"expert", "manager"} and "ai.review" not in caps:
        raise HTTPException(422, "专家角色必须获准使用专家审核")
    if not set(body.ai_domains) <= set(AI_DOMAINS):
        raise HTTPException(422, "知识领域无效")
    if actor.id == target.id and "accounts.manage" not in caps:
        raise HTTPException(409, "请由其他管理员调整你的账号管理权限")
    ids = None if body.greenhouse_ids is None else sorted(set(body.greenhouse_ids))
    if ids is None and p.greenhouse_ids is not None:
        raise HTTPException(403, "不能授予比自己更大的棚区范围")
    if ids:
        greenhouses = (await db.execute(select(Greenhouse).where(Greenhouse.id.in_(ids)))).scalars().all()
        if len(greenhouses) != len(ids) or any(not can_access_company(target, g.company_id) for g in greenhouses):
            raise HTTPException(403, "棚区超出授权公司或管理员可管理范围")
    policy = await db.get(PlatformAccess, target.id)
    before = principal_for(target, policy).public()
    if policy is None:
        policy = PlatformAccess(user_id=target.id)
        db.add(policy)
    policy.capabilities = sorted(caps)
    policy.greenhouse_ids = ids
    policy.ai_role = body.ai_role
    policy.ai_domains = sorted(set(body.ai_domains))
    policy.updated_by = actor.id
    after = principal_for(target, policy).public()
    db.add(AuditLog(user_id=actor.id, action="platform.access.update", resource="user",
                    resource_id=target.id, detail={"before": before, "after": after}))
    await db.commit()
    return after


async def scoped_greenhouse(db, user, greenhouse_id):
    principal(user).require("greenhouse.read")
    gh = await db.get(Greenhouse, greenhouse_id)
    p = principal(user)
    if (gh is None or not gh.is_active or not can_access_company(user, gh.company_id)
        or (p.greenhouse_ids is not None and greenhouse_id not in p.greenhouse_ids)):
        raise HTTPException(404, "棚区不存在")
    return gh


@router.get("/greenhouses")
async def ai_greenhouses(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    principal(user).require("greenhouse.read")
    # 2026-12-24 阶段C：显式公司/授权棚区过滤，不再依赖 platform_scope 开关兜底
    p = principal(user)
    rows = (await db.execute(select(Greenhouse).where(Greenhouse.is_active.is_(True)))).scalars().all()
    items = []
    for g in rows:
        if not can_access_company(user, g.company_id):
            continue
        if p.greenhouse_ids is not None and g.id not in p.greenhouse_ids:
            continue
        items.append({"id": g.id, "name": g.name, "crop": g.crop_type})
    return {"items": items, "scope_complete": True}


def _summary_payload(gh, row):
    values, invalid = telemetry_values(row)
    return {"greenhouse_id": gh.id, "name": gh.name, "crop": gh.crop_type,
            "readings": [{"metric": m, "value": value, "unit": METRICS[m][1]} for m, value in values.items()],
            "sampled_at": utc_time(row.sampled_at) if row else None,
            "received_at": utc_time(row.timestamp) if row else None, "time_quality": row.time_quality if row else 0,
            "source_note": "仅代表该棚最新一条上报；不推断作物适宜性，也不补齐其他传感器读数。",
            "collection_invalid": invalid}


@router.get("/greenhouses/summaries")
async def ai_summaries(ids: str = Query(..., description="逗号分隔的棚区ID，最多50个"),
                       user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """2026-12-24 阶段C：批量摘要，供 AI 侧单次读取，替代逐棚串行 N+1。
    逐棚独立鉴权（scoped_greenhouse）；单棚无数据/无权限不拖垮整批，逐项返回状态。"""
    principal(user).require("greenhouse.read")
    id_list = [x.strip() for x in ids.split(",") if x.strip()]
    if not id_list or len(id_list) > 50:
        raise HTTPException(422, "ids 必须为 1..50 个棚区ID")
    items = []
    for gh_id in id_list:
        try:
            gh = await scoped_greenhouse(db, user, gh_id)
        except HTTPException as e:
            items.append({"greenhouse_id": gh_id, "status": e.status_code,
                          "detail": "棚区不存在或未授权", "summary": None})
            continue
        row = (await db.execute(select(Telemetry).where(Telemetry.greenhouse_id == gh.id)
                               .order_by(desc(Telemetry.timestamp)).limit(1))).scalars().first()
        items.append({"greenhouse_id": gh.id, "status": 200,
                      "summary": _summary_payload(gh, row)})
    return {"items": items, "count": len(items)}


def telemetry_values(row):
    raw = row.raw_data or {} if row else {}
    valid = raw.get("valid") if isinstance(raw, dict) else None
    invalid = bool(isinstance(raw, dict) and raw.get("comm_sta_abnormal"))
    if isinstance(valid, list) and any(v != 1 for v in valid):
        invalid = True
    return {metric: None if row is None or invalid else getattr(row, column)
            for metric, (column, unit) in METRICS.items()}, invalid


def utc_time(value):
    # Database timestamps are UTC; never send ambiguous naive ISO strings to JS.
    from datetime import timezone
    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value


@router.get("/greenhouses/{greenhouse_id}/summary")
async def ai_summary(greenhouse_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    gh = await scoped_greenhouse(db, user, greenhouse_id)
    row = (await db.execute(select(Telemetry).where(Telemetry.greenhouse_id == gh.id)
                           .order_by(desc(Telemetry.timestamp)).limit(1))).scalars().first()
    return _summary_payload(gh, row)


@router.get("/greenhouses/{greenhouse_id}/series")
async def ai_series(greenhouse_id: str, metrics: str, start: datetime = Query(alias="from"),
                    end: datetime = Query(alias="to"), user: User = Depends(get_current_user),
                    db: AsyncSession = Depends(get_db)):
    await scoped_greenhouse(db, user, greenhouse_id)
    keys = metrics.split(",")
    if not keys or not set(keys) <= set(METRICS):
        raise HTTPException(422, "指标无效")
    if start.tzinfo is None or end.tzinfo is None or not 0 < (end-start).total_seconds() <= 31*86400:
        raise HTTPException(422, "请选择带时区且不超过31天的时间范围")
    rows = (await db.execute(select(Telemetry).where(Telemetry.greenhouse_id == greenhouse_id,
            Telemetry.timestamp >= start, Telemetry.timestamp <= end).order_by(Telemetry.timestamp).limit(2001))).scalars().all()
    if len(rows) > 2000:
        raise HTTPException(422, "数据超过2000条，请缩短时间范围")
    return {"greenhouse_id": greenhouse_id, "metrics": keys, "downsampled": False,
            "points": [{"sampled_at": utc_time(r.sampled_at), "received_at": utc_time(r.timestamp),
                        "values": {k: telemetry_values(r)[0][k] for k in keys}} for r in rows]}
