当前冻结开发基准：**envmon-cloud-led2-20261128**，配套固件LED2。入口见[冻结说明](docs/releases/20261128-led2/README.md)和根目录BASELINE.json。
后续修改从此标签建立分支；backend已同步已部署源码，frontend沿用当前开发分支，本次不触发部署。

# 智慧大棚云端平台

公司内部私有仓库。版本来源、配置和迁移边界见 [PROJECT_MANAGEMENT.md](PROJECT_MANAGEMENT.md)。

---

# 智慧农业巡检机器人云端平台

本目录是项目后续唯一开发主线，由 2026-08-24 线上盘点后建立。

## 目录职责

- `backend/`：FastAPI 后端、MQTT、数据库模型和图片服务。
- `frontend/`：可编辑的前端源码。
- `deploy/`：Nginx 与 systemd 部署模板，不包含密码。
- `docs/`：架构、协议、部署和版本说明。
- `simulator/`：机器人或报文模拟程序。

## 基线来源

- 完整工程骨架和前端源码：`/home/user/smart-greenhouse-v10`
- 当前线上后端增量：`/opt/greenhouse`
- 当前线上前端仅保存在快照中：`/var/www/greenhouse`

## 使用规则

1. 后续代码只在本目录修改，不再复制 V11、V12 等目录。
2. `/opt/greenhouse` 是部署目录，不直接作为开发目录。
3. `.env`、数据库备份、上传图片和运行日志不得提交 Git。
4. 部署前必须提交代码并打标签，部署后执行健康检查。
5. 历史 V3～V10 目录只读保留，确认新主线稳定前不删除。

## 当前状态

当前基线保留了线上功能，但尚未完成新工控机 MQTT 协议、新七参数土壤数据字段和巡检状态机的统一。修改这些功能前，应先完成协议对照文档和数据库备份验证。
