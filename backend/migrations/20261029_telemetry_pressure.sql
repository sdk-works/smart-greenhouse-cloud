-- 20261029: telemetry 增加 pressure 列（契约v1.2 §3.2 data[4], 单位 kPa, §9）
-- 幂等可重跑；历史数据该列为 NULL，补传样本原始值在 raw_data 中。
ALTER TABLE telemetry ADD COLUMN IF NOT EXISTS pressure double precision;
