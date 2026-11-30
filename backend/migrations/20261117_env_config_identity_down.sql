-- 仅在隔离测试库回滚使用；生产回滚前须评估数据
DROP TABLE IF EXISTS env_config_audit;
DROP TABLE IF EXISTS env_config_releases;
DROP TABLE IF EXISTS device_identity_history;
DROP TABLE IF EXISTS device_identity_registry;

-- P0-1 增量的回退（仅限隔离测试库执行）
DROP INDEX IF EXISTS uq_env_config_release_one_pending;
ALTER TABLE env_config_releases DROP COLUMN IF EXISTS last_sent_at;
ALTER TABLE env_config_releases DROP COLUMN IF EXISTS retry_count;
ALTER TABLE device_identity_registry DROP COLUMN IF EXISTS identity_ready;
ALTER TABLE device_identity_registry DROP COLUMN IF EXISTS last_hello_at;
ALTER TABLE device_identity_registry DROP COLUMN IF EXISTS last_nonce;
