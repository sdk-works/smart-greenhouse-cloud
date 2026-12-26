#!/usr/bin/env python3
"""seed_robot.py — 幂等准备 teleop 验收夹具设备（模拟车身份）。

为什么需要：验收设备必须带 config.teleop_token_sha256 才能通过 device-ws 鉴权，
而测试夹具会重建/清理同表记录；把夹具做成脚本可重复执行，避免"跑完测试设备就掉线"。
"""
import asyncio
import hashlib

from sqlalchemy import select

from app.core.database import AsyncSessionLocal
from app.models.models import Device, DeviceStatus, DeviceType

ROBOT = "robot_demo_01"
TOKEN = "sim-device-token"


async def main():
    digest = hashlib.sha256(TOKEN.encode("utf-8")).hexdigest()
    async with AsyncSessionLocal() as db:
        dev = (await db.execute(
            select(Device).where(Device.device_id == ROBOT))).scalar_one_or_none()
        if dev is None:
            dev = Device(device_id=ROBOT, name="远程控制验收车（模拟）",
                         device_type=DeviceType.ROBOT, status=DeviceStatus.OFFLINE,
                         config={})
            db.add(dev)
        dev.device_type = DeviceType.ROBOT
        dev.config = dict(dev.config or {}, teleop_token_sha256=digest,
                          purpose="teleop_e2e_fixture")
        await db.commit()
        print(f"seeded {ROBOT} token_sha256={digest[:12]}…")


if __name__ == "__main__":
    asyncio.run(main())
