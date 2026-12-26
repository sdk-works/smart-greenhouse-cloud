"""
photo_catalog.py — 统一照片档案接口（v2，2026-11-25）

v2 改动（针对"看不懂"的问题）：
  1. 统计口径写清楚：total（筛选结果）、day_count（所选日期内）、page_count（本页）
  2. 新增 /photo-catalog/cadence：拍摄节奏与缺口分析
  3. 明确"有没有拍摄计划"这件事 —— 没有配置时不编造缺拍判断

关于"应拍数量"的诚实说明（重要）：
  平台**没有**相机拍摄计划表，相机端配置里也没有 interval 字段。
  所以"应该拍多少"不是读配置得来的，而是从历史间隔**推断**的：
  实测 147 条记录里 145 条间隔严格等于 600 秒（10 分钟），
  因此把 600 秒作为"观测到的节奏"，并明确标注 source=observed 而非 configured。
  如果将来平台支持配置拍摄计划，应改为读配置，并把 source 改成 configured。
"""
import os
from typing import Optional
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Header
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text

from app.core.database import get_db
from app.api.auth import check_permission, get_current_user
from app.models.models import User

from app.api.photo_deletion import router as deletion_router, require_visible

router = APIRouter()
router.include_router(deletion_router)

CAMERA_THUMB_DIR = os.environ.get("CAMERA_THUMB_DIR", "/opt/greenhouse/data/camera_thumbs")
LOCAL_PHOTO_BASE = os.environ.get("CAMERA_LOCAL_BASE", "").rstrip("/")

# 观测到的拍摄节奏（秒）。仅用于推断，不是配置值。
OBSERVED_INTERVAL = 600
# 判定缺拍的阈值：超过 1.1 倍间隔认为可能漏了一次
GAP_THRESHOLD = int(OBSERVED_INTERVAL * 1.1)


