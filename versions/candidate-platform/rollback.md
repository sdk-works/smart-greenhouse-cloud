# PLATFORM 回退方案（详见 DEPLOY_EXECUTION_CARD.md §5）

- 代码回退：按上线前逐文件备份还原 34 个部署路径中的改动文件（22 replace + 12 add）；重点 `app/api/images.py`、`app/api/photo_deletion.py`、`app/core/platform_scope.py`、`ops/backup_restore.py`、`app/models/models.py`、`app/mqtt/mqtt_service.py`。`config.py`/`settings.py`/`.env` 全程未纳入部署清单。
- 数据库回退：`DROP INDEX IF EXISTS ux_ttm_device_msg_id;`；`DROP TABLE IF EXISTS photo_catalog_deletions;`（确认无依赖查询后）；阶段 D 整体 `DROP TABLE IF EXISTS telemetry_time_meta;`（不删 telemetry 主表）。严重异常按 `backup-pg` dump 核对恢复，不盲目覆盖。
- 本包未部署、未执行生产迁移；所有回退步骤需另行授权。
