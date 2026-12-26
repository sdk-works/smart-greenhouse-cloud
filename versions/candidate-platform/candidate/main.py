"""
main.py - FastAPI 应用入口
修复: 使用 settings.get_cors_origins() 获取正确解析的 CORS 列表
"""
import asyncio
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles

from app.core.config import settings
from app.core.database import init_db
from app.api import api_router
from app.mqtt.mqtt_service import mqtt_service
from app.api.device_health import start_offline_reconcile
from app.api.ws import redis_listener
from app.services.alarm_service import start_watchdog as start_alarm_watchdog

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("=" * 50)
    logger.info("  Smart Greenhouse Platform 启动中...")
    logger.info("=" * 50)

    await init_db()
    logger.info("✅ 数据库初始化完成")

    # ── 夜间只读实例守卫 ──────────────────────────────────────
    # NIGHTLY_READONLY=1 时本实例不得接入 MQTT、不得启动任何后台任务，
    # 仅用于 worktree 内起临时实例跑接口/测试。
    readonly = os.getenv("NIGHTLY_READONLY") == "1"
    mqtt_task = None
    ws_task = None
    alarm_task = None
    offline_task = None

    if readonly:
        logger.warning("⚠️ NIGHTLY_READONLY=1：已跳过 MQTT 连接与 Redis/WS 广播器启动（无任何后台任务）")
    else:
        # 单 worker 模式：MQTT 和 WebSocket 在同一进程共享状态
        from app.core.config import settings as _s
        mqtt_task = asyncio.create_task(mqtt_service.connect()) if _s.MQTT_ENABLED else None
        if not _s.MQTT_ENABLED:
            import logging as _lg
            _lg.getLogger(__name__).warning("MQTT_ENABLED=false：本实例未连接 MQTT（隔离模式）")
        ws_task   = asyncio.create_task(redis_listener())
        # 告警对账：车端故障码 + 离线，20s 一轮。没有它，异常只停在日志里。
        alarm_task = start_alarm_watchdog()
        # 设备离线对账：devices.status 只在上报时被写成 ONLINE，
        # 没有它这个字段会永远停在 ONLINE，变成「曾经上线过」的痕迹。
        offline_task = start_offline_reconcile()
        logger.info("✅ MQTT 服务、WebSocket 广播器、告警对账、离线对账已启动")

    yield

    # 停止服务
    if mqtt_task is not None:
        mqtt_task.cancel()
    if ws_task is not None:
        ws_task.cancel()
    if alarm_task is not None:
        alarm_task.cancel()
    if offline_task is not None:
        offline_task.cancel()
    if not readonly:
        await mqtt_service.disconnect()
    logger.info("👋 平台已停止")


app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description="智慧农业巡检机器人物联网云端平台",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)

# CORS（使用解析方法获取列表）
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.get_cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=1000)
from app.core.platform_middleware import PlatformMiddleware
from app.core import platform_scope  # scoped ORM/legacy SQL enforcement
app.add_middleware(PlatformMiddleware)

# 静态文件服务（图片上传）
os.makedirs(settings.UPLOAD_DIR, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=settings.UPLOAD_DIR), name="uploads")

app.include_router(api_router, prefix=settings.API_PREFIX)


@app.get("/health")
async def health():
    return {
        "status":  "healthy",
        "service": settings.APP_NAME,
        "version": settings.APP_VERSION,
    }


if __name__ == "__main__":
    import uvicorn
    # 必须单 worker，多 worker 会导致 MQTT/WebSocket 状态不共享
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=8000,
        workers=1,
        reload=settings.DEBUG
    )
