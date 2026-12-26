"""
waypoints.py — 点位管理 API (V8新增)
支持对大棚内巡检点位的完整 CRUD 操作
点位数据存储在 greenhouses.map_data.waypoints 中
"""
import asyncio
from weakref import WeakKeyDictionary
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified
from pydantic import BaseModel

from app.core.database import get_db
from app.api.auth import check_permission, get_current_user
from app.core.company_scope import get_greenhouse_scoped, can_access_company
from app.models.models import Greenhouse
from app.models.models import User

router = APIRouter()

# PLATFORM_AUTH_R1：map_data.waypoints 是单列 JSON 读-改-写。PostgreSQL 的
# FOR UPDATE 只覆盖跨进程并发；SQLite 测试库（及不支持行锁的场景）需要同进程
# 串行锁，避免并发请求读到同一旧列表后互相覆盖导致丢写。
# 按事件循环分桶，避免跨循环（如 pytest 每用例独立 loop）复用已绑定 Lock。
_wp_locks: WeakKeyDictionary = WeakKeyDictionary()


def _wp_lock(greenhouse_id: str) -> asyncio.Lock:
    per_loop = _wp_locks.setdefault(asyncio.get_running_loop(), {})
    return per_loop.setdefault(greenhouse_id, asyncio.Lock())


class WaypointIn(BaseModel):
    x: float
    y: float
    label: Optional[str] = None
    description: Optional[str] = None
    actions: List[str] = []  # capture_image / measure_env / pest_detect


class WaypointOut(BaseModel):
    id: int
    x: float
    y: float
    label: Optional[str] = None
    description: Optional[str] = None
    actions: List[str] = []


def _get_waypoints(gh: Greenhouse) -> list:
    return (gh.map_data or {}).get("waypoints", [])


def _save_waypoints(gh: Greenhouse, waypoints: list):
    # 修复[#B1b]：原实现 dict() 浅拷贝后原地修改共享 list，赋回的新值与旧值
    # `==` 相等，SQLAlchemy 属性历史判定"未变更"→ flush 时根本不发 UPDATE，
    # 点位写入从未落库。必须写入全新对象并显式 flag_modified。
    md = dict(gh.map_data or {})
    md["waypoints"] = [dict(w) for w in waypoints]
    gh.map_data = md
    flag_modified(gh, "map_data")


@router.get("/{greenhouse_id}/waypoints", response_model=List[WaypointOut])
async def list_waypoints(greenhouse_id: str, user: User = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)):
    """获取大棚所有点位（2026-12-24：补充用户归属校验）"""
    # 修复[#B1]：原 `await db.expire_all()` 对同步方法 await → TypeError → 500。
    # 本端点事务内 select 即最新数据（AsyncSession 每请求独立），无需 expire。
    # 修复[#B2]：按大棚公司归属校验，跨公司不可见。
    gh = await get_greenhouse_scoped(db, user, greenhouse_id)
    return _get_waypoints(gh)

@router.post("/{greenhouse_id}/waypoints", response_model=WaypointOut, status_code=201)
async def create_waypoint(
    greenhouse_id: str,
    payload: WaypointIn,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    check_permission(user, "edit_waypoints")
    """新增点位（自动分配 id）"""
    # 修复[#B2]：公司归属校验 + FOR UPDATE 锁，强制等前一个请求完成
    async with _wp_lock(greenhouse_id), db.begin():
        gh = await get_greenhouse_scoped(db, user, greenhouse_id, for_update=True)

        wps = _get_waypoints(gh)
        new_id = max((w.get("id", 0) for w in wps), default=0) + 1
        wp = {"id": new_id, **payload.model_dump()}
        wps.append(wp)
        _save_waypoints(gh, wps)
        await db.commit()

    return wp

@router.put("/{greenhouse_id}/waypoints/{wp_id}", response_model=WaypointOut)
async def update_waypoint(
    greenhouse_id: str,
    wp_id: int,
    payload: WaypointIn,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    check_permission(user, "edit_waypoints")
    """修改指定点位"""
    # 修复[#B2]：公司归属校验 + 串行锁与 FOR UPDATE，防止并发丢写
    async with _wp_lock(greenhouse_id), db.begin():
        gh = await get_greenhouse_scoped(db, user, greenhouse_id, for_update=True)

        wps = _get_waypoints(gh)
        idx = next((i for i, w in enumerate(wps) if w.get("id") == wp_id), None)
        if idx is None:
            raise HTTPException(status_code=404, detail="点位不存在")

        wps[idx] = {"id": wp_id, **payload.model_dump()}
        _save_waypoints(gh, wps)
        await db.commit()
    return wps[idx]


@router.delete("/{greenhouse_id}/waypoints/{wp_id}", status_code=204)
async def delete_waypoint(
    greenhouse_id: str,
    wp_id: int,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    check_permission(user, "edit_waypoints")
    """删除指定点位"""
    # 修复[#B2]：公司归属校验 + 串行锁与 FOR UPDATE，防止并发丢写
    async with _wp_lock(greenhouse_id), db.begin():
        gh = await get_greenhouse_scoped(db, user, greenhouse_id, for_update=True)

        wps = [w for w in _get_waypoints(gh) if w.get("id") != wp_id]
        _save_waypoints(gh, wps)
        await db.commit()
