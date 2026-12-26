# telemetry.py
from app.api.auth import get_current_user
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, and_, text
from typing import List, Optional
from datetime import datetime, timedelta, timezone

from app.core.database import get_db
from app.core.company_scope import company_filter, is_platform, can_access_company, resolve_company_id
from app.models.models import Greenhouse, User
from app.models.models import Telemetry, Device, TelemetryTimeMeta
from app.schemas.schemas import TelemetryResponse

router = APIRouter()

# ── 2026-11-20 阶段一：历史能力对齐 ────────────────────────────────
# 原 hours 上限 168h(7天)，但前端数据中心提供 30/90 天选项 → 请求必然 422。
# 现放开到 90 天；超过逐点上线的量级改用 /series 聚合，避免一次拉数万条。
MAX_HOURS = 2160          # 90 天，与前端 30/90 天选项对齐
MAX_LIMIT = 5000          # 单次逐点返回上限（前端 greenhouseView 现传 5000）
SERIES_MAX_POINTS = 1200  # 聚合序列点数上限（前端 SVG 可渲染量级）
SERIES_METRICS = (
    "temperature", "humidity", "co2_level", "light_intensity",
    "soil_temperature", "soil_moisture", "soil_ec", "ph_value",
    "soil_nitrogen", "soil_phosphorus", "soil_potassium",
    "pressure", "battery_level",
)


async def _resolve_scope(db: AsyncSession, user, device_id: Optional[str]):
    """解析设备过滤；返回 (device_pk, not_found)。

    not_found=True 表示请求的设备不存在 → 调用方必须返回空结果，
    绝不能退化为不带设备条件的全量查询（会串出他司数据）。
    """
    if not device_id:
        return None, False
    dev = await db.execute(select(Device).where(Device.device_id == device_id))
    device = dev.scalar_one_or_none()
    if not device:
        return None, True
    return device.id, False


