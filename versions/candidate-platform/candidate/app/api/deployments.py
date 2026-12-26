"""
deployments.py — 巡检方案 API（V9核心）
包含：Deployment CRUD、点位映射管理、配置发布、版本回滚
"""
import json
from typing import List, Optional
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete
from pydantic import BaseModel

from app.core.database import get_db
from app.api.auth import check_permission, get_current_user
from app.core.company_scope import (
    can_access_company, is_platform, get_device_scoped, get_greenhouse_scoped,
)
from app.models.models import Deployment, PointMapping, Device, Greenhouse, DeploymentStatus, MappingSyncStatus
from app.models.models import User
from app.mqtt.mqtt_service import mqtt_service

router = APIRouter()


async def _deployment_scoped(db, user, dep_id):
    """2026-12-24 阶段B：按方案绑定设备的公司归属校验；
    未绑定设备的方案仅创建者本人或平台管理员可见。"""
    dep = await db.get(Deployment, dep_id)
    if not dep:
        raise HTTPException(status_code=404, detail="方案不存在")
    if dep.device_id:
        dev = await db.execute(select(Device).where(Device.id == dep.device_id))
        device = dev.scalar_one_or_none()
        if device:
            gh = await db.get(Greenhouse, device.greenhouse_id) if device.greenhouse_id else None
            if gh is None or not can_access_company(user, gh.company_id):
                raise HTTPException(status_code=404, detail="方案不存在")
        else:
            if not is_platform(user) and dep.created_by != user.id:
                raise HTTPException(status_code=404, detail="方案不存在")
    else:
        if not is_platform(user) and dep.created_by != user.id:
            raise HTTPException(status_code=404, detail="方案不存在")
    return dep


async def _deployments_scoped_query(db, user):
    """列表按公司过滤：有设备走设备公司；无设备仅创建者/平台可见。"""
    q = select(Deployment)
    if not is_platform(user):
        q = q.join(Device, Deployment.device_id == Device.id).join(
            Greenhouse, Device.greenhouse_id == Greenhouse.id).where(
            can_access_company_expr(user))
    return q


def can_access_company_expr(user):
    from app.core.company_scope import company_filter
    return company_filter(user, Greenhouse.company_id)


# ── Pydantic 模型 ─────────────────────────────────────────────

class PointMappingIn(BaseModel):
    chassis_point:    str
    greenhouse_id:    str
    greenhouse_point: str
    description:      Optional[str] = None


class PointMappingOut(PointMappingIn):
    id:               str
    mapping_id:       str = ""
    greenhouse_name:  Optional[str] = None
    created_at:       Optional[datetime] = None

    class Config: from_attributes = True


class DeploymentCreate(BaseModel):
    name:         str
    device_id:    Optional[str] = None
    greenhouses:  List[str]      = []
    tasks:        List[dict]     = []
    patrol_speed: float          = 0.5
    capture_interval: int        = 5
    return_battery_threshold: int = 20
    auto_patrol:  bool           = False


class DeploymentOut(BaseModel):
    id:             str
    name:           str
    device_id:      Optional[str]
    status:         str
    version:        int
    config_version: int
    published_at:   Optional[datetime]
    config:         dict
    point_mappings: List[PointMappingOut] = []
    created_at:     Optional[datetime]

    class Config: from_attributes = True


async def _build_publish_payload(dep, db: AsyncSession):
    """
    工控机配置下发：仅底盘编码 + 点位名称 + 大棚名
    移除无用采样间隔，极致精简
    """
    from app.models.models import PointMapping, Greenhouse

    result = await db.execute(
        select(PointMapping).where(PointMapping.deployment_id == dep.id)
    )
    point_mappings = result.scalars().all()

    greenhouse_name = None
    if point_mappings:
        gh = await db.get(Greenhouse, point_mappings[0].greenhouse_id)
        if gh:
            greenhouse_name = gh.name

    payload = {
        "robot_id": dep.device_id,
        "greenhouse": greenhouse_name,
        "point_list": []
    }

    for pm in point_mappings:
        payload["point_list"].append({
            "base_code": pm.chassis_point,
            "point_name": pm.greenhouse_point
        })

    return payload
#─ CRUD ──────────────────────────────────────────────────────

