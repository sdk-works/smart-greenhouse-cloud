# REVIEW_PLATFORM_R1 独立审查报告

结论先行：**PASS_OFFLINE（审查 + 修复 + 隔离回归通过；生产未改动、未部署）**。对 PLATFORM_BASELINE_R1 / PLATFORM_AUTH_R1 / PLATFORM_PG_R1 的代码差异、隔离候选与原始测试日志复核后，独立复现并修复 **4 项真实缺陷**（R-PLAT-01 单图上传 DB 失败遗留孤儿文件、R-PLAT-02 照片 tombstone 并发重复删除 500、R-PLAT-03 统一平台模式照片可见性/目录读取 403、R-PLAT-04 SQLite 同秒同 label 备份目录复用覆盖）。修复后：

- SQLite 全量：**111 passed, 10 skipped**（原 106 + 本次新增 5；PG 专用 10 条按设计跳过），exit 0。
- Node AI：**16 pass, 0 fail**，exit 0。
- 隔离 PostgreSQL 14（本轮新建独立 initdb，Unix socket `work/review-platform-r1/pg/socket`、端口 57437、`listen_addresses=''`）：阶段 D 时间契约 + PG 专项 **21 passed**；本次新增的并发 tombstone 与统一模式可见性用例在 PG 上 **2 passed**。
- 审查新增 5 条独立测试：修复前 **4 failed, 1 passed**（exit 1），修复后 **5 passed**（exit 0）。

**模型审查限制（如实登记）**：本阶段调度模型为 `deepseek-v4.1-flash`。PLATFORM_BASELINE_R1 / PLATFORM_AUTH_R1 由 `hy4flash-free` 产出，使用另一授权模型独立审查成立；PLATFORM_PG_R1 由 `deepseek-v4.1-flash` 产出，本阶段同模型独立复跑代码/测试与日志，但未使用另一模型交叉审查，属 NOT RUN，不因 PASS 消解。

## 1. 任务范围与先查证

本阶段仅执行调度阶段 `REVIEW_PLATFORM_R1`，输入只读（`inputs/cloud-current`、`inputs/platform-candidate`），只在 `work/review-platform-r1`、`outputs/REVIEW_PLATFORM_R1`、`logs`、`tmp` 写入；未接触生产服务、生产 DB/socket、设备/MQTT/EMQX/Redis，未部署、未充值、未外发。

先复核上轮 HANDOFF 与三份平台阶段产物：

| 阶段 | 产出模型 | 原结论 | 本审查复核结果 |
|---|---|---|---|
| PLATFORM_BASELINE_R1 | hy4flash-free | PASS_OFFLINE；89 pytest+16 Node=105；旧 91 为补齐前快照；config.py 覆盖风险已过滤 | 日志与代码差异核对一致；4 条 config guard 仍随全量通过；最终对生产最小差异 34 文件（22 replace + 12 add，含 2 个新增迁移），排除 config.py/settings.py/.env/5 个仅行尾差异文件/50 个生产独有文件 |
| PLATFORM_AUTH_R1 | hy4flash-free | PASS_OFFLINE；4 项修复（tombstone 表、waypoints 并发、单删存储一致性/越界、批量上传孤儿） | 原 4 项修复保留；独立发现并修复 R-PLAT-01/02/03 三项残留缺陷 |
| PLATFORM_PG_R1 | deepseek-v4.1-flash | PASS_OFFLINE；PG_R1-01 并发重复 meta 修复；PG_R1-02 备份恢复补齐 | 原修复保留；独立发现并修复 R-PLAT-04（SQLite 备份同秒覆盖）；新隔离 PG14 复跑 21+2 通过；同模型交叉审查限制已登记 |

## 2. 真实缺陷与处置

