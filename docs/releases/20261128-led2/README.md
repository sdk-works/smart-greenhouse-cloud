# LED2配套云端冻结基准

后续开发从 `envmon-cloud-led2-20261128` 标签建分支。该次同步更新backend至已部署源码，保留现有frontend源码，不执行部署。

已修复：有界DTU分帧、采集有效性处理、设备/健康/接入队列公司范围、空公司归属、在途审批幂等、物理SN映射、健康凭据外置和状态口径。
30项隔离回归全通过；结果见regression-results.json。该范围不代表所有图片/巡检路由均完成公司隔离审查。

运行专项测试：安装backend/requirements.txt，明确设置ENVMON_TEST_DATABASE_URL到专用PostgreSQL测试库，再运行 `python tests/regression/led2/test_api_audit.py`。
测试要求数据库名含test，创建独立schema，不连接正式数据库、不发布真实MQTT。
生产.env、数据库、Redis状态、真实遥测、现场UID/SN、部署备份和凭据均不属于提交内容。

固件基准：sdk-works/JY_EnvMon_v2 的v2.3-led2-20261128。新固件烧录后已确认保留身份、启动编号递增和遥测入库。
后续实物配置回收、断网、传感器异常、多台施工和长稳仍需验收。版本冻结不把这些待验项改为通过。

仓库可见性：所有者2026-11-28明确决定保持公开并继续上传，覆盖旧版“必须Private”的约定。真实配置和数据不随代码发布。