@router.get("/", response_model=List[DeploymentOut])
async def list_deployments(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    async with db.begin():
        # 2026-12-24 阶段B：列表按公司过滤
        q = await _deployments_scoped_query(db, user)
        r = await db.execute(q.order_by(Deployment.created_at.desc()))
        deps = r.scalars().all()
        out = []
        for d in deps:
            pm_out = []
            out.append(DeploymentOut(
                id=d.id, name=d.name, device_id=d.device_id,
                status=d.status, version=d.version,
                config_version=d.config_version, published_at=d.published_at,
                config=d.config or {}, point_mappings=pm_out,
                created_at=d.created_at,
            ))
    return out

@router.post("/", response_model=DeploymentOut, status_code=201)
async def create_deployment(payload: DeploymentCreate, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    check_permission(user, "edit_deployment")
    # 2026-12-24 阶段B：绑定设备与棚区均须本公司；未绑定设备时归属按创建者记录
    if payload.device_id:
        await get_device_scoped(db, user, payload.device_id)
    for gh_id in payload.greenhouses or []:
        await get_greenhouse_scoped(db, user, gh_id)
    dep = Deployment(
        name=payload.name,
        device_id=payload.device_id,
        created_by=user.id,
        status=DeploymentStatus.DRAFT,
        version=1, config_version=1,
        config={
            "greenhouses":              payload.greenhouses,
            "tasks":                    payload.tasks,
            "patrol_speed":             payload.patrol_speed,
            "capture_interval":         payload.capture_interval,
            "return_battery_threshold": payload.return_battery_threshold,
            "auto_patrol":              payload.auto_patrol,
        }
    )
    db.add(dep)
    await db.commit()
    await db.refresh(dep)
    return DeploymentOut(
        id=dep.id, name=dep.name, device_id=dep.device_id,
        status=dep.status, version=dep.version,
        config_version=dep.config_version, published_at=dep.published_at,
        config=dep.config or {}, point_mappings=[],
        created_at=dep.created_at,
    )


@router.get("/{dep_id}", response_model=DeploymentOut)
async def get_deployment(dep_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    # 2026-12-24 阶段B：公司归属
    dep = await _deployment_scoped(db, user, dep_id)
    pm_out = []
    return DeploymentOut(
        id=dep.id, name=dep.name, device_id=dep.device_id,
        status=dep.status, version=dep.version,
        config_version=dep.config_version, published_at=dep.published_at,
        config=dep.config or {}, point_mappings=pm_out,
        created_at=dep.created_at,
    )


@router.put("/{dep_id}")
async def update_deployment(dep_id: str, payload: DeploymentCreate, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    check_permission(user, "edit_deployment")
    # 2026-12-24 阶段B：公司归属 + 新绑定目标校验
    dep = await _deployment_scoped(db, user, dep_id)
    if payload.device_id and payload.device_id != dep.device_id:
        await get_device_scoped(db, user, payload.device_id)
    for gh_id in payload.greenhouses or []:
        await get_greenhouse_scoped(db, user, gh_id)
    dep.name      = payload.name
    dep.device_id = payload.device_id
    dep.config    = {
        "greenhouses":              payload.greenhouses,
        "tasks":                    payload.tasks,
        "patrol_speed":             payload.patrol_speed,
        "capture_interval":         payload.capture_interval,
        "return_battery_threshold": payload.return_battery_threshold,
        "auto_patrol":              payload.auto_patrol,
    }
    dep.version  += 1
    dep.status    = DeploymentStatus.DRAFT
    await db.commit()
    return {"success": True, "version": dep.version}


@router.delete("/{dep_id}", status_code=204)
async def delete_deployment(dep_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    check_permission(user, "edit_deployment")
    # 2026-12-24 阶段B：公司归属
    dep = await _deployment_scoped(db, user, dep_id)
    await db.delete(dep)
    await db.commit()


# ── 发布配置 ──────────────────────────────────────────────────

@router.post("/{dep_id}/publish")
async def publish_deployment(dep_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    check_permission(user, "publish_deployment")
    # 2026-12-24 阶段B：方案公司归属；发布目标必须为本公司机器人
    dep = await _deployment_scoped(db, user, dep_id)

    # ===================== 已修复：异步查询，无懒加载 =====================
    result = await db.execute(select(PointMapping).where(PointMapping.deployment_id == dep.id))
    pms = result.scalars().all()
    chassis_pts = [pm.chassis_point for pm in pms]
    # ====================================================================

    if len(chassis_pts) != len(set(chassis_pts)):
        raise HTTPException(status_code=422, detail="存在重复的底盘点位映射")

    if not dep.device_id:
        raise HTTPException(status_code=422, detail="方案未绑定机器人")

    dev_r = await db.execute(select(Device).where(Device.id == dep.device_id))
    device = dev_r.scalar_one_or_none()
    if not device:
        raise HTTPException(status_code=404, detail="绑定的机器人不存在")

    dep.config_version += 1
    dep.status          = DeploymentStatus.ACTIVE
    dep.published_at    = datetime.now(timezone.utc)
    device.mapping_sync_status = MappingSyncStatus.PENDING
    await db.commit()

    publish_payload = await _build_publish_payload(dep, db)
    sent = await mqtt_service.publish_config(device.device_id, publish_payload)

    return {
        "success": sent,
        "config_version": dep.config_version,
        "message": "配置已发布" if sent else "MQTT未连接"
    }


@router.get("/{dep_id}/preview-config")
async def preview_config(dep_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    # 2026-12-24 阶段B：公司归属
    dep = await _deployment_scoped(db, user, dep_id)
    return await _build_publish_payload(dep, db)


# ── 点位映射管理 ──────────────────────────────────────────────

@router.get("/{dep_id}/point-mapping", response_model=List[PointMappingOut])
async def list_mappings(dep_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    # 2026-12-24 阶段B：公司归属
    await _deployment_scoped(db, user, dep_id)
    result = await db.execute(
        select(PointMapping).where(PointMapping.deployment_id == dep_id)
    )
    mappings = result.scalars().all()
    out = []
    for pm in mappings:
        gh = await db.get(Greenhouse, pm.greenhouse_id)
        out.append(PointMappingOut(
            id=pm.id,
            mapping_id=pm.id,
            chassis_point=pm.chassis_point,
            greenhouse_id=pm.greenhouse_id,
            greenhouse_point=pm.greenhouse_point,
            description=pm.description,
            greenhouse_name=gh.name if gh else None,
            created_at=pm.created_at
        ))
    return out

@router.post("/{dep_id}/point-mapping", response_model=PointMappingOut, status_code=201)
async def add_mapping(dep_id: str, payload: PointMappingIn, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    check_permission(user, "edit_deployment")
    # 2026-12-24 阶段B：方案公司归属 + 映射棚区归属
    await _deployment_scoped(db, user, dep_id)
    gh = await get_greenhouse_scoped(db, user, payload.greenhouse_id)
    existing = await db.execute(
        select(PointMapping).where(
            PointMapping.deployment_id == dep_id,
            PointMapping.chassis_point == payload.chassis_point,
        )
    )
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="底盘点位已存在")

    pm = PointMapping(
        deployment_id=dep_id,
        chassis_point=payload.chassis_point,
        greenhouse_id=payload.greenhouse_id,
        greenhouse_point=payload.greenhouse_point,
        description=payload.description,
    )
    db.add(pm)
    await db.commit()
    await db.refresh(pm)
    return PointMappingOut(
        id=pm.id, mapping_id=pm.id,
        chassis_point=pm.chassis_point, greenhouse_id=pm.greenhouse_id,
        greenhouse_point=pm.greenhouse_point, description=pm.description,
        greenhouse_name=gh.name, created_at=pm.created_at,
    )


@router.put("/{dep_id}/point-mapping/{mapping_id}", response_model=PointMappingOut)
async def update_mapping(
    dep_id: str, mapping_id: str,
    payload: PointMappingIn, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    check_permission(user, "edit_deployment")
    # 2026-12-24 阶段B：方案公司归属 + 新映射棚区归属
    await _deployment_scoped(db, user, dep_id)
    pm = await db.get(PointMapping, mapping_id)
    if not pm or pm.deployment_id != dep_id:
        raise HTTPException(status_code=404, detail="映射不存在")

    gh = await get_greenhouse_scoped(db, user, payload.greenhouse_id)

    pm.chassis_point = payload.chassis_point
    pm.greenhouse_id = payload.greenhouse_id
    pm.greenhouse_point = payload.greenhouse_point
    pm.description = payload.description
    await db.commit()
    return PointMappingOut(
        id=pm.id, mapping_id=pm.id,
        chassis_point=pm.chassis_point, greenhouse_id=pm.greenhouse_id,
        greenhouse_point=pm.greenhouse_point, description=pm.description,
        greenhouse_name=gh.name, created_at=pm.created_at,
    )


@router.delete("/{dep_id}/point-mapping/{mapping_id}", status_code=204)
async def delete_mapping(dep_id: str, mapping_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    check_permission(user, "edit_deployment")
    # 2026-12-24 阶段B：方案公司归属
    await _deployment_scoped(db, user, dep_id)
    pm = await db.get(PointMapping, mapping_id)
    if not pm or pm.deployment_id != dep_id:
        raise HTTPException(status_code=404, detail="映射不存在")
    await db.delete(pm)
    await db.commit()


@router.post("/{dep_id}/point-mapping/validate")
async def validate_mappings(dep_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    # 2026-12-24 阶段B：公司归属（保持桩行为，但需要可见性）
    await _deployment_scoped(db, user, dep_id)
    return {"valid": True, "errors": [], "total": 0}