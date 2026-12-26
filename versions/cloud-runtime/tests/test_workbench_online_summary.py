"""大棚工作台设备摘要在线判定——release 自包含回归（2026-10-30）。

钉住：在线只认 Redis device:online 短窗键 / 新鲜 last_seen，不认 DB status。
修复前：入库把 Device.status 置 ONLINE 且无离线回收，断电设备永远显示在线。
"""
import secrets
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.redis import CacheService, get_redis
from app.models.models import Company, Device, DeviceStatus, DeviceType, Greenhouse, User, UserRole
from tests.conftest import auth

API = settings.API_PREFIX


async def _scene(name, n_devices=3):
    """公司+棚+n台设备（DB status 全 ONLINE——复刻陈旧状态现场）。返回 (gh_pk, dev_pks, token)。"""
    async with AsyncSessionLocal() as db:
        c = Company(id=str(uuid.uuid4()), name=f"{name}-C")
        db.add(c); await db.flush()
        gh = Greenhouse(id=str(uuid.uuid4()), name=f"{name}-gh", company_id=c.id, is_active=True)
        db.add(gh); await db.flush()
        devs = []
        for i in range(n_devices):
            d = Device(id=str(uuid.uuid4()), device_id=f"{name}-{i}-{uuid.uuid4().hex[:8]}",
                       name=f"{name}-dev{i}", device_type=DeviceType.SENSOR,
                       greenhouse_id=gh.id, status=DeviceStatus.ONLINE)
            db.add(d); devs.append(d)
        u = User(id=str(uuid.uuid4()), username=f"{name}-{uuid.uuid4().hex[:10]}",
                 password_hash="x", role=UserRole.ADMIN, is_active=True, company_id=c.id)
        db.add(u); await db.commit()
        gid = gh.id
        dev_pks = [d.id for d in devs]
        dev_ids = [d.device_id for d in devs]
        uid = u.id
    token = secrets.token_urlsafe(24)
    redis = await get_redis()
    await redis.set(f"auth:token:{token}", uid, ex=3600)
    return gid, dev_pks, dev_ids, token


async def _cleanup(gid, dev_pks, dev_ids, token):
    redis = await get_redis()
    for did in dev_ids:
        await redis.delete(f"device:online:{did}")
    await redis.delete(f"auth:token:{token}")
    async with AsyncSessionLocal() as db:
        for pk in dev_pks:
            await db.execute(text("DELETE FROM device_receipts WHERE device_id=:d"), {"d": str(pk)})
        await db.execute(text("DELETE FROM devices WHERE greenhouse_id=:g"), {"g": gid})
        await db.execute(text("DELETE FROM greenhouses WHERE id=:g"), {"g": gid})
        await db.execute(text("DELETE FROM companies WHERE id=(SELECT company_id FROM greenhouses WHERE id=:g)"), {"g": gid})
        await db.commit()




@pytest.mark.asyncio
async def test_online_summary_ignores_stale_db_status(client):
    """DB status 全 ONLINE 但无键无 last_seen → online=0（修复前=3）。"""
    gid, dev_pks, dev_ids, token = await _scene("wosA")
    try:
        r = await client.get(f"{API}/workbench/greenhouses", headers=auth(token))
        assert r.status_code == 200, r.text
        mine = [i for i in r.json() if i["id"] == gid][0]
        assert mine["devices"] == {"total": 3, "online": 0}
    finally:
        await _cleanup(gid, dev_pks, dev_ids, token)


@pytest.mark.asyncio
async def test_online_summary_redis_key_and_last_seen(client):
    """Redis 在线键计入；last_seen 10 分钟内计入（回退路径）；过期 last_seen 不计入。"""
    gid, dev_pks, dev_ids, token = await _scene("wosB")
    try:
        async with AsyncSessionLocal() as db:
            rows = (await db.execute(
                select(Device).where(Device.id.in_(dev_pks)).order_by(Device.device_id))).scalars().all()
            rows[0].last_seen = datetime.now(timezone.utc)                       # 新鲜 → 在线
            rows[1].last_seen = datetime.now(timezone.utc) - timedelta(minutes=30)  # 过期 → 离线
            await db.commit()
        redis = await get_redis()
        cache = CacheService(redis)
        await cache.set_device_online(dev_ids[2], True)                          # Redis 键 → 在线
        r = await client.get(f"{API}/workbench/greenhouses", headers=auth(token))
        assert r.status_code == 200, r.text
        mine = [i for i in r.json() if i["id"] == gid][0]
        assert mine["devices"] == {"total": 3, "online": 2}
    finally:
        await _cleanup(gid, dev_pks, dev_ids, token)
