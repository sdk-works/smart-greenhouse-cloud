-- 20261030 小车远程手动控制 V1：会话/幂等/审计 + 单控制权唯一约束
CREATE TABLE IF NOT EXISTS teleop_sessions (
    id varchar(36) PRIMARY KEY,
    robot_id varchar(64) NOT NULL,
    device_pk varchar(36) NOT NULL,
    company_id varchar(36),
    actor_id varchar(36) NOT NULL,
    lease_id varchar(36) NOT NULL,
    boot_id varchar(36),
    state varchar(20) NOT NULL DEFAULT 'REQUESTED',
    profile_id varchar(32) NOT NULL DEFAULT 'slow_v1',
    protocol_hash varchar(64) NOT NULL,
    mapping_hash varchar(64),
    renew_seq integer NOT NULL DEFAULT 0,
    requested_at timestamptz DEFAULT now(),
    ready_at timestamptz,
    activated_at timestamptz,
    last_renew_at timestamptz,
    expires_at timestamptz,
    ended_at timestamptz,
    end_reason varchar(64),
    deny_reason varchar(64),
    created_at timestamptz DEFAULT now(),
    updated_at timestamptz
);
CREATE INDEX IF NOT EXISTS ix_teleop_sessions_robot_id ON teleop_sessions (robot_id);
CREATE INDEX IF NOT EXISTS ix_teleop_sessions_actor_id ON teleop_sessions (actor_id);
CREATE INDEX IF NOT EXISTS ix_teleop_sessions_company_id ON teleop_sessions (company_id);
-- 单控制权：同一 robot 同时只允许一个未终止会话（并发竞争由数据库裁决）
CREATE UNIQUE INDEX IF NOT EXISTS ux_teleop_active_robot
    ON teleop_sessions (robot_id)
    WHERE state NOT IN ('RELEASED','REVOKED','FAULTED');

CREATE TABLE IF NOT EXISTS teleop_idempotency (
    id varchar(36) PRIMARY KEY,
    actor_id varchar(36) NOT NULL,
    robot_id varchar(64) NOT NULL,
    operation varchar(32) NOT NULL,
    request_id varchar(64) NOT NULL,
    payload_hash varchar(64) NOT NULL,
    response json,
    created_at timestamptz DEFAULT now(),
    expires_at timestamptz,
    CONSTRAINT ux_teleop_idem_key UNIQUE (actor_id, robot_id, operation, request_id)
);

CREATE TABLE IF NOT EXISTS teleop_audit (
    id varchar(36) PRIMARY KEY,
    robot_id varchar(64) NOT NULL,
    session_id varchar(36),
    actor_id varchar(36),
    event varchar(40) NOT NULL,
    detail json,
    created_at timestamptz DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_teleop_audit_robot_id ON teleop_audit (robot_id);
CREATE INDEX IF NOT EXISTS ix_teleop_audit_session_id ON teleop_audit (session_id);
CREATE INDEX IF NOT EXISTS ix_teleop_audit_created_at ON teleop_audit (created_at);
