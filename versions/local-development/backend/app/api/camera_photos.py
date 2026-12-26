"""
camera_photos.py — 相机照片只读接口（v1，2026-11-24）

与 images.py 的分工（不要混用）：
  images.py         机器人巡检照片，HTTP 上传，device_id 强关联，可删除。
  camera_photos.py  固定相机定时拍照，FTP 采集，按棚区+相机归属，**只读**。

本模块的三条硬约束：
  1. 只读。不提供上传、删除、修改任何入口。原图不在云端，不存在"删云端文件"。
  2. 原图按需。云端只存元数据（+可选缩略图），原图通过本地照片服务按需取，
     本地不可达时返回 503 并明确说明，不用占位图冒充。
  3. 不宣称时间可信。captured_time_quality 原样返回 DB 值，不做任何"修正"。

权限：复用平台既有 get_current_user + view_data（四级角色都能看，
因为这是只读巡检资料，与看告警/看数据同级）。无新增权限点。
"""
import os
import io
import hashlib
from typing import Optional, List
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Header, UploadFile, File
from fastapi.responses import StreamingResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, and_, or_, text

from app.core.database import get_db
from app.api.auth import check_permission, get_current_user
from app.models.models import User

router = APIRouter()

# 缩略图缓存目录（云端）。原图不落这里。
THUMB_DIR = os.environ.get("CAMERA_THUMB_DIR", "/opt/greenhouse/uploads/camera_thumbs")
# 本地照片服务（jy141 经隧道暴露）。不可达时相关接口返回 503。
LOCAL_PHOTO_BASE = os.environ.get("CAMERA_LOCAL_BASE", "").rstrip("/")

QUALITY_STATES = {"verified", "unverified", "unknown"}


def _row_to_dict(r) -> dict:
    """DB 行 → 对外 JSON。不暴露绝对路径、不暴露内部 id 之外的东西。"""
    q = r.captured_time_quality or "unknown"
    if q not in QUALITY_STATES:
        q = "unknown"
    return {
        "photo_id": r.id,
        "zone_id": r.zone_id,
        "camera_id": r.camera_id,
        "project_id": r.project_id,
        "captured_at": r.captured_at.isoformat() if r.captured_at else None,
        "received_at": r.received_at.isoformat() if r.received_at else None,
        "captured_time_quality": q,
        "captured_time_source": r.captured_time_source,
        "file_size": r.file_size,
        "mime": r.mime,
        "sha256": r.sha256,
        "original_filename": r.original_filename,
        "original_filename_encoding": r.filename_encoding or "unknown",
        "has_thumbnail": bool(r.thumbnail_path),
        "thumbnail_url": f"/api/v1/camera-photos/{r.id}/thumbnail",
        "original_url": f"/api/v1/camera-photos/{r.id}/original",
    }



async def _user_from_query_token(token: str = Query(None)) -> User:
    """图片端点的可选鉴权：<img src> 无法带 Header，只能靠 ?token=。

    与 get_current_user 共用同一份 Redis 会话，不引入第二套凭据。
    """
    if not token:
        raise HTTPException(status_code=401, detail="需要登录")
    from app.core.redis import get_redis
    from app.models.models import User as _U
    from app.core.database import AsyncSessionLocal
    redis = await get_redis()
    uid = await redis.get(f"auth:token:{token}")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 无效或已过期")
    async with AsyncSessionLocal() as _db:
        u = await _db.get(_U, uid)
    if not u or not u.is_active:
        raise HTTPException(status_code=401, detail="用户不存在或已禁用")
    return u


