"""Catalog deletion: scoped, audited tombstones; originals are retained for recovery."""
from typing import Literal
from pydantic import BaseModel, Field
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import text
from app.core.database import get_db
from app.api.auth import get_current_user, check_permission
from app.core.company_scope import can_access_company, is_platform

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
    for source, photo_id in unique:
        await db.execute(text('INSERT INTO photo_catalog_deletions (source,photo_id,deleted_by) VALUES (:source,:id,:actor) ON CONFLICT (source,photo_id) DO NOTHING'), {'source':source,'id':photo_id,'actor':str(user.id)})
    await db.commit()
    return {'deleted': [{'source':source,'id':photo_id} for source,photo_id in unique], 'count':len(unique)}

@router.post('/delete-batch')
async def delete_batch(body: DeletePhotos, user=Depends(get_current_user), db=Depends(get_db)):
    return await delete_refs(body.items, user, db)

@router.delete('/{source}/{photo_id}')
async def delete_one(source: Literal['camera','robot'], photo_id: str, user=Depends(get_current_user), db=Depends(get_db)):
    return await delete_refs([PhotoRef(source=source,id=photo_id)], user, db)
