"""公司数据范围助手。

规则（v2 定稿）：
- 业务用户只能看自己公司；跨公司完全不可见。
- super_admin / is_platform_operator 可跨公司（运营方），但调用方需自行记审计。
- 迁移过渡期：company_id 为 NULL 的历史数据视为默认公司。
"""
from typing import Optional

from sqlalchemy import or_

from app.models.models import User, UserRole

DEFAULT_COMPANY_ID = "c0000000-0000-0000-0000-000000000001"
DEFAULT_BASE_ID = "b0000000-0000-0000-0000-000000000001"


def is_platform(user: Optional[User]) -> bool:
    if user is None:
        return False
    if getattr(user, "is_platform_operator", False):
        return True
    return getattr(user, "role", None) == UserRole.SUPER_ADMIN


def resolve_company_id(user: Optional[User]) -> str:
    cid = getattr(user, "company_id", None) if user is not None else None
    return cid or DEFAULT_COMPANY_ID


def company_filter(user: Optional[User], column):
    """返回 SQLAlchemy 过滤条件；平台运营返回 None 表示不过滤。"""
    if is_platform(user):
        return None
    cid = resolve_company_id(user)
    return or_(column == cid, column.is_(None)) if cid == DEFAULT_COMPANY_ID else column == cid


def can_access_company(user: Optional[User], company_id: Optional[str]) -> bool:
    if is_platform(user):
        return True
    cid=resolve_company_id(user)
    return company_id == cid or (company_id is None and cid == DEFAULT_COMPANY_ID)


# ── 2026-12-24 阶段B新增：按用户归属解析资源的统一入口 ──────────────
# 复用既有 can_access_company/company_filter/is_platform，不改变三层权限语义。
# 供各 API 端点复用；查不到或不属于本公司一律 404（不可见，与既有端点风格一致）。
from fastapi import HTTPException  # noqa: E402
from sqlalchemy import select  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: E402


async def get_greenhouse_scoped(db: AsyncSession, user: Optional[User], greenhouse_id,
                                for_update: bool = False):
    """解析大棚并校验公司归属；platform 用户跨公司放行。"""
    from app.models.models import Greenhouse
    query = select(Greenhouse).where(Greenhouse.id == greenhouse_id)
    if for_update:
        query = query.with_for_update()
    gh = (await db.execute(query)).scalar_one_or_none()
    if gh is None or not can_access_company(user, gh.company_id):
        raise HTTPException(status_code=404, detail="大棚不存在")
    return gh


async def get_device_scoped(db: AsyncSession, user: Optional[User], device_id):
    """按 Device.id（PK）解析设备并校验公司归属（经 greenhouse_id 关联）。"""
    from app.models.models import Device, Greenhouse
    query = select(Device).where(Device.id == device_id)
    if not is_platform(user):
        query = query.join(Greenhouse, Device.greenhouse_id == Greenhouse.id).where(
            company_filter(user, Greenhouse.company_id))
    device = (await db.execute(query)).scalar_one_or_none()
    if device is None:
        raise HTTPException(status_code=404, detail="设备不存在")
    return device


async def get_robot_scoped(db: AsyncSession, user: Optional[User], robot_id):
    """按业务号 Device.device_id 解析机器人并校验公司归属。"""
    from app.models.models import Device, Greenhouse
    query = select(Device).where(Device.device_id == robot_id)
    if not is_platform(user):
        query = query.join(Greenhouse, Device.greenhouse_id == Greenhouse.id).where(
            company_filter(user, Greenhouse.company_id))
    device = (await db.execute(query)).scalar_one_or_none()
    if device is None:
        raise HTTPException(status_code=404, detail="设备不存在")
    return device


async def assert_greenhouse_accessible(db: AsyncSession, user: Optional[User], greenhouse_id):
    """只校验归属不返回实体（用于引用型外键字段）。"""
    from app.models.models import Greenhouse
    gh = (await db.execute(select(Greenhouse).where(Greenhouse.id == greenhouse_id))).scalar_one_or_none()
    if gh is None or not can_access_company(user, gh.company_id):
        raise HTTPException(status_code=404, detail="大棚不存在")
    return gh
