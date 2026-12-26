-- 20261103 设备告警：故障码 + 离线两条规则落地
-- 说明：
--   1) 一条告警 = 一个设备上的一类异常（device_pk + code 去重）。
--   2) 部分唯一索引保证并发对账时同一异常不会出现两条未恢复记录；
--      服务层也有查询去重，索引是兜底而不是唯一手段。
--   3) 该表由 app.core.database.init_db 的 create_all 自动创建（新库/测试库无需手工执行），
--      本文件用于已有库的显式迁移记录与审计。

CREATE TABLE IF NOT EXISTS alarms (
    id             varchar(36) PRIMARY KEY,
    company_id     varchar(36),
    greenhouse_id  varchar(36),
    device_pk      varchar(36) NOT NULL,
    device_id      varchar(100) NOT NULL,
    device_name    varchar(100),
    code           varchar(64) NOT NULL,
    kind           varchar(20) NOT NULL DEFAULT 'fault',
    level          varchar(10) NOT NULL DEFAULT 'warning',
    title          varchar(200) NOT NULL DEFAULT '',
    detail         text,
    status         varchar(16) NOT NULL DEFAULT 'active',
    occurrences    integer NOT NULL DEFAULT 1,
    first_seen_at  timestamptz DEFAULT now(),
    last_seen_at   timestamptz DEFAULT now(),
    acked_at       timestamptz,
    acked_by       varchar(36),
    resolved_at    timestamptz,
    resolve_reason varchar(64),
    extra          jsonb,
    created_at     timestamptz DEFAULT now(),
    updated_at     timestamptz
);

CREATE INDEX IF NOT EXISTS ix_alarms_company_id    ON alarms (company_id);
CREATE INDEX IF NOT EXISTS ix_alarms_greenhouse_id ON alarms (greenhouse_id);
CREATE INDEX IF NOT EXISTS ix_alarms_device_pk     ON alarms (device_pk);
CREATE INDEX IF NOT EXISTS ix_alarms_device_id     ON alarms (device_id);
CREATE INDEX IF NOT EXISTS ix_alarms_code          ON alarms (code);
CREATE INDEX IF NOT EXISTS ix_alarms_status        ON alarms (status);
CREATE INDEX IF NOT EXISTS ix_alarms_status_last_seen ON alarms (status, last_seen_at);

-- 同一设备同一异常只允许一条未恢复记录
CREATE UNIQUE INDEX IF NOT EXISTS ux_alarms_active_device_code
    ON alarms (device_pk, code)
    WHERE status <> 'resolved';
