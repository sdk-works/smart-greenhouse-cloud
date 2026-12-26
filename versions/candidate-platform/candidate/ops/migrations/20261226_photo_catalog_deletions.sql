-- 2026-12-26 PLATFORM_AUTH_R1：照片目录删除标记表（可回滚增量迁移）
-- 供 app/api/photo_deletion.py（单删/批删）与 app/api/photo_catalog.py（目录过滤）使用。
-- 只新增表，不改 images / camera_photos 列，不删任何数据；原图保留以便恢复。
-- 回滚：DROP TABLE photo_catalog_deletions;（独立 side-table，删除即回滚）
CREATE TABLE IF NOT EXISTS photo_catalog_deletions (
    source     VARCHAR(20)  NOT NULL,
    photo_id   VARCHAR(100) NOT NULL,
    deleted_by VARCHAR(36),
    deleted_at TIMESTAMPTZ  DEFAULT now(),
    PRIMARY KEY (source, photo_id)
);