def _sync_key():
    p = os.environ.get("CAMERA_SYNC_KEY_FILE", "/opt/greenhouse/data/camera_sync_key")
    try:
        with open(p, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


_UNION_SQL = """
SELECT
    cp.id                                          AS id,
    'camera'                                       AS source,
    cp.zone_id                                     AS zone_key,
    g.name                                         AS greenhouse_name,
    g.id                                           AS greenhouse_id,
    NULL::varchar                                  AS point_name,
    d.name                                         AS device_name,
    cp.camera_id                                   AS device_code,
    NULL::varchar                                  AS task_id,
    cp.captured_at                                 AS captured_at,
    cp.received_at                                 AS received_at,
    cp.captured_time_quality                       AS time_quality,
    cp.captured_time_source                        AS time_source,
    cp.file_size                                   AS file_size,
    cp.original_filename                           AS filename,
    cp.filename_encoding                           AS filename_encoding,
    cp.mime                                        AS mime,
    (cp.thumbnail_path IS NOT NULL)                AS has_thumbnail,
    'camera'                                       AS classification
FROM camera_photos cp
LEFT JOIN devices d ON d.device_id = cp.camera_id
LEFT JOIN greenhouses g ON g.id = d.greenhouse_id
WHERE NOT EXISTS (SELECT 1 FROM photo_catalog_deletions x WHERE x.source='camera' AND x.photo_id=cp.id)

UNION ALL

SELECT
    im.id                                          AS id,
    'robot'                                        AS source,
    gh.id                                          AS zone_key,
    gh.name                                        AS greenhouse_name,
    im.greenhouse_id                               AS greenhouse_id,
    NULL::varchar                                  AS point_name,
    dv.name                                        AS device_name,
    dv.device_id                                   AS device_code,
    im.task_id                                     AS task_id,
    im.captured_at                                 AS captured_at,
    im.created_at                                  AS received_at,
    'unverified'::varchar                          AS time_quality,
    'server'::varchar                              AS time_source,
    im.file_size                                   AS file_size,
    im.filename                                    AS filename,
    'unknown'::varchar                             AS filename_encoding,
    'image/jpeg'::varchar                          AS mime,
    (im.thumbnail_url IS NOT NULL)                  AS has_thumbnail,
    CASE WHEN im.task_id IS NULL THEN 'unconfirmed' ELSE 'linked' END AS classification
FROM images im
LEFT JOIN devices dv ON dv.id = im.device_id
LEFT JOIN greenhouses gh ON gh.id = im.greenhouse_id
WHERE NOT EXISTS (SELECT 1 FROM photo_catalog_deletions x WHERE x.source='robot' AND x.photo_id=im.id)
"""


def _build_where(greenhouse_id, device_id, source, classification, start, end, keyword):
    where, params = [], {}
    if greenhouse_id:
        where.append("greenhouse_id = :gh")
        params["gh"] = greenhouse_id
    if device_id:
        where.append("device_code = :dev")
        params["dev"] = device_id
    if source and source != "all":
        where.append("source = :src")
        params["src"] = source
    if classification != "all":
        where.append("classification = :cls")
        params["cls"] = classification
    if start:
        where.append("COALESCE(captured_at, received_at) >= :st")
        params["st"] = start
    if end:
        where.append("COALESCE(captured_at, received_at) <= :en")
        params["en"] = end
    if keyword:
        where.append("(filename ILIKE :kw OR device_name ILIKE :kw)")
        params["kw"] = "%" + keyword + "%"
    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    return where_sql, params


@router.get("/options")
async def catalog_options(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    check_permission(user, "view_data")

    ghs = (await db.execute(text(
        "SELECT id, name FROM greenhouses WHERE is_active = true ORDER BY name"
    ))).mappings().all()

    cams = (await db.execute(text(
        "SELECT d.device_id, d.name, d.greenhouse_id, g.name AS greenhouse_name "
        "FROM devices d LEFT JOIN greenhouses g ON g.id = d.greenhouse_id "
        "WHERE d.device_type = 'CAMERA' ORDER BY d.name"
    ))).mappings().all()

    robots = (await db.execute(text(
        "SELECT d.device_id, d.name, d.greenhouse_id, g.name AS greenhouse_name "
        "FROM devices d LEFT JOIN greenhouses g ON g.id = d.greenhouse_id "
        "WHERE d.device_type = 'ROBOT' ORDER BY d.name"
    ))).mappings().all()

    # 两类照片各有多少，用于入口页签显示数量
    counts = (await db.execute(text(
        "SELECT 'camera' AS s, count(*) FROM camera_photos cp WHERE NOT EXISTS (SELECT 1 FROM photo_catalog_deletions x WHERE x.source='camera' AND x.photo_id=cp.id) "
        "UNION ALL SELECT 'robot', count(*) FROM images im WHERE NOT EXISTS (SELECT 1 FROM photo_catalog_deletions x WHERE x.source='robot' AND x.photo_id=im.id)"
    ))).all()

    return {
        "greenhouses": [{"id": r["id"], "name": r["name"]} for r in ghs],
        "cameras": [{"device_id": r["device_id"], "name": r["name"],
                     "greenhouse_id": r["greenhouse_id"],
                     "greenhouse_name": r["greenhouse_name"]} for r in cams],
        "robots": [{"device_id": r["device_id"], "name": r["name"],
                    "greenhouse_id": r["greenhouse_id"],
                    "greenhouse_name": r["greenhouse_name"]} for r in robots],
        "points": [],
        "counts": {s: n for s, n in counts},
    }


@router.get("/cadence")
async def catalog_cadence(
    greenhouse_id: Optional[str] = Query(None),
    device_id: Optional[str] = Query(None),
    source: Optional[str] = Query(None, pattern="^(robot|camera|all)$"),
    start: Optional[datetime] = Query(None),
    end: Optional[datetime] = Query(None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """拍摄情况：按小时分布 + 缺口分析。

    这是"有没有漏拍"的唯一数据来源。回答三件事：
      1) 每个小时实际收到几张（按小时聚合）
      2) 观测到的拍摄间隔是多少（从数据推断，不是读配置）
      3) 哪些时段出现异常间隔（可能漏拍）
    """
    check_permission(user, "view_data")

    where_sql, params = _build_where(greenhouse_id, device_id, source, "all", start, end, None)
    # 缺口分析只对相机有意义（机器人是任务触发，无固定节奏）
    if not source:
        where_sql += (" AND " if where_sql else " WHERE ") + "source = 'camera'"

    base = f"SELECT * FROM ({_UNION_SQL}) u{where_sql}"

    # 按小时聚合
    hourly = (await db.execute(text(
        f"SELECT EXTRACT(HOUR FROM COALESCE(captured_at, received_at))::int AS h, "
        f"count(*) AS n FROM ({base}) c GROUP BY 1 ORDER BY 1"
    ), params)).all()

    buckets = {int(h): int(n) for h, n in hourly}

    # 观测到的间隔中位数（排除过大间隔，避免被缺口带偏）
    gaps = (await db.execute(text(
        f"""
        WITH d AS (
          SELECT COALESCE(captured_at, received_at) AS t,
                 COALESCE(captured_at, received_at)
                   - lag(COALESCE(captured_at, received_at))
                     OVER (ORDER BY COALESCE(captured_at, received_at)) AS gap
          FROM ({base}) c
        )
        SELECT round(EXTRACT(EPOCH FROM gap))::int AS g, count(*) AS n
        FROM d WHERE gap IS NOT NULL AND EXTRACT(EPOCH FROM gap) BETWEEN 1 AND {OBSERVED_INTERVAL * 3}
        GROUP BY 1 ORDER BY 2 DESC LIMIT 1
        """
    ), params)).first()
    observed_interval = int(gaps[0]) if gaps else None

    # 缺口：间隔超过阈值的时段
    holes = (await db.execute(text(
        f"""
        WITH d AS (
          SELECT COALESCE(captured_at, received_at) AS t,
                 COALESCE(captured_at, received_at)
                   - lag(COALESCE(captured_at, received_at))
                     OVER (ORDER BY COALESCE(captured_at, received_at)) AS gap
          FROM ({base}) c
        )
        SELECT t AS resume_at, round(EXTRACT(EPOCH FROM gap))::int AS gap_s
        FROM d WHERE gap IS NOT NULL AND EXTRACT(EPOCH FROM gap) > {GAP_THRESHOLD}
        ORDER BY t
        """
    ), params)).mappings().all()

    total = (await db.execute(text(f"SELECT count(*) FROM ({base}) c"), params)).scalar() or 0

    return {
        "hourly": [{"hour": h, "count": buckets.get(h, 0)} for h in range(24)],
        "total": total,
        "observed_interval_seconds": observed_interval,
        # 关键：说明这个节奏是怎么来的。没有配置就是没有，不假装有。
        "interval_source": "observed" if observed_interval else "unknown",
        "has_schedule_config": False,
        "gaps": [{"resume_at": r["resume_at"].isoformat() if r["resume_at"] else None,
                  "gap_seconds": r["gap_s"],
                  "missing_estimate": max(0, round(r["gap_s"] / OBSERVED_INTERVAL) - 1)
                  } for r in holes],
        # 平台没有拍摄计划配置，所以不给出"应拍数量"，也不编造缺拍结论。
        # 只报"观测到的节奏"和"实际缺口"，让用户自己判断。
        "note": (
            "平台未配置相机拍摄计划，因此不提供「应拍数量」。"
            "下列节奏为从历史数据观测所得，仅供参考。"
        ),
    }


@router.get("")
async def list_catalog(
    greenhouse_id: Optional[str] = Query(None),
    device_id: Optional[str] = Query(None),
    source: Optional[str] = Query(None, pattern="^(robot|camera|all)$"),
    classification: str = Query("all", pattern="^(all|linked|unconfirmed)$"),
    start: Optional[datetime] = Query(None),
    end: Optional[datetime] = Query(None),
    keyword: Optional[str] = Query(None),
    order: str = Query("newest", pattern="^(newest|oldest)$"),
    page: int = Query(1, ge=1),
    page_size: int = Query(24, ge=1, le=200),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """统一照片档案。返回的统计字段明确区分三种口径。"""
    check_permission(user, "view_data")

    where_sql, params = _build_where(greenhouse_id, device_id, source,
                                     classification, start, end, keyword)
    order_sql = ("COALESCE(captured_at, received_at) DESC"
                 if order == "newest"
                 else "COALESCE(captured_at, received_at) ASC")
    base = f"SELECT * FROM ({_UNION_SQL}) u{where_sql}"

    total = (await db.execute(
        text(f"SELECT count(*) FROM ({base}) c"), params)).scalar() or 0

    rows = (await db.execute(
        text(f"{base} ORDER BY {order_sql} LIMIT :lim OFFSET :off"),
        {**params, "lim": page_size, "off": (page - 1) * page_size},
    )).mappings().all()

    # 口径二：今天（按平台时区）有多少张 —— 与 total 区分开，避免混淆
    today = (await db.execute(text(
        f"SELECT count(*) FROM ({base}) c "
        f"WHERE COALESCE(captured_at, received_at) >= date_trunc('day', now())"
    ), params)).scalar() or 0

    items = []
    for r in rows:
        items.append({
            "id": r["id"],
            "source": r["source"],
            "greenhouse_id": r["greenhouse_id"],
            "greenhouse_name": r["greenhouse_name"],
            "point_name": r["point_name"],
            "device_name": r["device_name"],
            "device_code": r["device_code"],
            "task_id": r["task_id"],
            "captured_at": r["captured_at"].isoformat() if r["captured_at"] else None,
            "received_at": r["received_at"].isoformat() if r["received_at"] else None,
            "capture_time_source": r["time_source"],
            "time_quality": r["time_quality"],
            "file_size": r["file_size"],
            "filename": r["filename"],
            "filename_encoding": r["filename_encoding"],
            "classification": r["classification"],
            "has_thumbnail": r["has_thumbnail"],
            "thumbnail_url": f"/api/v1/photo-catalog/{r['source']}/{r['id']}/thumbnail",
            "storage_url": f"/api/v1/photo-catalog/{r['source']}/{r['id']}/original",
        })

    pages = (total + page_size - 1) // page_size
    return {
        "items": items,
        # 三个口径，命名直白，前端直接显示，不再自己算
        "total": total,                    # 筛选结果总数
        "today_count": today,              # 其中今天的
        "page_count": len(items),          # 当前显示
        "page": page,
        "page_size": page_size,
        "pages": pages,
        "range_start": (page - 1) * page_size + 1 if total else 0,
        "range_end": (page - 1) * page_size + len(items),
    }


@router.get("/{source}/{photo_id}/thumbnail")
async def catalog_thumbnail(
    source: str,
    photo_id: str,
    w: int = Query(320, ge=64, le=1280),
    token: str = Query(None),
    authorization: str = Header(None, description="Bearer <token>；<img> 用 ?token="),
    db: AsyncSession = Depends(get_db),
):
    await _require_image_user(db, token, authorization)
    await require_visible(db, source, photo_id)
    if source not in ("camera", "robot"):
        raise HTTPException(status_code=400, detail="source 必须是 camera 或 robot")

    if source == "robot":
        row = (await db.execute(
            text("SELECT thumbnail_url, storage_url FROM images WHERE id = :pid"),
            {"pid": photo_id})).mappings().first()
        if not row:
            raise HTTPException(status_code=404, detail="照片不存在")
        raise HTTPException(status_code=307, detail=row["thumbnail_url"] or row["storage_url"])

    cache = os.path.join(CAMERA_THUMB_DIR, photo_id + ".jpg")
    if os.path.exists(cache):
        with open(cache, "rb") as f:
            return Response(content=f.read(), media_type="image/jpeg",
                            headers={"Cache-Control": "private, max-age=300"})
    body = await _fetch_local(f"/photos/{photo_id}/thumbnail?w={w}")
    if body is None:
        raise HTTPException(status_code=503, detail="缩略图暂不可用")
    return Response(content=body, media_type="image/jpeg",
                    headers={"Cache-Control": "private, max-age=300"})


@router.get("/{source}/{photo_id}/original")
async def catalog_original(
    source: str,
    photo_id: str,
    token: str = Query(None),
    authorization: str = Header(None, description="Bearer <token>；<img> 用 ?token="),
    db: AsyncSession = Depends(get_db),
):
    await _require_image_user(db, token, authorization)
    await require_visible(db, source, photo_id)
    if source == "camera":
        body = await _fetch_local(f"/photos/{photo_id}/original")
        if body is None:
            raise HTTPException(status_code=503,
                                detail="原图保存在本地照片服务器，当前不可达")
        return Response(content=body, media_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=60"})

    row = (await db.execute(
        text("SELECT storage_url FROM images WHERE id = :pid"),
        {"pid": photo_id})).mappings().first()
    if not row:
        raise HTTPException(status_code=404, detail="照片不存在")
    raise HTTPException(status_code=307, detail=row["storage_url"])


async def _require_image_user(db, token, authorization):
    from app.core.redis import get_redis
    from app.core.database import AsyncSessionLocal
    from app.models.models import User as _U

    if authorization and authorization.startswith("Bearer "):
        tk = authorization.split(" ", 1)[1]
    elif token:
        tk = token
    else:
        raise HTTPException(status_code=401, detail="需要登录")
    redis = await get_redis()
    uid = await redis.get(f"auth:token:{tk}")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 无效或已过期")
    async with AsyncSessionLocal() as _db:
        u = await _db.get(_U, uid)
    if not u or not u.is_active:
        raise HTTPException(status_code=401, detail="用户不存在或已禁用")
    return u


async def _fetch_local(path: str):
    if not LOCAL_PHOTO_BASE:
        return None
    try:
        import httpx
        hdrs = {}
        k = _sync_key()
        if k:
            hdrs["X-Sync-Key"] = k
        async with httpx.AsyncClient(timeout=15.0) as c:
            r = await c.get(LOCAL_PHOTO_BASE + path, headers=hdrs)
            if r.status_code != 200:
                return None
            return r.content
    except Exception:
        return None
