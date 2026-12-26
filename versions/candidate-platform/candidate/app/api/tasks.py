"""
tasks.py - 任务调度接口
修复 [#7]: publish_command 返回 bool，调用方正确处理未连接情况
"""
from fastapi import APIRouter, Depends, HTTPException, status, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from typing import List, Optional
from datetime import datetime, timezone

from app.core.database import get_db
from app.api.auth import check_permission, get_current_user
from app.core.company_scope import (
    company_filter, can_access_company, is_platform,
    get_greenhouse_scoped, get_device_scoped,
)
from app.models.models import RobotTask, Device, Greenhouse, TaskStatus
from app.models.models import User
from app.schemas.schemas import RobotTaskCreate, RobotTaskUpdate, RobotTaskResponse
from app.mqtt.mqtt_service import mqtt_service

router = APIRouter()


async def _task_scoped(db, user, task_id):
    """解析任务并按棚区公司归属校验（2026-12-24 阶段B：修复跨公司读写）。"""
    result = await db.execute(select(RobotTask).where(RobotTask.id == task_id))
    task = result.scalar_one_or_none()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    gh = await db.get(Greenhouse, task.greenhouse_id)
    if gh is None or not can_access_company(user, gh.company_id):
        raise HTTPException(status_code=404, detail="Task not found")
    return task


async def _device_of_task_same_company(db, user, task):
    """解析任务绑定的设备，并校验设备公司归属（经设备大棚）。"""
    if not task.device_id:
        return None
    dev = await db.execute(select(Device).where(Device.id == task.device_id))
    device = dev.scalar_one_or_none()
    if device:
        dgh = await db.get(Greenhouse, device.greenhouse_id) if device.greenhouse_id else None
        if dgh is None or not can_access_company(user, dgh.company_id):
            raise HTTPException(status_code=404, detail="Task not found")
    return device


@router.get("/", response_model=List[RobotTaskResponse])
async def list_tasks(
    greenhouse_id: Optional[str] = Query(None),
    task_status: Optional[str] = Query(None),
    skip: int = 0,
    limit: int = 50,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db)
):
    query = select(RobotTask)
    # 修复[#B3]：按任务棚区的公司归属过滤（平台管理员不过滤）
    if not is_platform(user):
        query = query.join(Greenhouse, RobotTask.greenhouse_id == Greenhouse.id).where(
            company_filter(user, Greenhouse.company_id))
    if greenhouse_id:
        query = query.where(RobotTask.greenhouse_id == greenhouse_id)
    if task_status:
        query = query.where(RobotTask.status == task_status)
    result = await db.execute(
        query.order_by(RobotTask.created_at.desc()).offset(skip).limit(limit)
    )
    return result.scalars().all()


@router.post("/", response_model=RobotTaskResponse, status_code=status.HTTP_201_CREATED)
async def create_task(payload: RobotTaskCreate, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    check_permission(user, "manage_robots")
    # 修复[#B3]：创建目标的棚区/设备必须属于本公司
    await get_greenhouse_scoped(db, user, payload.greenhouse_id)
    if payload.device_id:
        await get_device_scoped(db, user, payload.device_id)
    task = RobotTask(
        task_name   = payload.task_name,
        task_type   = payload.task_type,
        greenhouse_id = payload.greenhouse_id,
        device_id   = payload.device_id,
        priority    = payload.priority,
        scheduled_at = payload.scheduled_at,
        waypoints   = [w.model_dump() for w in payload.waypoints],
        actions     = [a.model_dump() for a in payload.actions],
        task_config = payload.task_config,
    )
    db.add(task)
    await db.commit()
    await db.refresh(task)
    return task


@router.get("/{task_id}", response_model=RobotTaskResponse)
async def get_task(task_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    # 修复[#B3]：按公司归属校验
    task = await _task_scoped(db, user, task_id)
    return task


@router.put("/{task_id}", response_model=RobotTaskResponse)
async def update_task(
    task_id: str,
    payload: RobotTaskUpdate,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    check_permission(user, "manage_robots")
    # 修复[#B3]：按公司归属校验；若改绑棚区/设备，新目标也必须属于本公司
    task = await _task_scoped(db, user, task_id)
    updates = payload.model_dump(exclude_unset=True)
    if "greenhouse_id" in updates and updates["greenhouse_id"] != task.greenhouse_id:
        await get_greenhouse_scoped(db, user, updates["greenhouse_id"])
    if "device_id" in updates and updates["device_id"] and updates["device_id"] != task.device_id:
        await get_device_scoped(db, user, updates["device_id"])
    for k, v in updates.items():
        setattr(task, k, v)
    await db.commit()
    await db.refresh(task)
    return task


@router.post("/{task_id}/dispatch")
async def dispatch_task(task_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    check_permission(user, "manage_robots")
    """下发任务到机器人（修复：publish_command 返回 bool，不再 raise RuntimeError）"""
    # 修复[#B3]：任务与设备均按公司归属校验，跨公司不得下发命令
    task = await _task_scoped(db, user, task_id)
    if not task.device_id:
        raise HTTPException(status_code=400, detail="任务未分配设备")

    device = await _device_of_task_same_company(db, user, task)
    if not device:
        raise HTTPException(status_code=404, detail="Device not found")

    command = {
        "command": "start_task",
        "task_id": task.id,
        "task": {
            "type":         task.task_type,
            "greenhouse_id":task.greenhouse_id,
            "points":       task.waypoints,
            "actions":      task.actions,
        }
    }

    # publish_command 返回 bool，不抛异常
    sent = await mqtt_service.publish_command(device.device_id, command)
    if not sent:
        raise HTTPException(
            status_code=503,
            detail="MQTT 服务当前未连接，请稍后重试"
        )

    task.status     = TaskStatus.RUNNING
    task.started_at = datetime.now(timezone.utc)
    await db.commit()
    return {"success": True, "message": f"任务已下发到 {device.device_id}"}


@router.post("/{task_id}/cancel")
async def cancel_task(task_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    check_permission(user, "manage_robots")
    # 修复[#B3]：按公司归属校验，跨公司不得发 cancel_task
    task = await _task_scoped(db, user, task_id)

    if task.device_id:
        device = await _device_of_task_same_company(db, user, task)
        if device:
            await mqtt_service.publish_command(
                device.device_id,
                {"command": "cancel_task", "task_id": task_id}
            )

    task.status = TaskStatus.CANCELLED
    await db.commit()
    return {"success": True}
