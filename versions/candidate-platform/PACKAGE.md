# PLATFORM 独立可审核包（INTEGRATE_R1）

结论：**PASS_OFFLINE**；生产未部署。整合 `PLATFORM_BASELINE_R1`、`PLATFORM_AUTH_R1`、`PLATFORM_PG_R1` 与 `REVIEW_PLATFORM_R1` 修复的最终可审核包。

## 最终部署差异
- 生产基线：`inputs/cloud-current`（108 文件快照，排除 config.py/settings.py/.env/DB）。
- 最终候选：`candidate/` 34 文件 = 22 replace + 12 add（含 2 个新增迁移与 review 4 个修复文件）。
- 清单与哈希：`deploy_files.json`；统一 patch：`minimal_deploy.patch`（34 个 `+++` 路径，已逐文件核对生产 sha256 与候选 sha256）。
- 明确排除：`app/core/config.py`（测试 overlay）、`settings.py`、`.env`、测试、数据库、缓存。

## 修复发现（均 FIXED）
- REVIEW_PLATFORM_R1：R-PLAT-01 单图上传失败孤儿文件；R-PLAT-02 tombstone 并发重复删除 500；R-PLAT-03 统一平台模式照片可见性/目录 options 403；R-PLAT-04 SQLite 同秒同 label 备份目录覆盖。
- PLATFORM_AUTH_R1：photo_catalog_deletions 缺表/迁移、waypoints 并发丢写、单删顺序/越界路径、批量上传孤儿文件。
- PLATFORM_PG_R1：并发补写多行 meta（唯一索引迁移 + 幂等收敛）、PG 备份/恢复路径。
- PLATFORM_BASELINE_R1：最小部署差异排除测试 config overlay。

## INTEGRATE 复跑（logs/）
- 审查修复测试：5 passed（`platform_review_tests_rerun.log`）
- SQLite 全量：111 passed, 10 skipped（`platform_full_pytest_rerun.log`）
- Node：16 pass, 0 fail（`platform_node_rerun.log`）
- 隔离 PG14（引用 REVIEW_PLATFORM_R1 实跑日志副本）：21 + 2 passed，57437（日志见 `logs/REVIEW_PLATFORM_R1_pg14_*.log`）；INTEGRATE 本轮未新起 PG 集群（NOT RUN，见 RESULT.json）。

## NOT RUN / 边界
- 生产部署/迁移/备份恢复演练、真实设备/MQTT/EMQX/Redis、统一平台照片目录完整 `list`/`cadence`、PG 另一模型交叉复审、固件通道白名单（输入未冻结，不伪造）。
