"""
images.py — v7 图片上传 API
策略：图片不走MQTT，改为HTTP POST上传
支持：本地缓存队列 / 断点续传 / 批量上传 / 4G/WiFi分流标识
"""
import os
import logging
import uuid
import imghdr
from pathlib import PurePosixPath
import hashlib
import json
from typing import List, Optional
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, UploadFile, File, Query, Header
from fastapi.staticfiles import StaticFiles
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.core.database import get_db
from app.api.auth import check_permission, get_current_user
from app.core.config import settings
from app.core.company_scope import (
    can_access_company, company_filter, is_platform, get_robot_scoped,
)
from app.models.models import Image, Device, Greenhouse
from app.models.models import User
from app.schemas.schemas import ImageResponse

router = APIRouter()

ALLOWED_TYPES = {"jpeg", "png", "gif", "webp", "bmp"}
MAX_FILE_SIZE  = 20 * 1024 * 1024  # 20MB
logger = logging.getLogger(__name__)


def _safe_upload_path(url) -> Optional[str]:
    """把 storage_url/thumbnail_url 解析为 UPLOAD_DIR 内的绝对路径；越界返回 None。"""
    prefix = settings.UPLOAD_URL_PREFIX.rstrip("/") + "/"
    if not url or not isinstance(url, str) or not url.startswith(prefix):
        return None
    rel = PurePosixPath(url[len(prefix):])
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        return None
    base = os.path.realpath(settings.UPLOAD_DIR)
    fp = os.path.realpath(os.path.join(base, *rel.parts))
    return fp if os.path.commonpath([base, fp]) == base and fp != base else None


def ensure_dir(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    os.chmod(path, 0o755)
    return path


async def _scoped_upload_device(db, user, device_id):
    """2026-12-24 阶段B：按业务号解析设备并校验公司归属（上传/批量通道）。"""
    return await get_robot_scoped(db, user, device_id)


@router.post("/upload/{device_id}", response_model=ImageResponse)
async def upload_image(
    device_id:   str,
    user: User = Depends(get_current_user),
    file:        UploadFile = File(...),
    task_id:     Optional[str]   = Query(None),
    position_x:  Optional[float] = Query(None),
    position_y:  Optional[float] = Query(None),
    # 网络类型标识（机器人端传入：wifi / 4g / ethernet）
    network_type: Optional[str]  = Query(None, description="网络类型: wifi/ethernet/4g"),
    # 断点续传支持
    file_hash:   Optional[str]   = Query(None, description="文件MD5，用于去重"),
    db: AsyncSession = Depends(get_db),
):
    """
    图片 HTTP 上传接口（v7主要图片通道，替代MQTT图片传输）

    机器人端调用逻辑：
    - 4G网络：本地缓存，不上传
    - WiFi/有线：批量上传缓存中的图片
    """
    # 1. 验证设备
    # 2026-12-24 阶段B：设备公司归属校验（机器人上传账号须属于设备公司，见 FIELD_ACCEPTANCE）
    device = await _scoped_upload_device(db, user, device_id)
    if not device:
        raise HTTPException(
            status_code=404,
            detail=f"设备 '{device_id}' 未注册，请先注册设备"
        )

    # 2. 读取内容
    content = await file.read()
    if len(content) == 0:
        raise HTTPException(status_code=400, detail="文件为空")
    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(status_code=413, detail=f"文件过大（{len(content)//1024//1024}MB），限20MB")

    # 3. 断点续传：文件已存在则直接返回
    if file_hash:
        existing_url = await _find_by_hash(db, device.id, file_hash)
        if existing_url:
            # 已存在，返回已上传的记录
            img_result = await db.execute(
                select(Image).where(Image.device_id == device.id)
                .order_by(Image.created_at.desc()).limit(1)
            )
            existing_img = img_result.scalar_one_or_none()
            if existing_img:
                return existing_img

    # 4. 校验文件类型（用文件头魔数）
    img_type = imghdr.what(None, h=content)
    if img_type not in ALLOWED_TYPES:
        ct = (file.content_type or "").lower()
        if "image/" not in ct:
            raise HTTPException(
                status_code=415,
                detail=f"不支持的文件类型（{img_type or file.content_type}），请上传图片"
            )
        img_type = "jpeg"

    # 5. 保存文件
    ext       = {"jpeg":"jpg","png":"png","gif":"gif","webp":"webp","bmp":"bmp"}.get(img_type,"jpg")
    filename  = f"{uuid.uuid4()}.{ext}"
    dev_dir   = ensure_dir(os.path.join(settings.UPLOAD_DIR, device_id))
    filepath  = os.path.join(dev_dir, filename)

    try:
        with open(filepath, "wb") as f:
            f.write(content)
        os.chmod(filepath, 0o644)
    except PermissionError:
        raise HTTPException(status_code=500, detail=f"存储目录无写权限: {settings.UPLOAD_DIR}")
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"文件保存失败: {e}")

    # 6. 计算文件 hash（用于去重/断点续传）
    actual_hash = hashlib.md5(content).hexdigest()
    storage_url = f"{settings.UPLOAD_URL_PREFIX}/{device_id}/{filename}"

    # 7. 写数据库
    image = Image(
        device_id     = device.id,
        task_id       = task_id,
        greenhouse_id = device.greenhouse_id,
        filename      = filename,
        storage_url   = storage_url,
        file_size     = len(content),
        position_x    = position_x,
        position_y    = position_y,
        tags          = [f"network:{network_type}"] if network_type else [],
        captured_at   = datetime.now(timezone.utc),
        ai_analysis   = {"file_hash": actual_hash, "network_type": network_type},
    )
    db.add(image)
    try:
        await db.commit()
    except Exception:
        # REVIEW_PLATFORM_R1：单张上传与批量保持一致，DB 失败不得留孤儿文件。
        await db.rollback()
        if os.path.exists(filepath):
            try:
                os.remove(filepath)
            except OSError:
                logger.warning("图片上传失败项清理文件失败: %s", filepath)
        raise
    await db.refresh(image)
    return image


