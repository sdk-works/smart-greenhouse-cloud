-- 环境采集配置闭环与身份台账（2026-11-17，仅增表，不改既有表/列）
CREATE TABLE IF NOT EXISTS device_identity_registry (
    id VARCHAR(36) PRIMARY KEY,
    uid VARCHAR(24) UNIQUE NOT NULL,
    firmware VARCHAR(50),
    boot_id INTEGER NOT NULL DEFAULT 0,
    state VARCHAR(20) NOT NULL DEFAULT 'PENDING_REGISTER',
    bound_device_id VARCHAR(100) REFERENCES devices(device_id),
    previous_uid VARCHAR(24),
    replaced_at TIMESTAMP WITH TIME ZONE,
    operator VARCHAR(100),
    reason TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_device_identity_registry_uid ON device_identity_registry(uid);
CREATE INDEX IF NOT EXISTS ix_device_identity_registry_bound_device ON device_identity_registry(bound_device_id);

CREATE TABLE IF NOT EXISTS device_identity_history (
    id VARCHAR(36) PRIMARY KEY,
    device_id VARCHAR(100) NOT NULL REFERENCES devices(device_id),
    uid VARCHAR(24) NOT NULL,
    bound_from TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    bound_to TIMESTAMP WITH TIME ZONE,
    operator VARCHAR(100),
    reason TEXT
);
CREATE INDEX IF NOT EXISTS ix_device_identity_history_device ON device_identity_history(device_id);
CREATE INDEX IF NOT EXISTS ix_device_identity_history_uid ON device_identity_history(uid);

CREATE TABLE IF NOT EXISTS env_config_releases (
    id VARCHAR(36) PRIMARY KEY,
    device_id VARCHAR(100) NOT NULL,
    version INTEGER NOT NULL,
    schema INTEGER NOT NULL DEFAULT 1,
    box_protocol INTEGER NOT NULL,
    box_address INTEGER NOT NULL,
    box_ms INTEGER NOT NULL,
    soil_protocol INTEGER NOT NULL,
    soil_address INTEGER NOT NULL,
    soil_ms INTEGER NOT NULL,
    upload_ms INTEGER NOT NULL,
    hash VARCHAR(16) NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'PENDING',
    applied_version INTEGER,
    applied_hash VARCHAR(16),
    failure_reason TEXT,
    operator VARCHAR(100),
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    applied_at TIMESTAMP WITH TIME ZONE,
    CONSTRAINT uq_env_config_release_device_version UNIQUE (device_id, version)
);
CREATE INDEX IF NOT EXISTS ix_env_config_releases_device ON env_config_releases(device_id);
CREATE INDEX IF NOT EXISTS ix_env_config_releases_hash ON env_config_releases(hash);

CREATE TABLE IF NOT EXISTS env_config_audit (
    id VARCHAR(36) PRIMARY KEY,
    device_id VARCHAR(100) NOT NULL,
    version INTEGER NOT NULL,
    action VARCHAR(20) NOT NULL,
    operator VARCHAR(100),
    old_version INTEGER,
    old_hash VARCHAR(16),
    new_version INTEGER,
    new_hash VARCHAR(16),
    note TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_env_config_audit_device ON env_config_audit(device_id);

-- ── 应用角色授权（迁移通常以 postgres 执行，应用以 greenhouse 连接） ──
GRANT SELECT, INSERT, UPDATE, DELETE ON
  device_identity_registry, device_identity_history,
  env_config_releases, env_config_audit
  TO greenhouse;

-- ── P0-1 增量：hello 台账字段 + 下行重试记数 + 在途唯一约束（幂等） ──
ALTER TABLE device_identity_registry ADD COLUMN IF NOT EXISTS last_nonce VARCHAR(16);
ALTER TABLE device_identity_registry ADD COLUMN IF NOT EXISTS last_hello_at TIMESTAMPTZ;
ALTER TABLE device_identity_registry ADD COLUMN IF NOT EXISTS identity_ready BOOLEAN;
ALTER TABLE env_config_releases ADD COLUMN IF NOT EXISTS retry_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE env_config_releases ADD COLUMN IF NOT EXISTS last_sent_at TIMESTAMPTZ;

-- 在途唯一性：同设备至多一个 PENDING（数据库级约束，查询 limit 不代替并发控制）
CREATE UNIQUE INDEX IF NOT EXISTS uq_env_config_release_one_pending
  ON env_config_releases(device_id) WHERE status = 'PENDING';
