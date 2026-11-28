-- ENV0 P0-2/P0-3 增量迁移（候选，未在生产执行）
-- 依赖：20261117_env_config_identity_up.sql 已执行
-- 仅增表/增索引，不 DROP、不 UPDATE 既有芹菜历史 19165 条与德发绑定。
-- 数据库方言：PostgreSQL；以 postgres 执行，应用角色 greenhouse 授权。

CREATE TABLE IF NOT EXISTS env_commission_approvals (
    id            VARCHAR(36) PRIMARY KEY,
    device_id     VARCHAR(100) NOT NULL,
    uid           VARCHAR(24)  NOT NULL,
    nonce         VARCHAR(16)  NOT NULL,
    floor         INTEGER      NOT NULL CHECK (floor >= 1),
    operator      VARCHAR(100) NOT NULL,
    reason        TEXT,
    state         VARCHAR(20)  NOT NULL DEFAULT 'CREATED',
    published_at  TIMESTAMPTZ,
    confirmed_at  TIMESTAMPTZ,
    created_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    updated_at    TIMESTAMPTZ  NOT NULL DEFAULT now(),
    CONSTRAINT uq_env_commission_device_nonce UNIQUE (device_id, nonce)
);
CREATE INDEX IF NOT EXISTS ix_env_commission_state ON env_commission_approvals(state);
CREATE INDEX IF NOT EXISTS ix_env_commission_device ON env_commission_approvals(device_id);
-- 同设备至多一条在途批准（数据库级兜底，防并发重复登记）
CREATE UNIQUE INDEX IF NOT EXISTS uq_env_commission_one_inflight
    ON env_commission_approvals(device_id)
    WHERE state IN ('CREATED', 'PUBLISHED');

CREATE TABLE IF NOT EXISTS env_config_reported (
    device_id         VARCHAR(100) PRIMARY KEY,
    uid               VARCHAR(24),
    reported_version  INTEGER NOT NULL DEFAULT 0,
    reported_hash     VARCHAR(16) NOT NULL DEFAULT '0',
    boot_id           INTEGER NOT NULL DEFAULT 0,
    source            VARCHAR(20) NOT NULL DEFAULT 'status',
    reported_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

GRANT SELECT, INSERT, UPDATE, DELETE ON
  env_commission_approvals, env_config_reported
  TO greenhouse;

-- 说明：reported_version 由可信 status/result 上行写入，不从 release 表推断。
-- JY001 现场 reported=2：首次发布必须使用 >=3；min_boot_id 现场核定后填 floor，
-- 本迁移不包含任何 floor 具体值（禁止照抄 888/1200）。
