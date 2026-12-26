# REVIEW_PLATFORM_R1 部署与回退执行卡（仅授权后执行；本阶段未部署）

结论先行：本阶段为离线审查与隔离验证，**生产未改动、未部署、未连接生产 DB/socket/设备**。以下步骤必须另行获得明确上线授权，按现有发布规范执行；禁止整包解压补丁 zip，禁止覆盖 `app/core/config.py`、`settings.py`、`.env`、数据库文件或账号。

## 0. 前置确认
- 明确上线授权与维护窗口；确认无并行发布/迁移；选择业务低写入窗口备份（`backup_postgres` 的 manifest 行数在 dump 后统计，高写入窗口可能不一致）。
- 复核生产当前文件 SHA256 与 `MINIMAL_DEPLOY_DELTA.json` 的 `production_sha256` 一致；不一致先停手重盘。
- 记录当前 `git`/发布版本与代码目录备份位置；准备只读冒烟账号。

## 1. 上线前备份（必须）
```bash
# 口令仅由 .pgpass / 私有环境提供，不写命令行/日志/交付物
python3 ops/backup_restore.py backup-pg \
  --dbname greenhouse --backup-dir /path/to/backups \
  --host /var/run/postgresql --port 5432 --user postgres --label pre-platform-review
python3 ops/backup_restore.py verify-pg --backup /path/to/backups/<timestamp>_pre-platform-review
```
验收：`PG_BACKUP_OK` + `PG_VERIFY_OK`，记录 dump sha256/bytes/逐表行数。失败则停止上线。

## 2. 数据库迁移（按序、幂等）
```bash
psql -v ON_ERROR_STOP=1 -d greenhouse -f ops/migrations/20261224_telemetry_time_meta.sql   # 若尚未执行
psql -v ON_ERROR_STOP=1 -d greenhouse -f ops/migrations/20261226_telemetry_time_meta_unique.sql
psql -v ON_ERROR_STOP=1 -d greenhouse -f ops/migrations/20261226_photo_catalog_deletions.sql
# 复跑幂等并核对
psql -v ON_ERROR_STOP=1 -d greenhouse -f ops/migrations/20261226_telemetry_time_meta_unique.sql
psql -d greenhouse -c '\d telemetry_time_meta'
psql -d greenhouse -c '\d photo_catalog_deletions'
```
验收：`ux_ttm_device_msg_id` UNIQUE 存在；`photo_catalog_deletions` 主键 `(source, photo_id)` 存在；重复键计数查询为 0。任一步失败停止上线并用第 1 步备份核对。

## 3. 代码最小部署（34 文件 = 22 replace + 12 add）
按 `MINIMAL_DEPLOY_DELTA.json` 的 `deploy_modified`/`deploy_added` 逐文件执行：
1. 旧文件先复制到只读回退目录并记录 sha256；
2. 从最终候选 `work/review-platform-r1/work/cloud/` 对应路径复制（或应用 `minimal_deploy.patch`）；
3. 总清单 34 文件：基线 32 + 新增迁移 `ops/migrations/20261226_telemetry_time_meta_unique.sql`、`ops/migrations/20261226_photo_catalog_deletions.sql`。
4. **审查修复 4 文件确认已包含**：`app/api/images.py`（R-PLAT-01）、`app/api/photo_deletion.py`（R-PLAT-02）、`app/core/platform_scope.py`（R-PLAT-03）、`ops/backup_restore.py`（R-PLAT-04）。
5. 严格排除：`app/core/config.py`（隔离测试 overlay）、`settings.py`、`.env`、`tests/`、数据库、`.pytest_cache/`、`__pycache__/`；5 个仅行尾差异文件不替换；50 个生产独有文件不动。
6. 注意 AUTH/PG 阶段只部署增量时，本卡为最终统一清单；若按阶段分批，等价顺序为：基线 32 → 以最终 4 修复文件覆盖 AUTH/PG 同名文件 → 2 个新迁移。

## 4. 上线后只读冒烟
1. 健康检查与服务日志：无持续 `[TIME-META] 附表写入失败`；无 `IntegrityError`/`MultipleResultsFound`。
2. 遥测时间依据：`GET /api/v1/telemetry/time-basis?device_id=<测试设备>`：`quality=0` 返回 `sampled_at=null`/`sample_time_source=unknown`/`sort_basis=received_at`；`quality=1` 返回 `sample_time_source=device_utc`；接收时间 `received_at` 始终存在。
3. 照片删除与可见性（用测试/可恢复记录）：
   - 单删返回 204 且对应 storage 文件已清理；DB 故障场景下不得先丢文件；
   - `POST /api/v1/photo-catalog/delete-batch` 重复/并发调用幂等 200（不得 500），原图保留可恢复；
   - 已删照片在目录接口不可见（404）；若启用统一平台模式，`GET /api/v1/photo-catalog/options` 与缩略图可见性不得 403。
4. 点位：并发新增/修改后全部落库、ID 唯一。
5. 备份：对新建核对库 `restore-pg` 校验行数/外键/时间字段后 `dropdb` 核对库（禁止指向生产库名）。
6. 记录上线时间、文件 sha256、迁移输出、备份 sha256、冒烟结果。

## 5. 回退方案
- **代码回退**：按第 3 步备份逐文件还原旧版并重启；重点还原 `app/api/images.py`、`app/api/photo_deletion.py`、`app/core/platform_scope.py`、`ops/backup_restore.py`、`app/models/models.py`、`app/mqtt/mqtt_service.py`；`config.py/settings.py/.env` 全程未动。
- **数据库回退**：
  - `DROP INDEX IF EXISTS ux_ttm_device_msg_id;`（撤销唯一索引；不恢复已清理的重复辅助行，重复辅助行无主数据价值）。
  - `DROP TABLE IF EXISTS photo_catalog_deletions;`（独立 tombstone 表；删除后照片恢复显示；仅在确认无依赖查询后执行）。
  - 阶段 D 整体回退：`DROP TABLE IF EXISTS telemetry_time_meta;`（不删 telemetry 主表与历史遥测）。
  - 严重数据异常：先另备现状，再按第 1 步 `dump.sql.gz` 核对后按生产既有恢复流程处理，不得盲目覆盖。
- 回退后核对：`/telemetry/time-basis` 仍按 telemetry 自身字段降级；照片目录/删除与点位读写正常。

## 6. 本阶段 NOT RUN（不得当作已完成）
- 生产环境部署、生产迁移、生产 `pg_dump`/恢复与回退演练、生产日志/端点冒烟。
- 真实设备/MQTT/EMQX/Redis/外网、真实模型推理、真实浏览器耗时。
- 固件通道清单冻结与白名单（输入缺失，保持原宽容路径，不伪造）。
- 统一平台模式下照片目录 `list`/`cadence` 完整端点、生产 PG 全库照片目录查询、PLATFORM_PG_R1 另一模型交叉复审。
