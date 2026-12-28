# fusion-ui-live — 京阳智农线上 UI 发布物（bundle 真源）

本分支保存**线上前端**（`/var/www/jy-fusion-candidate`，园区总览/大棚详情/相册/趋势页）的
发布级 bundle 与补丁工具链。线上 UI 的 React 源码树在维护者本地
（`fusion-preview-v12`），历次改动均采用"assert 式外科手术补丁"直接作用在 webpack bundle 上，
因此本分支是线上 UI 可复现的真源备份，与 `main` 分支的净化基线相互独立。

## 当前发布

- `main.gallery-trends.js` — 2026-12-24 起线上运行的基线（md5 `5806f631…`，历史采样时间/照片删除等改动）
- `main.ddf019fc.offline-banner.js` — **本次发布（2026-12-28）**，基于上述基线做"设备离线可见性"改进
- `manifest-offline-banner.json` — sha256 / 文件名 / 改动清单
- `build_offline_banner.py` — 补丁构建脚本（全部锚点 assert count==1，可重复执行校验）
- `deploy_offline_banner.py` — 服务器端部署脚本（备份 + 原子替换 + 回滚说明）

## 本次改动内容（离线可见性改进）

参考主流物联网平台（阿里云 IoT / ThingsBoard）的离线展示惯例：

1. **园区总览页顶部新增离线告警横幅**：掉线棚（拉取超期/异常）红色横幅，含棚名、
   状态、最后上报时间、已离线时长；"暂无有效数据"的棚单列橙色提示。
   判定口径：`stateClass=='hist' && stale`（数据停止更新）或 `bad`；加载中的棚不误报。
2. **三处在线/离线状态展示离线改红色**：大棚卡片状态点、设备详情抽屉"状态"行、
   设备表"在线状态"列（原来离线是灰色小点+灰字，几乎不可见——樱桃棚 12-28 上午断电
   页面上完全看不出来，即本次改进的动因）。

## 部署方式（已在 2026-12-28 执行）

```
scp bundle → /tmp/jy-offline-main.js, manifest → /tmp/jy-offline-manifest.json
python3 deploy_offline_banner.py   # 在 jycloud 上
```

回滚：部署脚本输出 BACKUP 目录，`cp <BACKUP>/index.html /var/www/jy-fusion-candidate/index.html`
即可切回旧 bundle（旧 bundle 文件保留未动）。