@router.get("/", response_model=List[TelemetryResponse])
async def list_telemetry(
    device_id: Optional[str] = Query(None),
    greenhouse_id: Optional[str] = Query(None),
    hours: int = Query(default=24, ge=1, le=MAX_HOURS),
    skip: int = 0, limit: int = Query(default=500, ge=1, le=MAX_LIMIT),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    # 窗口语义: hours 按"入库时间 created_at"过滤(断网补传的老样本按接收时间落窗),
    # 排序按 timestamp; 采样时间看 sampled_at(时间不可信时为 NULL, 前端显示"缺测时间")。
    # 注意: 本端点返回 window 内的**前 limit 条**(按 timestamp 倒序)，不保证覆盖全窗口；
    # 需要总量/截断信息请用 /stats，需要覆盖整个窗口请用 /series。
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    conditions = [Telemetry.created_at >= since]
    device_pk, not_found = await _resolve_scope(db, user, device_id)
    if not_found:
        return []
    if device_pk is not None:
        conditions.append(Telemetry.device_id == device_pk)
    if greenhouse_id:
        conditions.append(Telemetry.greenhouse_id == greenhouse_id)
    stmt = select(Telemetry).where(and_(*conditions))
    if not is_platform(user):
        stmt = stmt.join(Greenhouse, Telemetry.greenhouse_id == Greenhouse.id).where(
            company_filter(user, Greenhouse.company_id))
    result = await db.execute(
        stmt.order_by(Telemetry.timestamp.desc()).offset(skip).limit(limit)
    )
    return result.scalars().all()


@router.get("/stats")
async def telemetry_stats(
    device_id: Optional[str] = Query(None),
    greenhouse_id: Optional[str] = Query(None),
    hours: int = Query(default=24, ge=1, le=MAX_HOURS),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """窗口内记录总量与真实数据跨度。

    用途：让前端能如实说明"本窗口共 N 条 / 已显示 M 条"，不再让
    limit 截断被误认为历史完整。只读聚合，不改任何数据。
    """
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    device_pk, not_found = await _resolve_scope(db, user, device_id)
    empty = {"total": 0, "first_ts": None, "last_ts": None, "hours": hours,
             "sample_time_available": False}
    if not_found:
        return empty

    where = ["t.created_at >= :since"]
    params = {"since": since}
    if device_pk is not None:
        where.append("t.device_id = :devpk")
        params["devpk"] = device_pk
    if greenhouse_id:
        where.append("t.greenhouse_id = :ghid")
        params["ghid"] = greenhouse_id
    join = ""
    if not is_platform(user):
        # 与 company_scope.company_filter 同语义：company_id = 本公司 OR IS NULL（NULL 视为默认公司），
        # 不能只判等，否则会漏掉历史 NULL 行。
        join = "JOIN greenhouses g ON g.id = t.greenhouse_id"
        where.append("(g.company_id = :cid OR g.company_id IS NULL)")
        params["cid"] = resolve_company_id(user)

    sql = f"""
        SELECT count(*) AS total,
               min(t.timestamp) AS first_ts,
               max(t.timestamp) AS last_ts,
               count(t.sampled_at) AS sampled_count
        FROM telemetry t {join}
        WHERE {' AND '.join(where)}
    """
    row = (await db.execute(text(sql), params)).first()
    total = int(row[0] or 0)
    sampled = int(row[3] or 0)
    ratio = (sampled / total) if total else 0.0
    return {
        "total": total,
        "first_ts": row[1].isoformat() if row[1] else None,
        "last_ts": row[2].isoformat() if row[2] else None,
        "hours": hours,
        # 采样时间可信度：只有"多数记录"带真实采样时间才算可信。
        # 原实现只看 >0，实测 20661 条里仅 6 条（0.03%）也会被判可信，属误导。
        "sampled_count": sampled,
        "sampled_ratio": round(ratio, 4),
        "sample_time_available": ratio >= 0.5,
    }


@router.get("/series")
async def telemetry_series(
    device_id: Optional[str] = Query(None),
    greenhouse_id: Optional[str] = Query(None),
    hours: int = Query(default=24, ge=1, le=MAX_HOURS),
    bucket_seconds: int = Query(default=0, ge=0, le=86400),
    metrics: Optional[str] = Query(None, description="逗号分隔指标名，默认全部"),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """按时间桶聚合的遥测序列（长周期/大数据量用）。

    设计要点（对应方案 3.2）：
      * **保留极值**：每桶返回 min/max/avg/count，降采样不丢峰值；
      * 如实返回 total/returned_buckets/真实跨度，截断有据可查；
      * bucket_seconds=0 时按窗口自动选桶，保证点数 ≤ SERIES_MAX_POINTS；
      * 只读聚合，不改原始记录；原始数据另用 / 端点分页取得。
    """
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    device_pk, not_found = await _resolve_scope(db, user, device_id)
    if not_found:
        return {"bucket_seconds": 0, "hours": hours, "total_records": 0,
                "returned_buckets": 0, "first_ts": None, "last_ts": None,
                "sample_time_available": False, "points": []}

    want = [m.strip() for m in (metrics.split(",") if metrics else []) if m.strip()]
    if not want:
        want = list(SERIES_METRICS)
    bad = [m for m in want if m not in SERIES_METRICS]
    if bad:
        raise HTTPException(status_code=400, detail=f"unknown metric(s): {bad}")

    # 自动选桶：目标点数不超过上限
    if bucket_seconds <= 0:
        bucket_seconds = max(60, int(hours * 3600 / SERIES_MAX_POINTS))
        bucket_seconds = min(bucket_seconds, 86400)

    where = ["t.created_at >= :since"]
    params = {"since": since, "bucket": bucket_seconds}
    if device_pk is not None:
        where.append("t.device_id = :devpk")
        params["devpk"] = device_pk
    if greenhouse_id:
        where.append("t.greenhouse_id = :ghid")
        params["ghid"] = greenhouse_id
    join = ""
    if not is_platform(user):
        join = "JOIN greenhouses g ON g.id = t.greenhouse_id"
        where.append("(g.company_id = :cid OR g.company_id IS NULL)")
        params["cid"] = resolve_company_id(user)

    metric_cols = ", ".join(
        f"min(t.{m}) AS {m}_min, max(t.{m}) AS {m}_max, avg(t.{m}) AS {m}_avg"
        for m in want
    )
    sql = f"""
        SELECT to_timestamp(floor(extract(epoch FROM t.timestamp) / :bucket) * :bucket)
                 AS bucket_ts,
               count(*) AS n,
               count(t.sampled_at) AS sampled_n,
               {metric_cols}
        FROM telemetry t {join}
        WHERE {' AND '.join(where)}
        GROUP BY 1
        ORDER BY 1
    """
    rows = (await db.execute(text(sql), params)).fetchall()

    points = []
    for r in rows:
        m = r._mapping
        pt = {"t": m["bucket_ts"].isoformat(), "n": int(m["n"]),
              "sampled_n": int(m["sampled_n"])}
        for name in want:
            mn, mx, av = m[f"{name}_min"], m[f"{name}_max"], m[f"{name}_avg"]
            if mn is None and mx is None:
                pt[name] = None
            else:
                pt[name] = {
                    "min": float(mn) if mn is not None else None,
                    "max": float(mx) if mx is not None else None,
                    "avg": round(float(av), 2) if av is not None else None,
                }
        points.append(pt)

    total = sum(p["n"] for p in points)
    sampled_any = any(p["sampled_n"] > 0 for p in points)
    return {
        "bucket_seconds": bucket_seconds,
        "hours": hours,
        "total_records": total,
        "returned_buckets": len(points),
        "max_points": SERIES_MAX_POINTS,
        "truncated": False,   # 聚合覆盖整个窗口，不截断；桶数受自动选桶保证
        "first_ts": points[0]["t"] if points else None,
        "last_ts": points[-1]["t"] if points else None,
        "sample_time_available": sampled_any,
        "points": points,
    }


@router.get("/latest/{device_id}")
async def get_latest(device_id: str, db: AsyncSession = Depends(get_db),
                     user: User = Depends(get_current_user)):
    """设备最新一条遥测。

    2026-10-29 修复：原来这个接口**完全没有鉴权**（未登录可查任意设备最新数据，
    也没有公司过滤）。现在：
      * 必须登录；
      * 设备不存在 / 未挂棚室 / 棚室不属于本公司 → 一律 404（不泄露设备存在性）；
      * 平台运营放行（沿用跨公司惯例）。
    """
    dev = await db.execute(select(Device).where(Device.device_id == device_id))
    device = dev.scalar_one_or_none()
    if not device:
        raise HTTPException(status_code=404, detail="device not found")
    if not is_platform(user):
        if not device.greenhouse_id:
            raise HTTPException(status_code=404, detail="device not found")
        gh = await db.get(Greenhouse, device.greenhouse_id)
        if not gh or not can_access_company(user, gh.company_id):
            raise HTTPException(status_code=404, detail="device not found")
    result = await db.execute(
        select(Telemetry).where(Telemetry.device_id == device.id)
        .order_by(Telemetry.timestamp.desc()).limit(1)
    )
    t = result.scalar_one_or_none()
    return TelemetryResponse.model_validate(t) if t else {}


# ── 2026-11-21 性能：逐点精简端点 /lite ────────────────────────────
# 前端趋势图只用数值字段+timestamp，不需要 raw_data（单条约790字节，
# 24h×2143条=2.6MB/棚）。本端点与 / 使用相同窗口/鉴权/排序/分页语义，
# 仅裁剪返回列，逐点数据真实值与缺口判定完全一致。
LITE_COLS = (
    "id", "device_id", "greenhouse_id", "timestamp", "msg_id",
    "sampled_at", "time_quality", "temperature", "humidity",
    "co2_level", "light_intensity", "soil_temperature", "soil_moisture",
    "soil_ec", "ph_value", "created_at",
)


@router.get("/lite", response_model=List[dict])
async def telemetry_lite(
    device_id: Optional[str] = Query(None),
    greenhouse_id: Optional[str] = Query(None),
    hours: int = Query(default=24, ge=1, le=MAX_HOURS),
    skip: int = 0, limit: int = Query(default=5000, ge=1, le=MAX_LIMIT),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """逐点精简历史：与 / 相同的窗口(created_at)、排序(timestamp desc)、
    分页(skip/limit)与数据范围(公司隔离)，只去掉前端不用的大字段。"""
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    conditions = [Telemetry.created_at >= since]
    device_pk, not_found = await _resolve_scope(db, user, device_id)
    if not_found:
        return []
    if device_pk is not None:
        conditions.append(Telemetry.device_id == device_pk)
    if greenhouse_id:
        conditions.append(Telemetry.greenhouse_id == greenhouse_id)
    cols = ", ".join("t." + c for c in LITE_COLS)
    # Compact replay metadata; preserve original sample/receipt timestamps.
    cols += ", t.raw_data -> 'boot_id' AS boot_id, t.raw_data -> 'seq' AS seq, t.raw_data -> 'uptime_ms' AS uptime_ms"
    sql = f"SELECT {cols} FROM telemetry t"
    params = {"since": since}
    where = ["t.created_at >= :since"]
    if device_pk is not None:
        where.append("t.device_id = :devpk")
        params["devpk"] = device_pk
    if greenhouse_id:
        where.append("t.greenhouse_id = :ghid")
        params["ghid"] = greenhouse_id
    if not is_platform(user):
        sql += " JOIN greenhouses g ON t.greenhouse_id = g.id"
        where.append("(g.company_id = :cid OR g.company_id IS NULL)")
        params["cid"] = resolve_company_id(user)
    sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY t.timestamp DESC OFFSET :skip LIMIT :limit"
    params["skip"] = skip
    params["limit"] = limit
    rows = (await db.execute(text(sql), params)).fetchall()
    out = []
    for r in rows:
        m = r._mapping
        d = {}
        for c in LITE_COLS:
            v = m[c]
            d[c] = (v.isoformat().replace("+00:00", "Z") if hasattr(v, "isoformat") else v)
        for key in ("boot_id", "seq", "uptime_ms"):
            value = m[key]
            d[key] = value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None
        out.append(d)
    return out


# ── 2026-12-24 阶段D：时间依据查询（契约 jy.telemetry.time/1.0）──────
@router.get("/time-basis", response_model=List[dict])
async def telemetry_time_basis(
    device_id: Optional[str] = Query(None),
    greenhouse_id: Optional[str] = Query(None),
    hours: int = Query(default=24, ge=1, le=MAX_HOURS),
    skip: int = 0, limit: int = Query(default=1000, ge=1, le=MAX_LIMIT),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """排序展示时间 + 时间依据（新增端点，旧客户端不受影响）。

    - display_time：time_quality=1（device_utc）用采样时间；否则用接收时间，
      且 sample_time_source 如实标注（unknown/legacy），不冒充采样时间。
    - 数据来源：telemetry + telemetry_time_meta side-table 联查；
      meta 缺行（阶段D 前入库的历史数据）按 unknown 处理。
    """
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    device_pk, not_found = await _resolve_scope(db, user, device_id)
    if not_found:
        return []
    conditions = [Telemetry.created_at >= since]
    if device_pk is not None:
        conditions.append(Telemetry.device_id == device_pk)
    if greenhouse_id:
        conditions.append(Telemetry.greenhouse_id == greenhouse_id)
    stmt = select(Telemetry, TelemetryTimeMeta).outerjoin(
        TelemetryTimeMeta, TelemetryTimeMeta.telemetry_id == Telemetry.id)
    if not is_platform(user):
        stmt = stmt.join(Greenhouse, Telemetry.greenhouse_id == Greenhouse.id).where(
            company_filter(user, Greenhouse.company_id))
    rows = (await db.execute(
        stmt.where(and_(*conditions)).order_by(Telemetry.timestamp.desc()).offset(skip).limit(limit)
    )).all()
    out = []
    for t, meta in rows:
        source = meta.sample_time_source if meta else "unknown"
        if t.sampled_at is not None and t.time_quality == 1:
            display_time, sort_basis = t.sampled_at, "sampled_at"
        else:
            display_time, sort_basis = t.timestamp, "received_at"
        out.append({
            "telemetry_id": t.id,
            "msg_id": t.msg_id,
            "received_at": t.timestamp.isoformat().replace("+00:00", "Z") if t.timestamp else None,
            "sampled_at": t.sampled_at.isoformat().replace("+00:00", "Z") if t.sampled_at else None,
            "display_time": display_time.isoformat().replace("+00:00", "Z") if display_time else None,
            "sort_basis": sort_basis,
            "time_quality": t.time_quality,
            "sample_time_source": source,
            "boot_id": meta.boot_id if meta else None,
            "sample_seq": meta.sample_seq if meta else None,
            "sample_mono_ms": meta.sample_mono_ms if meta else None,
            "semantic_digest": meta.semantic_digest if meta else None,
        })
    return out
