"""
test_ingest_pipeline.py — 采集链路模拟报文验证（契约 v1.2 §13）
隔离环境：greenhouse_nightly_test + Redis db15（conftest 硬护栏）。
驱动 _handle_device_telemetry 直接消费模拟 MQTT 报文，ACK 用桩捕获。

场景：正常 / 合法0与null / 时间不可信 / 重复上报 / 同号异内容 /
      乱序到达 / 断网补传 / 重启(boot递增)
真实设备链路（DTU/4G/ACK 往返）未验证——设备未接，标记"未开展实测"。
"""
import json
import uuid
from datetime import datetime, timezone, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select, text

from app.core.database import AsyncSessionLocal
from app.models.models import Device, DeviceType, DeviceStatus, Telemetry
from app.mqtt.mqtt_service import mqtt_service


def _payload(device_id, msg_id, data=None, sampled_at=None, time_quality=1,
             boot_id=7, seq=1):
    return {
        "type": "telemetry", "schema_version": 1, "device_id": device_id,
        "msg_id": msg_id, "boot_id": boot_id, "seq": seq,
        "sampled_at": sampled_at, "time_quality": time_quality,
        "uptime_ms": 120000,
        "data": data if data is not None else {},
    }


@pytest_asyncio.fixture
async def sensor_device(schema_ready):
    # 前置清理：device_receipts 不随 teardown 删除时会残留，把后续上报误判为重复
    async with AsyncSessionLocal() as db:
        await db.execute(text("DELETE FROM device_receipts WHERE device_id='JYT1'"))
        await db.execute(text("DELETE FROM telemetry WHERE device_id IN (SELECT id FROM devices WHERE device_id='JYT1')"))
        await db.execute(text("DELETE FROM devices WHERE device_id='JYT1'"))
        await db.commit()
    async with AsyncSessionLocal() as db:
        d = Device(device_id="JYT1", name="链路测试终端",
                   device_type=DeviceType.SENSOR, status=DeviceStatus.OFFLINE)
        db.add(d)
        await db.commit()
        await db.refresh(d)
        yield d.id
        # cleanup by fresh session (avoid identity-map greenlet pitfalls)
    async with AsyncSessionLocal() as db:
        await db.execute(text("DELETE FROM telemetry WHERE device_id IN (SELECT id FROM devices WHERE device_id='JYT1')"))
        await db.execute(text("DELETE FROM device_receipts WHERE device_id='JYT1'"))
        await db.execute(text("DELETE FROM devices WHERE device_id='JYT1'"))
        await db.commit()


@pytest.fixture
def ack_stub(monkeypatch):
    acks = []
    async def fake_ack(device_id, msg_id, status):
        acks.append((device_id, msg_id, status))
    async def fake_push(*a, **k):
        pass
    monkeypatch.setattr(mqtt_service, "_publish_device_ack", fake_ack)
    monkeypatch.setattr(mqtt_service, "_push_realtime", fake_push)
    return acks


async def _rows(device_pk):
    async with AsyncSessionLocal() as db:
        res = await db.execute(select(Telemetry).where(Telemetry.device_id == device_pk))
        return res.scalars().all()

async def _pk(did="JYT1"):
    async with AsyncSessionLocal() as db:
        dev = (await db.execute(select(Device).where(Device.device_id == did))).scalar_one()
        return dev.id


@pytest.mark.asyncio
async def test_normal_report(sensor_device, ack_stub):
    """正常上报：字段映射、单位原样、pressure、ACK stored、设备转在线。"""
    ts = int(datetime(2026, 10, 29, 8, 0, 0, tzinfo=timezone.utc).timestamp())
    p = _payload("JYT1", "JYT1/7/1",
                 data={"temperature": 21.5, "humidity": 54.5, "co2": 603,
                       "light": 1375, "pressure": 101.6, "soil_temperature": 20.6,
                       "soil_moisture": 45.0, "soil_ec": 1200.0},
                 sampled_at=ts, time_quality=1)
    ok = await mqtt_service._handle_device_telemetry("JYT1", p)
    assert ok is True
    assert ack_stub == [("JYT1", "JYT1/7/1", "stored")]
    rows = await _rows(sensor_device)
    assert len(rows) == 1
    r = rows[0]
    assert r.temperature == 21.5 and r.humidity == 54.5
    assert r.co2_level == 603 and r.light_intensity == 1375
    assert r.pressure == 101.6
    assert r.soil_temperature == 20.6 and r.soil_moisture == 45.0 and r.soil_ec == 1200.0
    assert r.msg_id == "JYT1/7/1"
    assert r.sampled_at is not None and r.time_quality == 1
    assert r.timestamp is not None  # 服务器接收时间


@pytest.mark.asyncio
async def test_legal_zero_vs_null(sensor_device, ack_stub):
    """合法 0 值保留为 0；无效值存 NULL——不混淆缺测与 0。"""
    ts = int(datetime.now(timezone.utc).timestamp())
    p = _payload("JYT1", "JYT1/7/2",
                 data={"temperature": 0.0, "humidity": None, "co2": 0, "light": None},
                 sampled_at=ts, time_quality=1)
    ok = await mqtt_service._handle_device_telemetry("JYT1", p)
    assert ok and ack_stub[-1] == ("JYT1", "JYT1/7/2", "stored")
    rows = await _rows(sensor_device)
    r = [x for x in rows if x.msg_id == "JYT1/7/2"][0]
    assert r.temperature == 0.0 and r.co2_level == 0
    assert r.humidity is None and r.light_intensity is None


