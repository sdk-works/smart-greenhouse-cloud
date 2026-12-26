-- 2026-12-24 阶段D：遥测时间元数据 side-table（可回滚增量迁移）
-- 生产 PostgreSQL 执行；只新增表，不改 telemetry 列，不清理历史数据。
-- 回滚：DROP TABLE telemetry_time_meta;（side-table 独立，删除即回滚）
CREATE TABLE IF NOT EXISTS telemetry_time_meta (
    id                  VARCHAR(36) PRIMARY KEY,
    telemetry_id        VARCHAR(36) NOT NULL REFERENCES telemetry(id),
    device_id           VARCHAR(100) NOT NULL,
    msg_id              VARCHAR(100) NOT NULL,
    boot_id             INTEGER,
    sample_seq          INTEGER,
    sample_mono_ms      BIGINT,
    utc_epoch           BIGINT,
    time_quality        INTEGER NOT NULL DEFAULT 0,
    sample_time_source  VARCHAR(20) NOT NULL DEFAULT 'unknown',
    semantic_digest     VARCHAR(64),
    created_at          TIMESTAMPTZ DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_ttm_telemetry_id ON telemetry_time_meta(telemetry_id);
CREATE INDEX IF NOT EXISTS ix_ttm_device_id    ON telemetry_time_meta(device_id);
CREATE INDEX IF NOT EXISTS ix_ttm_msg_id       ON telemetry_time_meta(msg_id);