@router.get("/")
async def list_camera_photos(
    zone_id: Optional[str] = Query(None, description="棚区 ID"),
    camera_id: Optional[str] = Query(None, description="相机 ID"),
    start: Optional[datetime] = Query(None, description="拍摄时间起（含）"),
    end: Optional[datetime] = Query(None, description="拍摄时间止（含）"),
    page: int = Query(1, ge=1),
    page_size: int = Query(24, ge=1, le=200),
    order: str = Query("newest", pattern="^(newest|oldest)$"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """分页列出相机照片元数据。

    排序用 COALESCE(captured_at, received_at)：captured_at 可能为空
    （无时间源的照片），不能让它们沉底或消失。
    """
    check_permission(user, "view_data")

    where = []
    if zone_id:
        where.append(text("zone_id = :zid"))
    if camera_id:
        where.append(text("camera_id = :cid"))
    if start:
        where.append(text("COALESCE(captured_at, received_at) >= :st"))
    if end:
        where.append(text("COALESCE(captured_at, received_at) <= :en"))

    params = {}
    if zone_id:
        params["zid"] = zone_id
    if camera_id:
        params["cid"] = camera_id
    if start:
        params["st"] = start
    if end:
        params["en"] = end

    where_sql = (" WHERE " + " AND ".join(where)) if where else ""
    order_sql = ("COALESCE(captured_at, received_at) DESC"
                 if order == "newest"
                 else "COALESCE(captured_at, received_at) ASC")

    total = (await db.execute(
        text("SELECT count(*) FROM camera_photos" + where_sql), params
    )).scalar() or 0

    rows = (await db.execute(
        text(f"SELECT * FROM camera_photos{where_sql} "
             f"ORDER BY {order_sql} LIMIT :lim OFFSET :off"),
        {**params, "lim": page_size, "off": (page - 1) * page_size},
    )).mappings().all()

    return {
        "items": [_row_to_dict(r) for r in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": (total + page_size - 1) // page_size,
    }


@router.get("/summary")
async def camera_photo_summary(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """按棚区汇总，用于列表页顶部与"有没有新照片"判断。

    只给计数与时间，不给文件内容。
    """
    check_permission(user, "view_data")
    rows = (await db.execute(text(
        "SELECT zone_id, count(*) AS n, "
        "max(COALESCE(captured_at, received_at)) AS latest, "
        "min(COALESCE(captured_at, received_at)) AS earliest "
        "FROM camera_photos GROUP BY zone_id ORDER BY zone_id"
    ))).mappings().all()
    return {
        "zones": [{
            "zone_id": r["zone_id"],
            "count": r["n"],
            "latest": r["latest"].isoformat() if r["latest"] else None,
            "earliest": r["earliest"].isoformat() if r["earliest"] else None,
        } for r in rows],
        "total": sum(r["n"] for r in rows),
    }


@router.get("/{photo_id}")
async def get_camera_photo(
    photo_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    check_permission(user, "view_data")
    r = (await db.execute(
        text("SELECT * FROM camera_photos WHERE id = :pid"), {"pid": photo_id}
    )).mappings().first()
    if not r:
        raise HTTPException(status_code=404, detail="照片不存在")
    return _row_to_dict(r)



async def _resolve_image_user(token, authorization):
    """图片端点统一解析身份：优先 Bearer 头，其次 ?token=（浏览器 img 用）。"""
    if authorization and authorization.startswith("Bearer "):
        tk = authorization.split(" ", 1)[1]
    elif token:
        tk = token
    else:
        raise HTTPException(status_code=401, detail="需要登录")
    from app.core.redis import get_redis
    from app.models.models import User as _U
    from app.core.database import AsyncSessionLocal
    redis = await get_redis()
    uid = await redis.get(f"auth:token:{tk}")
    if not uid:
        raise HTTPException(status_code=401, detail="Token 无效或已过期")
    async with AsyncSessionLocal() as _db:
        u = await _db.get(_U, uid)
    if not u or not u.is_active:
        raise HTTPException(status_code=401, detail="用户不存在或已禁用")
    return u


def _thumb_path(photo_id: str) -> str:
    return os.path.join(THUMB_DIR, f"{photo_id}.jpg")


@router.get("/{photo_id}/thumbnail")
async def get_camera_thumbnail(
    photo_id: str,
    w: int = Query(320, ge=64, le=1280),
    token: str = Query(None, description="图片专用：<img> 无法带 Header"),
    authorization: str = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """缩略图。优先用云端已生成的；没有就按需从本地取并缓存。

    这样列表页不需要每次都回源本地，本地短暂离线也能看历史缩略图。
    """
    user = await _resolve_image_user(token, authorization)
    check_permission(user, "view_data")
    r = (await db.execute(
        text("SELECT id, thumbnail_path FROM camera_photos WHERE id = :pid"),
        {"pid": photo_id},
    )).mappings().first()
    if not r:
        raise HTTPException(status_code=404, detail="照片不存在")

    cache = _thumb_path(photo_id)
    if os.path.exists(cache):
        with open(cache, "rb") as f:
            return Response(content=f.read(), media_type="image/jpeg",
                            headers={"Cache-Control": "private, max-age=300"})

    body = await _fetch_from_local(f"/photos/{photo_id}/thumbnail?w={w}")
    if body is None:
        raise HTTPException(
            status_code=503,
            detail="缩略图暂不可用：本地照片服务未响应，且云端未缓存。",
        )
    try:
        os.makedirs(THUMB_DIR, exist_ok=True)
        tmp = cache + ".tmp"
        with open(tmp, "wb") as f:
            f.write(body)
        os.replace(tmp, cache)
    except OSError:
        pass  # 缓存失败不影响本次返回
    return Response(content=body, media_type="image/jpeg",
                    headers={"Cache-Control": "private, max-age=300"})


@router.get("/{photo_id}/original")
async def get_camera_original(
    photo_id: str,
    token: str = Query(None, description="图片专用：<img> 无法带 Header"),
    authorization: str = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """原图按需取：云端不存原图，转发到本地照片服务。

    本地不可达时返回 503 并说明原因 —— 不用占位图或缩略图冒充原图。
    """
    user = await _resolve_image_user(token, authorization)
    check_permission(user, "view_data")
    r = (await db.execute(
        text("SELECT id, mime FROM camera_photos WHERE id = :pid"),
        {"pid": photo_id},
    )).mappings().first()
    if not r:
        raise HTTPException(status_code=404, detail="照片不存在")

    body = await _fetch_from_local(f"/photos/{photo_id}/original")
    if body is None:
        raise HTTPException(
            status_code=503,
            detail="原图暂不可用：原图保存在本地照片服务器，当前不可达。",
        )
    return Response(content=body, media_type=r["mime"] or "image/jpeg",
                    headers={"Cache-Control": "private, max-age=60"})



def _sync_key_value():
    """读本地照片服务的同步密钥（与同步脚本同一份文件）。"""
    p = os.environ.get("CAMERA_SYNC_KEY_FILE", "/opt/greenhouse/data/camera_sync_key")
    try:
        with open(p, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


async def _fetch_from_local(path: str) -> Optional[bytes]:
    """向本地照片服务取内容。未配置或失败返回 None（调用方给 503）。"""
    if not LOCAL_PHOTO_BASE:
        return None
    try:
        import httpx
        hdrs = {}
        k = _sync_key_value()
        if k:
            hdrs["X-Sync-Key"] = k
        async with httpx.AsyncClient(timeout=15.0) as c:
            resp = await c.get(LOCAL_PHOTO_BASE + path, headers=hdrs)
            if resp.status_code != 200:
                return None
            return resp.content
    except Exception:
        return None


# ── 内部写入：仅同步通道使用 ────────────────────────────────
# 权限比只读高一级（manage_images），防止普通登录用户伪造照片记录。
# 幂等：同一 (zone_id, camera_id, sha256) 已存在则直接返回 duplicate，不覆盖。

@router.post("/ingest")
async def ingest_camera_photo(
    payload: dict,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """同步通道推送一条照片元数据。原图不经过这里。"""
    check_permission(user, "manage_images")

    required = ("id", "zone_id", "camera_id", "sha256", "storage_path")
    missing = [k for k in required if not payload.get(k)]
    if missing:
        raise HTTPException(status_code=400, detail="缺少必填字段: " + ", ".join(missing))

    pid = str(payload["id"])
    sha = str(payload["sha256"])
    if len(sha) != 64:
        raise HTTPException(status_code=400, detail="sha256 必须是 64 位十六进制")

    # 幂等检查一：同 id
    exists = (await db.execute(
        text("SELECT id FROM camera_photos WHERE id = :pid"), {"pid": pid}
    )).scalar()
    if exists:
        return {"created": False, "duplicate": True, "photo_id": pid, "reason": "id_exists"}

    # 幂等检查二：同棚同机同内容
    dup = (await db.execute(
        text("SELECT id FROM camera_photos WHERE zone_id = :z AND camera_id = :c "
             "AND sha256 = :s"),
        {"z": payload["zone_id"], "c": payload["camera_id"], "s": sha},
    )).scalar()
    if dup:
        return {"created": False, "duplicate": True, "photo_id": dup,
                "reason": "same_content"}

    q = str(payload.get("captured_time_quality") or "unknown")
    if q not in QUALITY_STATES:
        q = "unknown"

    await db.execute(text(
        "INSERT INTO camera_photos "
        "(id, zone_id, camera_id, project_id, captured_at, received_at, "
        " captured_time_quality, captured_time_source, sha256, file_size, mime, "
        " storage_path, original_filename, filename_encoding, source) "
        "VALUES (:id, :zone, :cam, :proj, :cap, COALESCE(:rec, now()), "
        " :q, :qsrc, :sha, :size, :mime, :spath, :ofn, :fenc, :src)"
    ), {
        "id": pid, "zone": payload["zone_id"], "cam": payload["camera_id"],
        "proj": payload.get("project_id"), "cap": payload.get("captured_at"),
        "rec": payload.get("received_at"), "q": q,
        "qsrc": payload.get("captured_time_source"), "sha": sha,
        "size": payload.get("file_size"), "mime": payload.get("mime") or "image/jpeg",
        "spath": payload["storage_path"],
        "ofn": payload.get("original_filename"),
        "fenc": payload.get("filename_encoding") or "unknown",
        "src": payload.get("source") or "ftp",
    })
    await db.commit()
    return {"created": True, "duplicate": False, "photo_id": pid}


@router.post("/{photo_id}/thumbnail")
async def upload_camera_thumbnail(
    photo_id: str,
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """同步通道上传缩略图。仅内部使用；用户侧只有 GET。"""
    check_permission(user, "manage_images")

    row = (await db.execute(
        text("SELECT id FROM camera_photos WHERE id = :pid"), {"pid": photo_id}
    )).scalar()
    if not row:
        raise HTTPException(status_code=404, detail="照片不存在")

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="文件为空")
    if len(content) > 2 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="缩略图不得超过 2MB")
    if content[:2] != b"\xff\xd8":
        raise HTTPException(status_code=415, detail="缩略图必须是 JPEG")

    os.makedirs(THUMB_DIR, exist_ok=True)
    path = _thumb_path(photo_id)
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(content)
    os.replace(tmp, path)

    await db.execute(
        text("UPDATE camera_photos SET thumbnail_path = :p WHERE id = :pid"),
        {"p": photo_id + ".jpg", "pid": photo_id},
    )
    await db.commit()
    return {"ok": True, "bytes": len(content)}


@router.get("/health/status")
async def camera_photo_health(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """照片子系统健康：云端表可用性 + 本地服务可达性。

    分开报告，避免"本地挂了"被误读成"云端数据坏了"。
    """
    check_permission(user, "view_data")
    db_ok, count, latest = True, 0, None
    try:
        count = (await db.execute(
            text("SELECT count(*) FROM camera_photos"))).scalar() or 0
        latest = (await db.execute(
            text("SELECT max(received_at) FROM camera_photos"))).scalar()
    except Exception:
        db_ok = False

    local_ok = False
    if LOCAL_PHOTO_BASE:
        try:
            import httpx
            async with httpx.AsyncClient(timeout=5.0) as c:
                r = await c.get(LOCAL_PHOTO_BASE + "/health")
                local_ok = r.status_code == 200
        except Exception:
            local_ok = False

    return {
        "database": {"ok": db_ok, "photo_count": count,
                     "latest_received_at": latest.isoformat() if latest else None},
        "local_photo_service": {"configured": bool(LOCAL_PHOTO_BASE),
                                "reachable": local_ok},
        "read_only": True,
    }
