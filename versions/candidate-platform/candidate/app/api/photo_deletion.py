"""Catalog deletion: scoped, audited tombstones; originals are retained for recovery."""
from typing import Literal
from pydantic import BaseModel, Field
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from app.core.database import get_db
from app.api.auth import get_current_user, check_permission
from app.core.company_scope import can_access_company, is_platform
from app.models.models import PhotoCatalogDeletion

router = APIRouter()
class PhotoRef(BaseModel):
    source: Literal['camera', 'robot']
    id: str = Field(min_length=1, max_length=100)
class DeletePhotos(BaseModel):
    items: list[PhotoRef] = Field(min_length=1, max_length=200)

async def require_visible(db, source, photo_id):
    hidden = (await db.execute(text('SELECT 1 FROM photo_catalog_deletions WHERE source=:source AND photo_id=:id'), {'source': source, 'id': photo_id})).first()
    if hidden:
        raise HTTPException(404, '照片不存在')

async def delete_refs(items, user, db):
    check_permission(user, 'manage_images')
    unique = {(x.source, x.id): x for x in items}
    # Validate the whole selection before writing anything, including cross-company IDs.
    for source, photo_id in unique:
        if source == 'camera':
            sql = 'SELECT g.company_id AS company_id,g.id AS greenhouse_id FROM camera_photos p LEFT JOIN devices d ON d.device_id=p.camera_id LEFT JOIN greenhouses g ON g.id=d.greenhouse_id WHERE p.id=:id'
        else:
            sql = 'SELECT g.company_id AS company_id,g.id AS greenhouse_id FROM images p LEFT JOIN devices d ON d.id=p.device_id LEFT JOIN greenhouses g ON g.id=COALESCE(p.greenhouse_id,d.greenhouse_id) WHERE p.id=:id'
        row = (await db.execute(text(sql), {'id': photo_id})).mappings().first()
        if row is None or (row['greenhouse_id'] is None and not is_platform(user)) or not can_access_company(user, row['company_id']):
            raise HTTPException(404, '照片不存在或无权操作')
    # PLATFORM_AUTH_R1：用 ORM 写 tombstone，避免统一平台模式下原始 SQL 写入被
    # platform_scope.scoped_sql 拒绝（403），同时保持幂等与方言无关。
    # REVIEW_PLATFORM_R1：并发同键删除会撞 (source,photo_id) 主键；捕获
    # IntegrityError 后重查并按缺失项收敛，避免幂等删除接口返回 500。
    for _ in range(3):
        missing = []
        for source, photo_id in unique:
            if await db.get(PhotoCatalogDeletion, (source, photo_id)) is None:
                missing.append((source, photo_id))
        if not missing:
            break
        for source, photo_id in missing:
            db.add(PhotoCatalogDeletion(source=source, photo_id=photo_id, deleted_by=str(user.id)))
        try:
            await db.commit()
            break
        except IntegrityError:
            await db.rollback()
    else:
        raise HTTPException(409, '照片删除并发冲突，请重试')
    return {'deleted': [{'source':source,'id':photo_id} for source,photo_id in unique], 'count':len(unique)}

@router.post('/delete-batch')
async def delete_batch(body: DeletePhotos, user=Depends(get_current_user), db=Depends(get_db)):
    return await delete_refs(body.items, user, db)

@router.delete('/{source}/{photo_id}')
async def delete_one(source: Literal['camera','robot'], photo_id: str, user=Depends(get_current_user), db=Depends(get_db)):
    return await delete_refs([PhotoRef(source=source,id=photo_id)], user, db)
