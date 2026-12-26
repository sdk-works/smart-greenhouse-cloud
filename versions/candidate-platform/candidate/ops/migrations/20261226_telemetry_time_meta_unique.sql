-- 2026-12-26 PLATFORM_PG_R1：telemetry_time_meta 幂等/并发补写唯一性加固
-- 背景：隔离 PG14 实跑复现并发补写写入 5 行同一 (device_id,msg_id)，
--       后续 scalar_one_or_none 报 MultipleResultsFound 并把失败计入降级计数。
-- 作用：先清理历史重复行（同键保留 created_at,id 最大的一行，不触碰 telemetry），
--       再建立唯一索引；可重复执行（幂等）。
-- 回滚：DROP INDEX IF EXISTS ux_ttm_device_msg_id;（不恢复已清理的重复辅助行）
DELETE FROM telemetry_time_meta a
USING telemetry_time_meta b
WHERE a.device_id = b.device_id
  AND a.msg_id = b.msg_id
  AND (COALESCE(a.created_at, '-infinity'::timestamptz), a.id)
      > (COALESCE(b.created_at, '-infinity'::timestamptz), b.id);
CREATE UNIQUE INDEX IF NOT EXISTS ux_ttm_device_msg_id
    ON telemetry_time_meta(device_id, msg_id);