@router.post("/upload/batch/{device_id}")
async def upload_images_batch(
    device_id: str,
    files: List[UploadFile] = File(...),
    task_id: Optional[str]  = Query(None),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    批量上传接口（WiFi下的缓存队列上传）
    机器人端：4G时本地缓存 → WiFi时调用此接口批量上传
    """
    # 2026-12-24 阶段B：设备公司归属校验
    device = await _scoped_upload_device(db, user, device_id)
    if not device:
        raise HTTPException(status_code=404, detail="设备未注册")

    uploaded, failed = [], []
    for file in files[:20]:  # 单次最多20张
        filepath = None
        try:
            content = await file.read()
            if not content or len(content) > MAX_FILE_SIZE:
                failed.append({"filename": file.filename, "error": "文件为空或过大"})
                continue

            img_type = imghdr.what(None, h=content) or "jpeg"
            if img_type not in ALLOWED_TYPES:
                failed.append({"filename": file.filename, "error": "格式不支持"})
                continue

            ext      = {"jpeg":"jpg","png":"png","gif":"gif","webp":"webp"}.get(img_type,"jpg")
            fname    = f"{uuid.uuid4()}.{ext}"
            dev_dir  = ensure_dir(os.path.join(settings.UPLOAD_DIR, device_id))
            filepath = os.path.join(dev_dir, fname)
            with open(filepath, "wb") as f:
                f.write(content)

            url = f"{settings.UPLOAD_URL_PREFIX}/{device_id}/{fname}"
            img = Image(
                device_id=device.id, task_id=task_id,
                greenhouse_id=device.greenhouse_id,
                filename=fname, storage_url=url, file_size=len(content),
                captured_at=datetime.now(timezone.utc),
                tags=["batch_upload"],
            )
            db.add(img)
            # 逐条提交：保证部分失败时成功项真实落库、失败项不留孤儿文件
            await db.commit()
            uploaded.append(url)
        except Exception as e:
            await db.rollback()
            if filepath and os.path.exists(filepath):
                try:
                    os.remove(filepath)
                except OSError:
                    logger.warning("批量上传失败项清理文件失败: %s", filepath)
            failed.append({"filename": file.filename, "error": str(e)})

    return {
        "success": len(uploaded),
        "failed":  len(failed),
        "urls":    uploaded,
        "errors":  failed,
    }


@router.get("/", response_model=List[ImageResponse])
async def list_images(
    greenhouse_id: Optional[str]  = Query(None),
    task_id:       Optional[str]  = Query(None),
    device_id_str: Optional[str]  = Query(None, alias="device_id"),
    skip: int = 0,
    limit: int = Query(default=50, le=200),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    query = select(Image)
    # 2026-12-24 阶段B：按图片所属设备（经其大棚）的公司归属过滤
    if not is_platform(user):
        query = query.join(Device, Image.device_id == Device.id).join(
            Greenhouse, Device.greenhouse_id == Greenhouse.id).where(
            company_filter(user, Greenhouse.company_id))
    if greenhouse_id:
        query = query.where(Image.greenhouse_id == greenhouse_id)
    if task_id:
        query = query.where(Image.task_id == task_id)
    if device_id_str:
        dev = await db.execute(select(Device).where(Device.device_id == device_id_str))
        d = dev.scalar_one_or_none()
        if d:
            query = query.where(Image.device_id == d.id)
    result = await db.execute(query.order_by(Image.created_at.desc()).offset(skip).limit(limit))
    return result.scalars().all()


@router.delete("/{image_id}", status_code=204)
async def delete_image(image_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    check_permission(user, "manage_images")
    result = await db.execute(select(Image).where(Image.id == image_id))
    image  = result.scalar_one_or_none()
    if not image:
        raise HTTPException(status_code=404, detail="图片不存在")
    # 2026-12-24 阶段B：图片公司归属校验（经设备所属大棚），跨公司不可见不可删
    dev = (await db.execute(select(Device).where(Device.id == image.device_id))).scalar_one_or_none()
    dgh = await db.get(Greenhouse, dev.greenhouse_id) if dev and dev.greenhouse_id else None
    if dgh is None or not can_access_company(user, dgh.company_id):
        raise HTTPException(status_code=404, detail="图片不存在")
    # PLATFORM_AUTH_R1：先提交数据库删除，再删除存储文件；避免 DB 失败时
    # 文件已被删而记录仍在（悬空记录）。路径必须限制在 UPLOAD_DIR 内。
    paths = [p for p in (_safe_upload_path(image.storage_url),
                         _safe_upload_path(image.thumbnail_url)) if p]
    await db.delete(image)
    await db.commit()
    for fp in paths:
        if os.path.exists(fp):
            try:
                os.remove(fp)
            except OSError:
                logger.warning("图片记录已删除但存储文件清理失败: %s", fp)


async def _find_by_hash(db, device_id: str, file_hash: str) -> Optional[str]:
    """通过文件 hash 查找已存在的图片（断点续传去重）"""
    try:
        result = await db.execute(
            select(Image).where(Image.device_id == device_id)
            .order_by(Image.created_at.desc()).limit(100)
        )
        for img in result.scalars().all():
            ai = img.ai_analysis or {}
            if ai.get("file_hash") == file_hash:
                return img.storage_url
    except Exception:
        pass
    return None
