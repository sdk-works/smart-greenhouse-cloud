-- 相机照片元数据表 回滚（2026-11-24）
-- 注意：DROP TABLE 会丢失该表全部数据。执行前请确认：
--   1) 已有 pg_dump 备份（见部署记录）
--   2) 已确认照片功能要下线，而不是临时故障
-- 本表不影响既有 images / devices / greenhouses 等任何表。

DROP INDEX IF EXISTS ix_camera_photos_camera;
DROP INDEX IF EXISTS ix_camera_photos_received;
DROP INDEX IF EXISTS ix_camera_photos_zone_captured;
DROP INDEX IF EXISTS uq_camera_photos_zone_cam_sha;
DROP TABLE IF EXISTS camera_photos;