| 编号 | 严重度 | 发现（修复前真实证据） | 修复 | 回归证据 | 状态 |
|---|---|---|---|---|---|
| R-PLAT-01 | HIGH | `images.upload_images_batch` 已做逐条失败清理，但单图 `upload_image` 仍先落盘后提交；用 SQLite BEFORE INSERT 触发器模拟 DB 失败时，接口抛错且 `UPLOAD_DIR/robot-A-0001/` 遗留 `ac386c89-...jpg` 孤儿文件 | `work/cloud/app/api/images.py`：commit 失败 `rollback()` 后清理本条随机文件，再抛出原错误 | `pre_fix_review_tests.log::test_review_r1_upload_single_db_failure_no_orphan_file` FAIL → `post_fix_review_tests.log` PASS | **已修复** |
| R-PLAT-02 | HIGH | 4 个并发 `POST /photo-catalog/delete-batch` 同一照片时，先查后插撞 `(source,photo_id)` 主键，抛 `sqlite3.IntegrityError`（PG 同语义 unique violation），接口 500 且会话关闭阶段出现 `IllegalStateChangeError` | `work/cloud/app/api/photo_deletion.py`：`IntegrityError` 回滚后重查已存在行、仅补缺失项，最多 3 轮，仍冲突返回 409 | SQLite 4 并发 + 隔离 PG 并发均 PASS（`post_fix_review_tests.log`、`pg14_review_new_fixes.log`） | **已修复** |
| R-PLAT-03 | HIGH | `UNIFIED_PLATFORM_ENABLED=1` 时，照片 `require_visible` 与目录 `options` 的原始 SQL 引用 `photo_catalog_deletions`，`platform_scope.scoped_sql` 未声明该表数据范围，直接 403「此查询尚未声明账号数据范围」；AUTH_R1 只覆盖了写路径，读路径仍不可用 | `work/cloud/app/core/platform_scope.py`：将全局 side-table `photo_catalog_deletions` 显式声明为只读全局源（无公司/棚区列，仅用于可见性过滤） | SQLite 与 PG 上统一模式 `thumbnail` 可见性（未删不为 403、已删 404）与 `options` 200 均 PASS | **已修复** |
| R-PLAT-04 | MEDIUM | `backup_sqlite` 使用秒级时间戳直接拼目录并 `exist_ok=True`；同秒同 label 连续两次备份复用同一目录，第二次覆盖第一次的 `manifest.json`/`app.db`，前一份备份证据丢失（PG 路径已用 `_unique_backup_dir`，SQLite 漏用） | `work/cloud/ops/backup_restore.py`：SQLite 路径改用 `_unique_backup_dir(backup_dir, stamp, label)` | `pre_fix_review_tests.log::test_review_r1_sqlite_backup_same_second_does_not_overwrite` FAIL（d1==d2）→ post PASS | **已修复** |
| R-PLAT-05 | INFO | 验证真实上传 `storage_url` 无双斜杠且 `_safe_upload_path` 可解析、单删后真实上传文件被清理 | 无需修复 | `post_fix_review_tests.log::test_review_r1_upload_single_then_delete_removes_file` PASS | 已验证无缺陷 |

### 未修复但必须记录的风险（明确不冒充已解决）

1. **PG 备份 manifest 行数在 pg_dump 之后读取**：生产库持续写入时，dump 快照与随后 `_pg_row_counts` 计数可能不一致，导致 `verify-pg/restore-pg` 行数核对误报。隔离测试与低写入窗口不受影响；本轮未改语义（需在发布窗口或改用快照一致性计数），执行卡要求选低写入窗口并在恢复核对失败时停止上线。
2. **PLATFORM_PG_R1 无跨模型复审**：见模型审查限制；本轮为同模型独立复跑。
3. **统一平台模式下 `GET /photo-catalog` 列表与 `cadence` 完整查询**：本轮只实跑 `options` 与 `thumbnail` 可见性（SQLite + PG）以及删除写入；含 `NULL::varchar`/`date_trunc`/`ILIKE` 的列表 SQL 在 SQLite 不可执行，未在 PG 全端点实跑，登记 NOT RUN。

## 3. 回归测试与原始日志

| 测试 | 命令要点 | 结果 | 原始日志 |
|---|---|---|---|
| 审查基线（修复前） | `pytest tests/cloud/test_review_platform_r1.py -v` | 4 failed, 1 passed；exit 1 | `logs/pre_fix_review_tests.log` |
| 审查回归（修复后） | 同上 | **5 passed**；exit 0 | `logs/post_fix_review_tests.log` |
| SQLite 全量 | `pytest tests/ -v`（隔离 venv-r1） | **111 passed, 10 skipped**；exit 0 | `logs/full_pytest_sqlite_review.log` |
| Node AI | `node --test unified-greenhouse.test.mjs` | **16 pass, 0 fail**；exit 0 | `logs/node_ai_review.log` |
| 隔离 PG14 专项 | 新建 initdb + Unix socket 57437；`test_stage_d_time.py` + `test_stage_pg_r1.py` | **21 passed**；exit 0 | `logs/pg14_integration_review.log` |
| 隔离 PG14 审查新增 | 同一隔离集群；并发 tombstone + 统一模式可见性 | **2 passed**；exit 0 | `logs/pg14_review_new_fixes.log` |
| 语法检查 | `python -m py_compile` 4 改动文件 + 测试 | OK；exit 0 | `logs/syntax_check.log` |

## 4. 逐项目独立可审核包

- `packages/PLATFORM_BASELINE_R1/AUDIT.md`：基线复跑/差异/配置守卫复核，无新增缺陷。
- `packages/PLATFORM_AUTH_R1/AUDIT.md`：AUTH_R1 原 4 修复保留 + R-PLAT-01/02/03 修复、回退与测试。
- `packages/PLATFORM_PG_R1/AUDIT.md`：PG_R1 原修复保留 + R-PLAT-04、隔离 PG 复跑、备份恢复回退与残留风险。

## 5. 生产状态与下一步

- 生产状态：**NOT_DEPLOYED**。生产快照、配置、账号、数据库、MQTT/设备均未改动；未开放任何生产操作。
- 下一步：获得明确上线授权后按 `DEPLOY_EXECUTION_CARD.md` 执行：低写入窗口 `backup-pg` + `verify-pg` → 按序迁移（20261224 如需 → 20261226 unique → 20261226 photo deletions）→ 按 `MINIMAL_DEPLOY_DELTA.json` 34 文件逐文件替换（**禁止覆盖 config.py/settings.py/.env**、禁止整包解压）→ 只读冒烟；异常按回退清单还原。
