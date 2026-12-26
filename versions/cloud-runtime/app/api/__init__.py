"""
api/__init__.py — 路由统一注册

安全基线（2026-10-17）：
  - 除 /auth 下的公开端点（login / logout / init-admin）外，所有业务 API 强制登录鉴权。
  - WebSocket 走 ?token= 查询参数鉴权（浏览器 WS 无法自定义 Header）；
    鉴权在 app/api/ws.py 端点内部完成（先 accept 再 close 4401/4403），
    不在路由级依赖里做——依赖报错发生在握手前，浏览器只会看到 1006。
  - 细粒度 RBAC 由各路由内 check_permission 负责；这里保证"必须已登录"。
"""
from fastapi import APIRouter, Depends

from app.api import (
    greenhouses, devices, telemetry, tasks, images,
    env_config,
    dashboard, ws, settings_api, waypoints, robot_patrol, robot_patrol_display,
    deployments, auth, point_configs, inspection_batches,
    workbench, teleop, teleop_ws, alarms,
    camera_photos, photo_catalog, dtu_v2,
    device_health,
)
from app.api.auth import get_current_user

api_router = APIRouter()


# ── 业务路由：统一强制登录（auth 前缀除外） ────────────────────
_ROUTERS = [
    (auth.router,               "/auth",               "Auth 认证&权限", False),
    (dashboard.router,          "/dashboard",          "Dashboard",                      True),
    (greenhouses.router,        "/greenhouses",        "Greenhouses",                    True),
    (devices.router,            "/devices",            "Devices",                        True),
    (telemetry.router,          "/telemetry",          "Telemetry",                      True),
    (tasks.router,              "/tasks",              "Tasks",                          True),
    (images.router,             "/images",             "Images",                         True),
    # 相机照片：只读，与 images（机器人巡检照片）分开；原图留本地，云端只存元数据
    # 照片路由的鉴权在端点内自行完成：
    #   列表/汇总/健康 → Depends(get_current_user)（Bearer 头）
    #   缩略图/原图    → 支持 ?token=（<img> 无法带 Header，与平台 WS 同一做法）
    # 若在这里再强制 get_current_user，会先于端点执行，导致 ?token= 永远 401。
    (camera_photos.router,      "/camera-photos",      "Camera photos 相机照片",          False),
    # 统一照片档案：机器人巡检 + 固定相机，前端「图像管理」页依赖这两个接口
    # （此前前端在调 /photo-catalog 但后端从未实现，页面点了就报错）
    (photo_catalog.router,      "/photo-catalog",      "Photo catalog 照片档案",          False),
    (settings_api.router,       "/settings",           "Settings",                       True),
    (waypoints.router,          "/greenhouses",        "Waypoints",                      True),
    (robot_patrol.router,       "/devices",            "Patrol",                         True),
    # P1 read-only patrol display: GET only, auth + company/greenhouse scope inside endpoint
    (robot_patrol_display.router, "/robots",          "Robot patrol display (read only)", True),
    (deployments.router,        "/deployments",        "Deployments 巡检方案",            True),
    (point_configs.router,      "/point-config",       "Navigation point configuration", True),
    (inspection_batches.router, "/inspection-batches", "Automatic inspection batches",   True),
    (workbench.router,          "/workbench",          "Workbench 大棚工作台",            True),
    # 告警：独立查询/确认/恢复。设备列表只显示摘要，处置动作在这里
    (alarms.router,             "/alarms",             "Alarms 告警",                    True),
    # 小车远程手动控制 V1：HTTP 走统一登录；两条 WS 在端点内部鉴权（与 /ws 同理）
    (teleop.router,             "/robots",             "Robot teleop 远程手动控制",       True),
    (env_config.router,         "",                     "环境采集配置闭环",                  True),
    # v2 DTU 身份审批：待认领列表 / 分配 / 重发 / 撤销。
    # 强制登录；细粒度权限（device_raw_config）在端点内校验。
    (dtu_v2.router,             "/dtu-v2",              "DTU v2 身份审批",                  True),
    # 设备健康四维度：链路(EMQX)/数据流/采集(valid数组)/配置版本。
    # 独立前缀 /device-health，避免与 devices.router 的 /{device_id} 抢匹配
    # （FastAPI 按注册顺序匹配，/devices/health 会被 /{device_id} 吞成 404）。
    (device_health.router,      "/device-health",       "设备健康状态",                     True),
]

for _r, _prefix, _tag, _secure in _ROUTERS:
    _deps = [Depends(get_current_user)] if _secure else []
    api_router.include_router(_r, prefix=_prefix, tags=[_tag], dependencies=_deps)

# WebSocket 单独挂载（鉴权方式与 HTTP 不同）
# 【2026-10-22 浏览器实测修正】不再挂 ws_current_user 依赖。
#   FastAPI 的依赖报错发生在握手之前，Starlette 会直接断开、不发 accept，
#   浏览器只能看到 1006（异常关闭），拿不到 4401/4403，前端无法区分"未登录"和"连接坏了"。
#   现在鉴权在 ws.py 端点内部完成：先 accept 再 close(4401/4403)，客户端能读到关闭码。
#   uvicorn 日志里的 "ASGI callable returned without sending handshake" 也随之消失。
api_router.include_router(ws.router, prefix="/ws", tags=["WebSocket"])
# teleop 双 WS：设备身份独立、浏览器用一次性 ticket，均在端点内完成鉴权
api_router.include_router(teleop_ws.router, prefix="/robots", tags=["Robot teleop WS"])

# ── 尾斜杠兼容：为带 "/" 的路由额外注册无尾斜杠副本，消除 307 重定向 ──
from fastapi.routing import APIRoute

def _add_no_slash_duplicates(router):
    extras = []
    for route in list(router.routes):
        if isinstance(route, APIRoute) and route.path.endswith("/") and len(route.path) > 1:
            no_slash = route.path[:-1]
            if any(getattr(r, "path", None) == no_slash for r in router.routes):
                continue
            extras.append(APIRoute(
                path=no_slash,
                endpoint=route.endpoint,
                response_model=route.response_model,
                status_code=route.status_code,
                tags=route.tags,
                dependencies=route.dependencies,
                summary=route.summary,
                description=route.description,
                response_description=route.response_description,
                responses=route.responses,
                deprecated=route.deprecated,
                methods=route.methods,
                operation_id=route.operation_id,
                response_model_by_alias=getattr(route, "response_model_by_alias", True),
                include_in_schema=False,
                response_class=route.response_class,
                name=route.name,
            ))
    router.routes.extend(extras)

_add_no_slash_duplicates(api_router)
