-- 相机照片元数据表（2026-11-24）
-- 设计边界：
--   * 只存元数据，不存原图。原图留在本地照片服务器（jy141），云端按需取。
--   * 与既有 images 表分开：images 是机器人巡检照片（device_id 强关联），
--     本表是固定相机定时拍照，归属按棚区(zone)+相机(camera)，无机器人任务概念。
--   * captured_time_quality 三态：verified/unverified/unknown。
--     当前一律 unverified —— 相机无 EXIF 时间，文件名时间是本地时间推断，
--     且相机时钟未与 NTP 对照，不能宣称可信。
--   * 幂等：唯一索引在 (zone_id, camera_id, sha256)，重复推送不会产生多条。

CREATE TABLE IF NOT EXISTS camera_photos (
    id                    VARCHAR(36) PRIMARY KEY,
    -- 归属
    zone_id               VARCHAR(64)  NOT NULL,
    camera_id             VARCHAR(64)  NOT NULL,
    project_id            VARCHAR(64),
    -- 时间：captured_at 为 UTC；received_at 为平台接收时间（可信）
    captured_at           TIMESTAMP WITH TIME ZONE,
    received_at           TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    -- 时间可信度：verified / unverified / unknown
    captured_time_quality VARCHAR(16)  NOT NULL DEFAULT 'unverified',
    captured_time_source  VARCHAR(32),
    -- 文件标识
    sha256                CHAR(64)     NOT NULL,
    file_size             BIGINT,
    mime                  VARCHAR(32),
    storage_path          VARCHAR(1000) NOT NULL,   -- 本地相对路径，不含绝对路径
    -- 原始文件名（相机发来的）。encoding 标记是否可还原：
    --   utf8 / gb18030 / corrupt(历史数据，原始字节已丢，不可还原) / unknown
    original_filename     VARCHAR(500),
    filename_encoding     VARCHAR(16)  DEFAULT 'unknown',
    -- 缩略图：云端若生成则记录相对路径；为空表示需按需向本地取
    thumbnail_path        VARCHAR(1000),
    -- 采集来源：ftp / manual / sync
    source                VARCHAR(16)  NOT NULL DEFAULT 'ftp',
    created_at            TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now()
);

-- 幂等：同一棚区同一相机的同一内容只存一条
CREATE UNIQUE INDEX IF NOT EXISTS uq_camera_photos_zone_cam_sha
    ON camera_photos (zone_id, camera_id, sha256);

-- 列表主查询：按棚区 + 拍摄时间倒序
CREATE INDEX IF NOT EXISTS ix_camera_photos_zone_captured
    ON camera_photos (zone_id, captured_at DESC NULLS LAST);

-- 按接收时间倒序（captured_at 可能为空）
CREATE INDEX IF NOT EXISTS ix_camera_photos_received
    ON camera_photos (received_at DESC);

-- 按相机筛
CREATE INDEX IF NOT EXISTS ix_camera_photos_camera
    ON camera_photos (camera_id);
