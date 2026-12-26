# 本项目受服务器统一发布规范约束

**动手前先读**：`~/agri-standards/AGENTS.md` 与 `~/agri-standards/SERVER-MAP.md`
登记信息在 `~/agri-standards/projects.json`，搜索 `"id": "greenhouse"`。

## 硬性要求

1. 发布前跑 `~/agri-standards/bin/preflight.sh greenhouse`
2. 发布后必须留痕：
   `~/agri-standards/bin/deploy-note.py --project greenhouse --env prod --by "<谁>" --note "<改了什么>"`
3. 六条红线见 `~/agri-standards/RELEASE-PROTOCOL.md`

## 特别提醒（重要）

**绝对不要直接覆盖 `/var/www/greenhouse`。**

2026-10-30 11:04 就是整体覆盖了那个目录，把寄生在里面的 `/var/www/greenhouse/apk`
连同正式版在线更新清单 `agri-android.json` 一起删掉了，事后查不到任何发布记录。

正确做法：发布到 `/var/www/greenhouse.rel/<时间戳>/`，然后切 `.current` 软链。
完整步骤见 `~/agri-standards/GREENHOUSE-DEPLOY-GUIDE.md`。

另外：**不要用 Windows 资源管理器/SFTP 拖拽上传**，那会把目录属主变成 UID 197609，
后续脚本和 nginx 都可能出问题。

## 公共资源

APK、下载物一律放 `/var/www/shared/`，不要放进站点根。
