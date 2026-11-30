"""
alarms.py — 告警查询与人工处置

信息架构说明（2026-11-03）：
  告警不是设备的子列表。运维是"先看到异常，再决定处置哪台设备"，所以告警要能
  独立筛（级别/状态/设备），同时保留回到设备的入口（device_id 直接跳详情/控制）。
  不做成"设备页里挂着的一串红字"——那样人还是得先数设备。
"""
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import get_current_user
from app.core.company_scope import can_access_company, company_filter, is_platform
from app.core.database import get_db
from app.models.models import Alarm, User
from app.services import alarm_service as A

router = APIRouter()

# 严重级优先：critical 在前，同级按最近发生排。
_LEVEL_RANK = case((Alarm.level == "critical", 0), (Alarm.level == "warning", 1), else_=2)


def _scoped(query, user: User):
    """公司隔离。平台账号看全量，其余只看本公司（含未归属）。"""
    if is_platform(user):
        return query
    return query.where(company_filter(user, Alarm.company_id))


def _count(user: User, *conds) -> "object":
    """计数查询：手写 select(count) 而不是拿列表查询替换实体——后者在 2.0 里
    对 ORM 实体做 with_only_columns 容易把 join/条件丢掉。"""
    q = select(func.count(Alarm.id))
    if not is_platform(user):
        q = q.where(company_filter(user, Alarm.company_id))
    if conds:
        q = q.where(*conds)
    return q


@router.get("/")
async def list_alarms(
    status: str = Query("open", description="open=未恢复（含已确认）/active=未确认/acked/resolved/all"),
    level: Optional[str] = Query(None),
    kind: Optional[str] = Query(None),
    device_id: Optional[str] = Query(None),
    greenhouse_id: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    query = _scoped(select(Alarm), user)
    if status == "open":
        query = query.where(Alarm.status != A.STATUS_RESOLVED)
    elif status in (A.STATUS_ACTIVE, A.STATUS_ACKED, A.STATUS_RESOLVED):
        query = query.where(Alarm.status == status)
    # all：不加条件
    if level:
        query = query.where(Alarm.level == level)
    if kind:
        query = query.where(Alarm.kind == kind)
    if device_id:
        query = query.where(Alarm.device_id == device_id)
    if greenhouse_id:
        query = query.where(Alarm.greenhouse_id == greenhouse_id)

    total = await db.scalar(select(func.count()).select_from(query.subquery()))
    rows = (await db.execute(
        query.order_by(_LEVEL_RANK, Alarm.last_seen_at.desc())
        .offset(offset).limit(limit)
    )).scalars().all()

    # 统计口径固定为"全量"，不随 status 过滤变化——铃铛红点要的是平台当前状态，
    # 不是"当前这个筛选条件下的条数"。
    counts = {
        "open": await db.scalar(_count(user, Alarm.status != A.STATUS_RESOLVED)),
        "unacked": await db.scalar(_count(user, Alarm.status == A.STATUS_ACTIVE)),
        "critical": await db.scalar(_count(user, Alarm.status != A.STATUS_RESOLVED,
                                          Alarm.level == "critical")),
    }
    return {"items": [A.alarm_dict(r) for r in rows],
            "total": int(total or 0),
            "counts": {k: int(v or 0) for k, v in counts.items()}}


@router.get("/summary")
async def alarm_summary(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """轻量端点：铃铛只拿计数，轮询时不必拉整页列表。"""
    q = select(Alarm.level, func.count(Alarm.id)).where(Alarm.status != A.STATUS_RESOLVED)
    if not is_platform(user):
        q = q.where(company_filter(user, Alarm.company_id))
    rows = (await db.execute(q.group_by(Alarm.level))).all()

    by_level = {lvl: int(n) for lvl, n in rows}
    unacked = await db.scalar(_count(user, Alarm.status == A.STATUS_ACTIVE))
    return {
        "unacked": int(unacked or 0),
        "open": sum(by_level.values()),
        "by_level": by_level,
    }


async def _get_scoped_alarm(db, alarm_id: str, user: User) -> Alarm:
    row = await db.get(Alarm, alarm_id)
    if row is None or not can_access_company(user, row.company_id):
        raise HTTPException(status_code=404, detail="告警不存在")
    return row


@router.post("/{alarm_id}/ack")
async def ack_alarm(alarm_id: str, db: AsyncSession = Depends(get_db),
                    user: User = Depends(get_current_user)):
    row = await _get_scoped_alarm(db, alarm_id, user)
    row = await A.ack(db, row, user.id)
    return {"ok": True, "alarm": A.alarm_dict(row)}


@router.post("/{alarm_id}/resolve")
async def resolve_alarm(alarm_id: str, db: AsyncSession = Depends(get_db),
                        user: User = Depends(get_current_user)):
    """人工置恢复：仅用于"已到现场处理完、但设备仍在上报旧状态"的情况。

    注意：自动对账下一轮若发现异常仍存在，会重新生成一条新告警——这是刻意的，
    人工关闭不该让真实故障从此消失。
    """
    row = await _get_scoped_alarm(db, alarm_id, user)
    row = await A.resolve_manual(db, row, user.id)
    return {"ok": True, "alarm": A.alarm_dict(row)}