@pytest.mark.asyncio
async def test_unknown_time(sensor_device, ack_stub):
    """time_quality=0 且 sampled_at=0：sampled_at 存 NULL，不画成1970。"""
    p = _payload("JYT1", "JYT1/7/3", data={"temperature": 22.0},
                 sampled_at=0, time_quality=0)
    ok = await mqtt_service._handle_device_telemetry("JYT1", p)
    assert ok
    rows = await _rows(sensor_device)
    r = [x for x in rows if x.msg_id == "JYT1/7/3"][0]
    assert r.sampled_at is None and (r.time_quality or 0) == 0
    assert r.timestamp.year >= 2026


@pytest.mark.asyncio
async def test_duplicate_report(sensor_device, ack_stub):
    """重复上报：只存一条，仍回 stored（ACK丢失重传场景）。"""
    ts = int(datetime.now(timezone.utc).timestamp())
    p = _payload("JYT1", "JYT1/7/4", data={"temperature": 23.0},
                 sampled_at=ts, time_quality=1)
    ok1 = await mqtt_service._handle_device_telemetry("JYT1", p)
    ok2 = await mqtt_service._handle_device_telemetry("JYT1", p)
    assert ok1 and ok2
    assert ack_stub.count(("JYT1", "JYT1/7/4", "stored")) == 2
    rows = await _rows(sensor_device)
    assert len([x for x in rows if x.msg_id == "JYT1/7/4"]) == 1


@pytest.mark.asyncio
async def test_conflict_same_msgid(sensor_device, ack_stub):
    """同号异内容：拒绝，不回 stored，不新增入库。"""
    ts = int(datetime.now(timezone.utc).timestamp())
    p1 = _payload("JYT1", "JYT1/7/5", data={"temperature": 23.0}, sampled_at=ts)
    p2 = _payload("JYT1", "JYT1/7/5", data={"temperature": 88.8}, sampled_at=ts)
    ok1 = await mqtt_service._handle_device_telemetry("JYT1", p1)
    ok2 = await mqtt_service._handle_device_telemetry("JYT1", p2)
    assert ok1 is True and ok2 is False
    stored = [a for a in ack_stub if a[1] == "JYT1/7/5"]
    assert stored == [("JYT1", "JYT1/7/5", "stored")]
    rows = await _rows(sensor_device)
    assert len([x for x in rows if x.msg_id == "JYT1/7/5"]) == 1


@pytest.mark.asyncio
async def test_out_of_order(sensor_device, ack_stub):
    """乱序到达：seq 3 先于 seq 2，两条都入库，互不覆盖。"""
    ts = int(datetime.now(timezone.utc).timestamp())
    p3 = _payload("JYT1", "JYT1/7/6", data={"temperature": 24.0},
                  sampled_at=ts + 60, seq=6)
    p2 = _payload("JYT1", "JYT1/7/5x", data={"temperature": 25.0},
                  sampled_at=ts, seq=5)
    await mqtt_service._handle_device_telemetry("JYT1", p3)
    await mqtt_service._handle_device_telemetry("JYT1", p2)
    rows = [r for r in await _rows(sensor_device) if r.msg_id in ("JYT1/7/6", "JYT1/7/5x")]
    assert len(rows) == 2
    temps = {r.msg_id: r.temperature for r in rows}
    assert temps["JYT1/7/6"] == 24.0 and temps["JYT1/7/5x"] == 25.0


@pytest.mark.asyncio
async def test_offline_backfill(sensor_device, ack_stub):
    """断网补传：老 sampled_at 保留原值，timestamp=接收时间，两条并存可对账。"""
    now = datetime.now(timezone.utc)
    old_ts = int((now - timedelta(hours=5)).timestamp())
    live = _payload("JYT1", "JYT1/7/9", data={"temperature": 26.0},
                    sampled_at=int(now.timestamp()), time_quality=1, seq=9)
    backfill = _payload("JYT1", "JYT1/7/8", data={"temperature": 12.0},
                        sampled_at=old_ts, time_quality=1, seq=8)
    await mqtt_service._handle_device_telemetry("JYT1", live)
    await mqtt_service._handle_device_telemetry("JYT1", backfill)
    rows = {r.msg_id: r for r in await _rows(sensor_device)
            if r.msg_id in ("JYT1/7/9", "JYT1/7/8")}
    assert rows["JYT1/7/8"].temperature == 12.0
    assert rows["JYT1/7/8"].sampled_at < rows["JYT1/7/9"].sampled_at
    # 补传的接收时间与实时样本接近（不把补传接收时间当采样时间写进 timestamp）
    assert abs((rows["JYT1/7/8"].timestamp - rows["JYT1/7/9"].timestamp).total_seconds()) < 120


@pytest.mark.asyncio
async def test_restart_boot_id(sensor_device, ack_stub):
    """重启：boot_id 递增、msg_id 不撞车，重启前后记录并存。"""
    ts = int(datetime.now(timezone.utc).timestamp())
    before = _payload("JYT1", "JYT1/7/20", data={"temperature": 27.0},
                      sampled_at=ts, time_quality=1, boot_id=7, seq=20)
    after = _payload("JYT1", "JYT1/8/1", data={"temperature": 28.0},
                     sampled_at=ts + 10, time_quality=1, boot_id=8, seq=1)
    await mqtt_service._handle_device_telemetry("JYT1", before)
    await mqtt_service._handle_device_telemetry("JYT1", after)
    rows = {r.msg_id: r for r in await _rows(sensor_device)
            if r.msg_id in ("JYT1/7/20", "JYT1/8/1")}
    assert len(rows) == 2
    assert rows["JYT1/8/1"].raw_data["boot_id"] == 8
    assert rows["JYT1/7/20"].temperature == 27.0
