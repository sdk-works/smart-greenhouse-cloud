"""
mqtt_service.py — V9-Lite (aiomqtt v2.x 适配版)
核心改造：
  ① 统一单上行 Topic：agri/robot/{robot_id}/up
  ② 按 type 字段分发：telemetry / heartbeat / state / image / config_ack
  ③ 点位映射校验：navigation.point_mapping 字段完整性校验
  ④ msg_id + (chassis_point+timestamp) 双重去重
  ⑤ 从 point_mapping.greenhouse_id 精准分流数据
  ⑥ 适配 aiomqtt v2.x 最新 API 规范
  ⑦ 【新增】十大规范：设备消息自动入库 event_standard_log
"""
import asyncio, json, logging, re
from app.mqtt.device_framing import DeviceJsonFrames
from app.mqtt.telemetry_time import (
    normalize_time_metadata, ValidationError as TimeValidationError,
)
from datetime import datetime, timezone, timedelta
from typing import Optional, Set
import aiomqtt
import os
from types import SimpleNamespace
from app.mqtt.dtu_wire import LineFramer, unpack
from app.mqtt.dtu_v2_handler import handle_v2 as _handle_dtu_v2, matches_pending_hello
from sqlalchemy import select, text, desc
from sqlalchemy.exc import IntegrityError
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.redis import CacheService, get_redis
from app.models.models import (
    Device, Telemetry, DeviceStatus, MappingSyncStatus, ActuatorCommand,
    ActuatorProfile, CommandStatus, NavPointDiscovery, RobotPointConfigRelease,
    InspectionBatch, InspectionVisit, Greenhouse, RawMessage,
    TelemetryTimeMeta,
)
from app.models.env_config import (
    DeviceIdentity, DeviceIdentityHistory, EnvConfigRelease, EnvConfigAudit,
    CommissionApproval, DeviceReportedConfig,
    IdentityState, ReleaseStatus,
)
from app.core.env_commission_guard import (
    APPROVAL_CONFIRMED, parse_commission_result, evaluate_commission_result,
    parse_config_up, classify_config_result,
)
from app.schemas.env_config import EnvConfigStatusUp, EnvConfigResultUp

logger = logging.getLogger(__name__)

# 无公司归属的实时消息：不广播、不静默，累计计数 + 可追踪日志
_pub_dropped_no_company = 0

# 时间附表写入失败计数（遥测主链路已入库，仅辅助数据降级，见 _write_time_meta）
_time_meta_failures = 0


def _note_companyless(channel: str, ctx: str):
    global _pub_dropped_no_company
    _pub_dropped_no_company += 1
    logger.warning(
        f"[WS-PUB] 丢弃无公司归属消息 channel={channel} ctx={ctx} "
        f"total={_pub_dropped_no_company}"
    )


def _parse_ts(ts) -> datetime:
    if not ts: return datetime.now(timezone.utc)
    try:
        if isinstance(ts, (int, float)):
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        return datetime.now(timezone.utc)


def _safe(v, t=dict): return v if isinstance(v, t) else (t() if t is dict else None)



def _normalize_realtime_data(data):
    """把原始报文 data 补上与数据库/前端一致的字段名，避免实时面板丢字段。

    设备上报用 co2/light/ph，而 DB 列与前端面板用 co2_level/light_intensity/ph_value。
    这里只补别名，不覆盖已有值，原始字段保留。
    """
    if not isinstance(data, dict):
        return {}
    out = dict(data)
    for raw, norm in (("co2", "co2_level"), ("light", "light_intensity"), ("ph", "ph_value")):
        if out.get(norm) is None and out.get(raw) is not None:
            out[norm] = out[raw]
    return out


class MQTTService:
    def __init__(self):
        self._client: Optional[aiomqtt.Client] = None
        self._running = False
        self._tasks: Set[asyncio.Task] = set()
        self._subscribed: Set[str] = set()
        self._seen_msg_ids: Set[str] = set()
        self._device_frames = DeviceJsonFrames()
        # Only explicitly designated DTU topics use byte-stream framing.
        self._dtu_robots = set(filter(None, os.getenv('DTU_ROBOT_IDS', 'ROB001').split(',')))
        self._dtu_framers = {r: LineFramer() for r in self._dtu_robots}
        self._dtu_lock = asyncio.Lock()

    async def connect(self):
        self._running = True
        logger.info(f"[MQTT-V9] 启动 → {settings.MQTT_BROKER_HOST}:{settings.MQTT_BROKER_PORT}")
        await self._run_loop()

    async def disconnect(self):
        self._running = False
        if self._client:
            await self._client.disconnect()
        self._client = None
        for t in list(self._tasks): t.cancel()

    async def publish_command(self, device_id: str, command: dict) -> bool:
        if not self._client or not self._client._connected: return False
        try:
            topic = f"agri/robot/{device_id}/command"
            await self._client.publish(topic, json.dumps(command, ensure_ascii=False), qos=1)
            logger.info(f"[MQTT-V9] ✅ 指令 device={device_id} cmd={command.get('command')}")
            return True
        except Exception as e:
            logger.error(f"[MQTT-V9] 指令失败: {e}"); return False

    async def publish_device_command(self, device_id: str, command: dict) -> bool:
        """风机/水阀命令使用独立命名空间，QoS 1。

        env_* 下行双发：command（契约主题）+ ack（USR DTU 实际订阅主题，
        2026-11-18 现场实证 JY001 DTU 未订阅 command）。固件按串口内容解析，
        不认主题；非 env 命令不受影响。
        """
        if not self._client or not self._client._connected: return False
        body = json.dumps(command, ensure_ascii=False)
        topics = [f"agri/device/{device_id}/command"]
        if str(command.get("type", "")).startswith("env_"):
            topics.append(f"agri/device/{device_id}/ack")
        try:
            for t in topics:
                await self._client.publish(t, body, qos=1)
            return True
        except Exception as e:
            logger.error(f"[CONTROL-V1] 指令发布失败: {e}"); return False

    async def publish_config(self, device_id: str, config: dict) -> bool:
        if not self._client or not self._client._connected: return False
        try:
            topic = f"agri/robot/{device_id}/config"
            # Newline is harmless to MQTT clients and required by serial DTU framing.
            await self._client.publish(topic, json.dumps(config, ensure_ascii=False) + "\n", qos=1, retain=True)
            logger.info(f"[MQTT-V9] ✅ 配置下发 device={device_id} version={config.get('config_version')}")
            return True
        except Exception as e:
            logger.error(f"[MQTT-V9] 配置下发失败: {e}"); return False

    async def publish_dtu_v2_config(self, dtu_id: str, payload: dict,
                                    device_code: str = "") -> bool:
        """设备下行：按报文语义分主题，QoS1。

        agri/device/{code}/down    身份分配 / 配置下发 / 上传确认
        agri/device/{code}/control 控制命令

        拆分目的：ACL 只能按主题授权，不能按报文 type 授权。合并成一个主题后
        就无法表达「能改采集配置、但不能操作卷帘机」这类最小权限。
        固件按 type 分派，两条主题对设备行为等价，拆分纯为权限与审计服务。

        MQTT 身份统一用业务编号（JY002）；dtu_id 仅用于日志与审计，
        SN 只做资产台账，不参与主题构造。
        """
        if not self._client or not self._client._connected:
            return False
        if not device_code:
            logger.error("[DTU-V2] 下行缺少 device_code，拒绝发送 dtu=%s", dtu_id)
            return False

        typ = str(payload.get("type", ""))
        # 控制类走 control，其余走 down
        is_control = typ in {"control", "curtain_control", "cmd", "device_command"}
        channel = "control" if is_control else "down"
        topic = f"agri/device/{device_code}/{channel}"
        body = json.dumps(payload, ensure_ascii=False) + "\n"
        try:
            await self._client.publish(topic, body, qos=1)
            logger.info("[DTU-V2] 下行 dtu=%s code=%s type=%s ver=%s topic=%s",
                        dtu_id, device_code, typ,
                        payload.get("assignment_version"), topic)
            return True
        except Exception as e:
            logger.error("[DTU-V2] 下行失败 topic=%s: %s", topic, e)
            return False


    async def subscribe_device(self, device_id: str, greenhouse_id: str = ""):
        if not self._client or not self._client._connected: return
        t = f"agri/robot/{device_id}/up"
        if t not in self._subscribed:
            try:
                await self._client.subscribe(t, qos=0)
                self._subscribed.add(t)
                logger.info(f"[MQTT-V9] 动态订阅: {t}")
            except Exception as e:
                logger.error(f"[MQTT-V9] 订阅失败 {t}: {e}")

    async def _run_loop(self):
        delay = 5
        while self._running:
            try:
                await self._connect_and_listen()
            except aiomqtt.MqttError as e:
                self._client = None; self._subscribed.clear()
                logger.warning(f"[MQTT-V9] 断开: {e}，{delay}s 重连...")
                await asyncio.sleep(delay)
            except asyncio.CancelledError: break
            except Exception as e:
                self._client = None; self._subscribed.clear()
                logger.error(f"[MQTT-V9] 异常: {e}", exc_info=True)
                await asyncio.sleep(delay)

    async def _connect_and_listen(self):
        kw = {
            "hostname": settings.MQTT_BROKER_HOST,
            "port":     settings.MQTT_BROKER_PORT,
            "client_id": settings.MQTT_CLIENT_ID,
            "keepalive": 60,
        }
        if settings.MQTT_USERNAME: kw["username"] = settings.MQTT_USERNAME
        if settings.MQTT_PASSWORD: kw["password"] = settings.MQTT_PASSWORD

        self._client = aiomqtt.Client(**kw)
        async with self._client:
            logger.info("[MQTT-V9] ✅ 连接成功")
            await self._client.subscribe("agri/robot/+/up", qos=0)
            await self._client.subscribe("agri/device/+/up", qos=1)
            await self._client.subscribe("agri/dtu/+/up", qos=1)
            self._subscribed.add("agri/robot/+/up")
            logger.info("[MQTT-V9] ✅ 订阅 agri/robot/+/up（统一单Topic）")

            async with self._client.messages() as messages:
                async for message in messages:
                    robot = str(message.topic).split('/')
                    if len(robot) == 4 and robot[:2] == ['agri', 'robot'] and robot[3] == 'up' and robot[2] in self._dtu_robots:
                        # Preserve fragment order; do not create concurrent tasks for a stream.
                        await self._dispatch(message)
                        continue
                    task = asyncio.create_task(self._dispatch(message))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)

    async def _dispatch(self, message):
        topic = str(message.topic)
        parts = topic.split('/')
        if len(parts) == 4 and parts[:2] == ['agri', 'robot'] and parts[3] == 'up' and parts[2] in self._dtu_robots:
            async with self._dtu_lock:
                framer = self._dtu_framers[parts[2]]
                raw = bytes(message.payload)
                # Preserve legacy complete JSON MQTT messages when no partial line exists.
                if not framer.buffer and not framer.dropping and b'\n' not in raw:
                    try:
                        obj = json.loads(raw)
                        if isinstance(obj, dict) and not any(k in obj for k in ('wire', 'body', 'sha256')):
                            await self._dispatch_payload(message)
                            return
                    except (ValueError, UnicodeError):
                        pass
                before = framer.errors
                for line in framer.feed(raw):
                    try:
                        obj = json.loads(line)
                        if isinstance(obj, dict) and any(k in obj for k in ('wire', 'body', 'sha256')):
                            await self._dispatch_dtu(parts[2], obj)
                        else:
                            await self._dispatch_payload(SimpleNamespace(topic=topic, payload=line))
                    except Exception as exc:
                        logger.warning('[DTU] rejected line robot=%s: %s', parts[2], exc)
                if framer.errors != before:
                    logger.warning('[DTU] discarded oversized/expired frame robot=%s', parts[2])
            return
        await self._dispatch_payload(message)

    async def _dispatch_dtu(self, robot_id, envelope):
        body, digest = unpack(envelope)
        if body.get('robot_id') != robot_id:
            raise ValueError('Robot identity does not match topic')
        kind = body.get('type')
        if kind == 'telemetry':
            accepted = await self._handle_telemetry(robot_id, body, digest=digest)
        elif kind == 'heartbeat':
            accepted = await self._handle_heartbeat(robot_id, body, digest=digest)
        elif kind == 'point_discovered':
            accepted = await self._handle_point_discovered(robot_id, body, digest)
        elif kind == 'point_arrival':
            accepted = await self._handle_point_arrival(robot_id, body, digest)
        elif kind == 'config_ack':
            async with AsyncSessionLocal() as db:
                duplicate = await self._receipt_check(db, robot_id, body['msg_id'], digest)
                if not duplicate:
                    await self._receipt_insert(db, robot_id, body['msg_id'], digest, kind)
                    await self._apply_config_ack(db, robot_id, body)
                await db.commit()
            accepted = True
        elif kind == 'link_test':
            # Diagnostic receipts are isolated from actual sensor records.
            async with AsyncSessionLocal() as db:
                duplicate = await self._receipt_check(db, robot_id, body['msg_id'], digest)
                if not duplicate:
                    await self._receipt_insert(db, robot_id, body['msg_id'], digest, kind)
                await db.commit()
            accepted = True
        else:
            raise ValueError('Unsupported acknowledged DTU message type')
        if accepted and self._client:
            ack = dict(type='upload_ack', wire='dtu-v1', robot_id=robot_id,
                       msg_id=body['msg_id'], sha256=digest, status='stored')
            await self._client.publish(f'agri/robot/{robot_id}/config',
                                      json.dumps(ack, separators=(',', ':')) + '\n', qos=1, retain=False)
            logger.info('[DTU] stored/ack robot=%s msg_id=%s', robot_id, body['msg_id'])

    async def _handle_point_discovered(self, robot_id, payload, digest):
        code = str(payload.get('nav_point_code', '')).strip()
        if not code or len(code) > 64:
            raise ValueError('Invalid nav_point_code')
        seen = _parse_ts(payload.get('timestamp'))
        async with AsyncSessionLocal() as db:
            if await self._receipt_check(db, robot_id, payload['msg_id'], digest):
                return True
            row = (await db.execute(select(NavPointDiscovery).where(
                NavPointDiscovery.robot_id == robot_id,
                NavPointDiscovery.nav_point_code == code))).scalar_one_or_none()
            if row:
                row.last_seen_at = seen
                row.seen_count = int(row.seen_count or 0) + int(payload.get('seen_count', 1))
                row.raw_data = payload
            else:
                row = NavPointDiscovery(robot_id=robot_id, nav_point_code=code,
                    first_seen_at=seen, last_seen_at=seen,
                    seen_count=int(payload.get('seen_count', 1)), raw_data=payload)
                db.add(row)
            await self._receipt_insert(db, robot_id, payload['msg_id'], digest, 'point_discovered')
            await db.commit()
        logger.info('[POINT] discovered robot=%s code=%s', robot_id, code)
        return True

    async def _active_batch(self, db, robot_id, event_time, config_version=None):
        """Return/create the inferred batch without pretending to know a route."""
        await db.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))'),
                         {'key': 'inspection-batch:' + robot_id})
        row = (await db.execute(select(InspectionBatch).where(
            InspectionBatch.robot_id == robot_id,
            InspectionBatch.status == 'running',
        ).order_by(InspectionBatch.started_at.desc()).limit(1))).scalar_one_or_none()
        cutoff = event_time - timedelta(minutes=15)
        if row and row.last_event_at < cutoff:
            row.status = 'partial'
            row.ended_at = row.last_event_at
            row.close_reason = 'arrival_event_timeout'
            row = None
        if not row:
            row = InspectionBatch(
                robot_id=robot_id, status='running', source='auto_event',
                route_identification='unknown', config_version=config_version,
                started_at=event_time, last_event_at=event_time,
            )
            db.add(row)
            await db.flush()
        else:
            row.last_event_at = max(row.last_event_at, event_time)
            if row.config_version is None:
                row.config_version = config_version
        return row

    async def _record_visit(self, db, robot_id, payload, *, status,
                            telemetry_id=None, digest=None):
        nav = _safe(payload.get('navigation'))
        pm = _safe(nav.get('point_mapping'))
        code = str(payload.get('nav_point_code') or pm.get('chassis_point') or '').strip()
        if not code:
            return None
        event_id = str(payload.get('arrival_event_id') or payload.get('task_id') or
                       payload.get('msg_id') or digest or '').strip()
        if not event_id:
            raise ValueError('Inspection point event has no stable identity')
        existing = (await db.execute(select(InspectionVisit).where(
            InspectionVisit.robot_id == robot_id,
            InspectionVisit.event_id == event_id))).scalar_one_or_none()
        event_time = _parse_ts(payload.get('arrived_at') or payload.get('timestamp'))
        if existing:
            if status == 'sampled':
                existing.status = status
                existing.sampled_at = _parse_ts(payload.get('timestamp'))
                existing.telemetry_id = telemetry_id or existing.telemetry_id
            return existing
        batch = await self._active_batch(db, robot_id, event_time,
                                         payload.get('config_version'))
        visit = InspectionVisit(
            batch_id=batch.id, robot_id=robot_id, event_id=event_id,
            task_id=payload.get('task_id'), nav_point_code=code,
            greenhouse_id=pm.get('greenhouse_id'),
            point_name=pm.get('greenhouse_point'), mapping_id=pm.get('mapping_id'),
            config_version=payload.get('config_version'), status=status,
            arrived_at=event_time,
            sampled_at=_parse_ts(payload.get('timestamp')) if status == 'sampled' else None,
            telemetry_id=telemetry_id, raw_event=payload,
        )
        db.add(visit)
        return visit

    async def _handle_point_arrival(self, robot_id, payload, digest=None):
        async with AsyncSessionLocal() as db:
            if digest and await self._receipt_check(db, robot_id, payload['msg_id'], digest):
                return True
            await self._record_visit(db, robot_id, payload, status='arrived', digest=digest)
            result = await db.execute(select(Device).where(Device.device_id == robot_id))
            device = result.scalar_one_or_none()
            if device:
                device.status = DeviceStatus.ONLINE
                device.last_seen = datetime.now(timezone.utc)
            if digest:
                await self._receipt_insert(db, robot_id, payload['msg_id'], digest, 'point_arrival')
            await db.commit()
        logger.info('[PATROL] arrival robot=%s point=%s route=unknown', robot_id,
                    payload.get('nav_point_code'))
        return True

    async def _receipt_check(self, db, robot, msg, digest):
        # Transaction lock protects replay checks across server workers/restarts.
        await db.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))'),
                         {'key': robot + ':' + msg})
        row = (await db.execute(text('SELECT digest FROM device_receipts WHERE device_id=:d AND msg_id=:m'),
                                {'d': robot, 'm': msg})).first()
        if row and row[0] != digest:
            raise ValueError('msg_id reused for different content')
        return bool(row)

    async def _receipt_insert(self, db, robot, msg, digest, kind):
        await db.execute(text('INSERT INTO device_receipts(device_id,msg_id,digest,kind) VALUES(:d,:m,:g,:k)'),
                         {'d': robot, 'm': msg, 'g': digest, 'k': kind})

    async def _dispatch_payload(self, message):
        """DTU 透传可能把多帧 JSON（换行分隔）拼进同一条 MQTT 载荷，逐帧分发。"""
        topic = str(message.topic)
        if re.fullmatch(r"agri/(device|dtu)/[A-Za-z0-9_-]{1,64}/up",topic):
            for obj in self._device_frames.feed(topic,bytes(message.payload)):
                await self._dispatch_payload_one(topic,obj)
            return
        raw = message.payload.decode("utf-8", "ignore")
        try:
            payload = json.loads(raw)
        except Exception:
            payload = None
        if isinstance(payload, dict):
            await self._dispatch_payload_one(topic, payload)
            return
        frames = [ln.strip() for ln in raw.splitlines() if ln.strip()]
        parsed = 0
        for ln in frames:
            try:
                sub = json.loads(ln)
            except Exception:
                logger.warning(f"[MQTT-V9] JSON分帧解析失败 topic={topic}")
                continue
            if isinstance(sub, dict):
                parsed += 1
                await self._dispatch_payload_one(topic, sub)
        if parsed == 0:
            logger.warning(f"[MQTT-V9] JSON解析失败 topic={topic}")

    async def _dispatch_payload_one(self, topic: str, payload: dict):

        parts = topic.split("/")
        robot_id = parts[2] if len(parts) >= 3 else payload.get("device_id", "")

        msg_id = payload.get("msg_id")
        msg_type = payload.get("type", "telemetry")
        # device 通道 telemetry 的重复/冲突检测交给 _handle_device_telemetry(事务锁+device_receipts+回ACK)
        # 不能走 _seen_msg_ids 内存拦截，否则重复上报不会回 stored ACK（契约 v1.2 §7）
        # v2 DTU 固定 Topic：独立 handler，与 v1 agri/device 严格隔离
        if topic.startswith("agri/dtu/"):
            try:
                handled = await _handle_dtu_v2(topic, payload, self)
            except Exception as e:
                logger.exception("[DTU-V2] handler error topic=%s", topic)
                handled = False
            if handled:
                return
        is_device_telemetry = topic.startswith("agri/device/") and msg_type == "telemetry"
        if msg_id and not is_device_telemetry:
            if msg_id in self._seen_msg_ids:
                logger.debug(f"[MQTT-V9] 重复消息 msg_id={msg_id}，已跳过")
                return
        logger.debug(f"[MQTT-V9] 收到 robot={robot_id} type={msg_type}")

        try:
            handled = True
            if topic.startswith("agri/device/") and msg_type in {"command_ack", "device_status"}:
                handled = await self._handle_actuator_message(robot_id, payload)
            elif topic.startswith("agri/device/") and msg_type in {
                    "env_identity_hello", "env_identity_hello_v2", "env_identity_result_v2", "env_commission_result",
                    "env_config_status", "env_config_result", "env_health"}:
                handled = await self._handle_env_device_message(robot_id, msg_type, payload)
            elif msg_type == "telemetry":
                if topic.startswith("agri/device/"):
                    handled = await self._handle_device_telemetry(robot_id, payload)
                else:
                    handled = await self._handle_telemetry(robot_id, payload)
            elif msg_type == "heartbeat":  await self._handle_heartbeat(robot_id, payload)
            elif msg_type == "point_arrival": handled = await self._handle_point_arrival(robot_id, payload)
            elif msg_type == "state":      await self._handle_state(robot_id, payload)
            elif msg_type == "config_ack": await self._handle_config_ack(robot_id, payload)
            elif msg_type == "image":      await self._handle_image_notify(robot_id, payload)
            elif msg_type == "env_config_status":
                handled = await self._handle_env_config_status(robot_id, payload)
            elif msg_type == "env_config_result":
                handled = await self._handle_env_config_result(robot_id, payload)
            else: handled = False
            if not handled:
                return
        except Exception as e:
            logger.error(f"[MQTT-V9] 处理异常 type={msg_type}: {e}", exc_info=True)
            return

        if msg_id and not is_device_telemetry:
            self._seen_msg_ids.add(msg_id)
            if len(self._seen_msg_ids) > 10000:
                self._seen_msg_ids = set(list(self._seen_msg_ids)[-5000:])

        # ======================
        # 十大规范：直接写入数据库（最稳定）
        # ======================
        try:
            async with AsyncSessionLocal() as db:
                raw_json = json.dumps(payload, ensure_ascii=False)
                await db.execute(
                    text("""
                    INSERT INTO event_standard_log 
                    (event_no, event_type, event_source, raw_content, create_time)
                    VALUES 
                    (gen_random_uuid(), :type, :source, :raw, NOW())
                    """),
                    {
                        "type": f"MQTT_{msg_type.upper()}",
                        "source": topic,
                        "raw": raw_json
                    }
                )
                await db.commit()
        except Exception as e:
            logger.debug(f"[规范日志] 写入失败: {e}")

    async def _handle_actuator_message(self, hardware_id: str, payload: dict):
        """设备必须用相同 command_id 回执；云端只在回执后更新实际状态。"""
        async with AsyncSessionLocal() as db:
            device = (await db.execute(select(Device).where(Device.device_id == hardware_id))).scalar_one_or_none()
            if not device: return False
            device.status = DeviceStatus.ONLINE; device.last_seen = datetime.now(timezone.utc)
            profile = await db.get(ActuatorProfile, device.id)
            if not profile:
                profile = ActuatorProfile(device_id=device.id); db.add(profile)
            actual = _safe(payload.get("actual_state"))
            if actual:
                profile.actual_state = actual; profile.state_updated_at = datetime.now(timezone.utc)
            command_id = payload.get("command_id")
            if command_id:
                cmd = (await db.execute(select(ActuatorCommand).where(
                    ActuatorCommand.command_id == command_id))).scalar_one_or_none()
                if cmd:
                    status_value = payload.get("status", "accepted")
                    try: cmd.status = CommandStatus(status_value)
                    except ValueError: cmd.status = CommandStatus.FAILED
                    cmd.actual_state = actual
                    cmd.error_message = payload.get("error_message")
                    if cmd.status in {CommandStatus.ACCEPTED, CommandStatus.EXECUTING}:
                        cmd.accepted_at = datetime.now(timezone.utc)
                    if cmd.status in {CommandStatus.EXECUTED, CommandStatus.REJECTED, CommandStatus.FAILED}:
                        cmd.completed_at = datetime.now(timezone.utc)
            await db.commit()
        return True

    def _validate_point_mapping(self, payload: dict) -> Optional[dict]:
        nav = _safe(payload.get("navigation"))
        if not nav:
            return None

        pm = _safe(nav.get("point_mapping"))
        if not pm:
            logger.warning(f"[MQTT-V9] ⚠️ 缺少 navigation.point_mapping 字段，已忽略点位信息")
            return None

        required = {"chassis_point", "greenhouse_id", "greenhouse_point"}
        missing  = required - set(pm.keys())
        if missing:
            logger.warning(f"[MQTT-V9] ⚠️ point_mapping 缺少字段: {missing}，消息已丢弃")
            return None

        return pm

    # 跨时代 boot 重映射偏移：新时代帧存储侧 boot_id += 此值，避开旧板历史 msg_id
    ERA_BOOT_OFFSET = 1_000_000

    async def _era_stored_msg_id(self, db, device_id: str, msg_id: str):
        """跨时代 msg_id 兼容（2026-11-18 JY001 撞车）。

        背景：设备重新烧录后 flash 空白，commission floor=1 → boot_id=2，
        与旧板历史 boot 1..888 的 msg_id 撞车（telemetry.msg_id 唯一索引 +
        device_receipts 去重）。契约 §7 的"同号异内容拒绝"针对同会话重放；
        重新烧录导致的 boot 复用不是重放，按原规则拒绝且不回 ACK，而固件
        只认 msg_id 全等 + status=stored 的 ACK（其它一律忽略不推进 seq），
        结果是设备无限重发、遥测管道卡死。

        规则：设备最近一次成功 commission（env_commission_approvals.confirmed_at）
        之后上报的帧，若 boot_id ≤ commission 之前该设备已用过的最大 boot_id
        （legacy ceiling，从 commission 前的 device_receipts 行推导，排除已
        重映射行），判定为新时代帧：存储侧 msg_id 重映射为
        {device}/{boot+ERA_BOOT_OFFSET}/{seq}；ACK 仍回原始 msg_id（固件按
        msg_id 全等匹配）。重映射确定性 → 同时代重放去重不受影响；boot 高于
        ceiling 的帧不走重映射，维持 §7 严格拒绝；无 commission 记录的设备
        不重映射（fail-safe 侧向拒绝）。

        已知限制：若未来再次重新烧录且再次以低 floor commission（第二个时代
        仍复用 boot ≤ ceiling），重映射键会与上一时代重映射行碰撞并被拒——
        正确做法是每次 commission 把 floor 核到历史最大 boot 之上，本机制
        只是 floor 核定失误时的安全网。
        返回 (stored_msg_id, remapped: bool)。
        """
        # 2026-12-24 阶段D：era 重映射 SQL 使用 PG 专有函数，仅 PostgreSQL 执行；
        # SQLite 隔离测试环境直接跳过（不影响生产路径）。
        if db.get_bind().dialect.name != "postgresql":
            return msg_id, False
        parts = msg_id.rsplit('/', 2)
        if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
            return msg_id, False
        boot = int(parts[1])
        ca_row = (await db.execute(text(
            "SELECT confirmed_at FROM env_commission_approvals "
            "WHERE device_id=:d AND state='CONFIRMED' AND confirmed_at IS NOT NULL "
            "ORDER BY confirmed_at DESC LIMIT 1"), {'d': device_id})).first()
        if not ca_row:
            return msg_id, False
        legacy_row = (await db.execute(text(
            "SELECT COALESCE(max(NULLIF(regexp_replace(split_part(msg_id,'/',2),"
            "'[^0-9]','','g'),'')::bigint),0) FROM device_receipts "
            "WHERE device_id=:d AND created_at < :t "
            "AND NULLIF(regexp_replace(split_part(msg_id,'/',2),'[^0-9]','','g'),'')::bigint < :off"),
            {'d': device_id, 't': ca_row[0], 'off': self.ERA_BOOT_OFFSET})).first()
        legacy_max = int(legacy_row[0] or 0) if legacy_row else 0
        if legacy_max > 0 and boot <= legacy_max:
            return f"{parts[0]}/{boot + self.ERA_BOOT_OFFSET}/{parts[2]}", True
        return msg_id, False

    # ── 时间附表写入策略（2026-12-24 退回补齐） ──────────────────
    # 明确选择的失败策略：附表是辅助数据（可回滚增量，回滚=DROP TABLE），
    # 其失败不得阻断遥测主链路。因此：
    #   - 附表写入用独立事务，在遥测+收据主事务 commit 之后执行；
    #   - 失败（缺表/约束冲突/连接异常）→ 计数 + 告警日志，遥测已入库、
    #     stored ACK 照常发布；
    #   - 幂等：同 (device_id, msg_id) 已有行则跳过，设备重发同帧时可补写；
    #   - 附表缺行时 time-basis/健康查询按 legacy 行为降级（sampled_at 取
    #     telemetry 行自身），不影响展示，只少 boot/seq 明细。

    async def _write_time_meta(self, device_id: str, stored_msg_id: str,
                               tmeta: dict, telemetry_id: str) -> bool:
        """时间元数据附表写入（独立事务，失败降级不阻断主链路）。"""
        global _time_meta_failures
        try:
            async with AsyncSessionLocal() as mdb:
                # 用 limit(1)/first 容忍迁移前可能残留的重复行，避免 MultipleResultsFound
                exists = (await mdb.execute(select(TelemetryTimeMeta.id).where(
                    TelemetryTimeMeta.device_id == device_id,
                    TelemetryTimeMeta.msg_id == stored_msg_id).limit(1))).scalars().first()
                if exists:
                    return True  # 幂等：重复上报补写场景不重复建行
                mdb.add(TelemetryTimeMeta(
                    telemetry_id=telemetry_id, device_id=device_id,
                    msg_id=stored_msg_id,
                    boot_id=tmeta["boot_id"], sample_seq=tmeta["sample_seq"],
                    sample_mono_ms=tmeta["sample_mono_ms"], utc_epoch=tmeta["utc_epoch"],
                    time_quality=tmeta["time_quality"],
                    sample_time_source=tmeta["sample_time_source"],
                    semantic_digest=tmeta["semantic_digest"],
                ))
                try:
                    await mdb.commit()
                except IntegrityError:
                    # 并发首帧/并发补写：另一请求已插入同 (device_id,msg_id)，
                    # 唯一索引拦截后按幂等成功处理（不累计失败计数）。
                    await mdb.rollback()
                    peer = (await mdb.execute(select(TelemetryTimeMeta.id).where(
                        TelemetryTimeMeta.device_id == device_id,
                        TelemetryTimeMeta.msg_id == stored_msg_id).limit(1))).scalars().first()
                    if peer:
                        return True
                    raise
            return True
        except Exception as e:
            _time_meta_failures += 1
            # 刷屏控制：前 3 次全量告警，之后每 100 次汇总一次
            if _time_meta_failures <= 3 or _time_meta_failures % 100 == 0:
                logger.error(
                    "[TIME-META] 附表写入失败（遥测已入库、ACK 不受影响）: "
                    "device=%s msg=%s err=%s type=%s 总失败次数=%d",
                    device_id, stored_msg_id, e, type(e).__name__,
                    _time_meta_failures)
            return False

    async def _handle_device_telemetry(self, device_id: str, payload: dict):
        """固定终端(agri/device/{device_id}/up)遥测：业务ACK + (device_id,msg_id)唯一去重。
        契约 v1.2 §3/§5/§7。
        - Topic 的 device_id 必须与 body.device_id 一致；不一致拒绝。
        - 大棚归属由 Device 绑定决定，不信任 payload 自报 greenhouse_id。
        - 落库成功(事务提交)后才发布 stored ACK；重复只存一条仍回 stored；同号异内容拒绝。
        - time_quality=0 / sampled_at=0 时 sampled_at 存 NULL，不绘制成 1970。
        - 跨时代 boot 复用（重新烧录）：存储键重映射，ACK 键保持原始 msg_id。
        """
        topic_id = str(payload.get("device_id") or "").strip()
        if topic_id and topic_id != device_id:
            logger.warning(f"[DEV-ACK] Topic与body身份不一致 topic={device_id} body={topic_id}，拒绝")
            return False

        # 2026-12-24 阶段D：时间元数据契约校验（jy.telemetry.time/1.0）。
        # 坏帧（类型错误/quality 非0/1/quality=1 无合法UTC/msg_id 不等于
        # device/boot/seq/禁字段）直接拒绝：不落库、不回 stored ACK。
        # 旧协议帧（缺 boot_id/seq/uptime_ms）走 legacy 宽容路径，行为不变。
        try:
            tmeta = normalize_time_metadata(payload, topic_device_id=device_id)
        except TimeValidationError as e:
            logger.warning(f"[DEV-ACK] 坏帧拒绝 device={device_id} code={e.code} detail={e.message}")
            return False
        msg_id = tmeta["msg_id"]
        if not msg_id:
            logger.warning(f"[DEV-ACK] 缺 msg_id device={device_id}，拒绝")
            return False
        time_quality = tmeta["time_quality"]
        sampled_at = tmeta["sampled_at"]

        # 内容摘要：同号异内容检测（device_receipts.digest）
        import hashlib
        digest = hashlib.sha256(
            json.dumps(payload.get("data", {}), sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()

        received_at = datetime.now(timezone.utc)
        data = dict(_safe(payload.get("data")))
        validity=data.get("valid")
        if isinstance(validity,list):
            names=("temperature","humidity","co2","light","pressure","soil_temperature","soil_moisture","soil_ec")
            for i,name in enumerate(names):
                if i>=len(validity) or type(validity[i]) not in (int,bool) or validity[i]!=1:
                    data[name]=None

        async with AsyncSessionLocal() as db:
            stored_msg_id, remapped = await self._era_stored_msg_id(db, device_id, msg_id)
            if remapped:
                logger.info(f"[DEV-ACK] 跨时代 boot 复用：存储键重映射 {msg_id} → {stored_msg_id}")
            # 2026-12-24 阶段D：pg advisory lock 仅 PostgreSQL 支持；SQLite 隔离
            # 测试环境跳过（去重仍由 device_receipts 查询+唯一性保证）。
            if db.get_bind().dialect.name == "postgresql":
                await db.execute(text('SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))'),
                                 {'key': 'device-receipt:' + device_id + ':' + stored_msg_id})
            row = (await db.execute(
                text('SELECT digest FROM device_receipts WHERE device_id=:d AND msg_id=:m'),
                {'d': device_id, 'm': stored_msg_id})).first()
            if row and row[0] == digest:
                # 重复上报：不重复入库，仍回 stored
                await db.commit()
                # 附表补写（幂等）：首帧附表写入失败时，重发同帧可在此补齐。
                # 此分支位于 Device 查询之前，需先解析设备 PK。
                dev_pk = (await db.execute(select(Device.id).where(
                    Device.device_id == device_id))).scalar_one_or_none()
                if dev_pk:
                    tid = (await db.execute(select(Telemetry.id).where(
                        Telemetry.device_id == dev_pk,
                        Telemetry.msg_id == stored_msg_id)
                        .order_by(desc(Telemetry.timestamp)).limit(1))).scalar_one_or_none()
                    if tid:
                        await self._write_time_meta(device_id, stored_msg_id, tmeta, tid)
                await self._publish_device_ack(device_id, msg_id, "stored")
                logger.info(f"[DEV-ACK] 重复上报已存在 device={device_id} msg={msg_id}，回 stored")
                return True
            if row and row[0] != digest and not remapped:
                logger.warning(f"[DEV-ACK] msg_id 复用且内容不同 device={device_id} msg={stored_msg_id}，冲突拒绝")
                await db.commit()
                return False
            # row 命中但为重映射键且摘要不同：不能立即拒绝——先查原始收据，
            # 旧板同内容复活按重复处理；原始收据异内容/不存在才判同时代重放。
            if row and row[0] != digest and remapped:
                orig_row = (await db.execute(
                    text('SELECT digest FROM device_receipts WHERE device_id=:d AND msg_id=:m'),
                    {'d': device_id, 'm': msg_id})).first()
                if orig_row and orig_row[0] == digest:
                    await db.commit()
                    await self._publish_device_ack(device_id, msg_id, "stored")
                    logger.info(f"[DEV-ACK] 旧板同内容复活 device={device_id} msg={msg_id}，按重复回 stored")
                    return True
                logger.warning(f"[DEV-ACK] 重映射键同时代重放 device={device_id} msg={msg_id}，冲突拒绝")
                await db.commit()
                return False

            if remapped:
                # 重映射键未命中：查原始收据，旧板同内容复活按重复处理；
                # 异内容（预期路径：新时代新数据）继续重映射落库
                orig_row = (await db.execute(
                    text('SELECT digest FROM device_receipts WHERE device_id=:d AND msg_id=:m'),
                    {'d': device_id, 'm': msg_id})).first()
                if orig_row and orig_row[0] == digest:
                    await db.commit()
                    await self._publish_device_ack(device_id, msg_id, "stored")
                    logger.info(f"[DEV-ACK] 旧板同内容复活 device={device_id} msg={msg_id}，按重复回 stored")
                    return True

            result = await db.execute(select(Device).where(Device.device_id == device_id))
            device = result.scalar_one_or_none()
            if not device:
                logger.warning(f"[DEV-ACK] 未注册设备 {device_id}，拒绝")
                await db.commit()
                return False

            device.status = DeviceStatus.ONLINE
            device.last_seen = datetime.now(timezone.utc)

            greenhouse_id = device.greenhouse_id
            gh_row = await db.get(Greenhouse, greenhouse_id) if greenhouse_id else None
            company_id = gh_row.company_id if gh_row else None

            # 契约 §3.2 顺序与字段映射
            t = Telemetry(
                device_id        = device.id,
                greenhouse_id    = device.greenhouse_id,
                timestamp        = received_at,          # 服务器接收时间
                sampled_at       = sampled_at,           # 采样时间，未知为 NULL
                time_quality     = time_quality,
                msg_id           = stored_msg_id,
                data_type        = "telemetry",
                temperature      = data.get("temperature"),
                humidity         = data.get("humidity"),
                soil_moisture    = data.get("soil_moisture"),
                soil_temperature = data.get("soil_temperature"),
                soil_ec          = data.get("soil_ec"),
                soil_nitrogen    = data.get("soil_nitrogen"),
                soil_phosphorus  = data.get("soil_phosphorus"),
                soil_potassium   = data.get("soil_potassium"),
                light_intensity  = data.get("light"),
                co2_level        = data.get("co2"),
                ph_value         = data.get("ph"),
                pressure         = data.get("pressure"),
                company_id       = company_id,
                attribution_status = "resolved" if greenhouse_id else "pending",
                raw_data         = payload,
            )
            db.add(t)
            await db.flush()
            # 2026-12-24 阶段D（退回修正）：时间附表不再与主事务同提交——
            # 附表失败不得阻断遥测入库与 stored ACK。写入移到主 commit 之后
            # 的独立事务（见 _write_time_meta 的失败策略说明）。
            await db.execute(text(
                'INSERT INTO device_receipts(device_id,msg_id,digest,kind) VALUES(:d,:m,:g,:k)'),
                {'d': device_id, 'm': stored_msg_id, 'g': digest, 'k': 'telemetry'})
            await db.commit()
            # 附表写入：独立事务 + 幂等 + 失败降级（遥测已入库，ACK 照常发布）
            await self._write_time_meta(device_id, stored_msg_id, tmeta, t.id)

            try:
                async with AsyncSessionLocal() as rdb:
                    rdb.add(RawMessage(
                        msg_id=stored_msg_id, source="mqtt", device_id=device_id,
                        received_at=received_at, payload=payload,
                        payload_bytes=len(json.dumps(payload, ensure_ascii=False)),
                        parse_status="stored", parser_version="v1"))
                    await rdb.commit()
            except Exception as e:
                logger.warning(f"[RAW] 原始报文记录失败: {e}")

        await self._publish_device_ack(device_id, msg_id, "stored")
        await self._push_realtime(device_id, greenhouse_id, received_at, data, {}, None,
                                  company_id=company_id)
        logger.info(f"[DEV-ACK] ✅ 遥测入库并回 stored device={device_id} msg={msg_id}")
        return True

    async def _publish_device_ack(self, device_id: str, msg_id: str, status: str):
        """发布业务确认，双发 /ack 与 /down；retain=false。

        【为什么要双发】
        平台当前存在两代设备，订阅主题不同：
          - v1 过渡设备（JY001，配置未迁移）：订阅 agri/device/{id}/ack
          - v3 设备（JY002 起）：订阅 agri/device/{id}/down
        只发其中一个，另一代设备就收不到确认 → 永久重发同一条记录，
        pending 队列只涨不降，表现为「设备在线但数据不再更新」。
        2026-11-25 曾因只发 /down 导致 JY001 中断约 1 小时。

        为什么不做"按设备版本选主题"：
        需要维护设备版本台账，设备改配置后要同步改代码，漏一处就中断。
        双发是无状态且幂等的：设备按 JSON type 解析，收到不关心的一条会忽略，
        不会造成重复入库（入库去重靠 msg_id + device_receipts）。

        代价：每条 ACK 多一份几十字节的下行，可忽略。
        """
        if not self._client:
            logger.warning(f"[DEV-ACK] MQTT client 未就绪，ACK 未发布 device={device_id} msg={msg_id}")
            return
        ack = dict(type="upload_ack", msg_id=msg_id, status=status)
        body = json.dumps(ack, separators=(",", ":")) + "\n"
        for ch in ("ack", "down"):
            topic = f"agri/device/{device_id}/{ch}"
            try:
                await self._client.publish(topic, body, qos=1, retain=False)
            except Exception as e:
                logger.error(f"[DEV-ACK] ACK 发布失败 topic={topic} msg={msg_id}: {e}")

    async def _handle_telemetry(self, robot_id: str, payload: dict, digest=None):
        async with AsyncSessionLocal() as db:
            msg_id = payload.get("msg_id")
            if digest and await self._receipt_check(db, robot_id, msg_id, digest):
                return True
            if msg_id and not digest:
                duplicate = await db.execute(
                    select(Telemetry.id).where(Telemetry.msg_id == msg_id).limit(1)
                )
                if duplicate.scalar_one_or_none():
                    logger.info(f"[MQTT-V9] 重复消息 msg_id={msg_id}，数据库已存在")
                    return False
            result = await db.execute(select(Device).where(Device.device_id == robot_id))
            device = result.scalar_one_or_none()
            if not device:
                logger.warning(f"[MQTT-V9] 未注册设备 {robot_id}"); return False

            device.status    = DeviceStatus.ONLINE
            device.last_seen = datetime.now(timezone.utc)

            ts           = _parse_ts(payload.get("timestamp"))
            data         = _safe(payload.get("data"))
            robot_status = _safe(payload.get("robot_status"))
            pm           = self._validate_point_mapping(payload)

            greenhouse_id = (
                pm["greenhouse_id"] if pm
                else payload.get("greenhouse_id") or device.greenhouse_id
            )

            t = Telemetry(
                device_id        = device.id,
                greenhouse_id    = greenhouse_id,
                timestamp        = ts,
                msg_id           = payload.get("msg_id"),
                data_type        = "telemetry",
                temperature      = data.get("temperature"),
                humidity         = data.get("humidity"),
                soil_moisture    = data.get("soil_moisture"),
                soil_temperature = data.get("soil_temperature"),
                soil_ec          = data.get("soil_ec"),
                soil_nitrogen    = data.get("soil_nitrogen"),
                soil_phosphorus  = data.get("soil_phosphorus"),
                soil_potassium   = data.get("soil_potassium"),
                sample_count     = data.get("sample_count"),
                task_id          = payload.get("task_id"),
                light_intensity  = data.get("light") or data.get("light_intensity"),
                co2_level        = data.get("co2") or data.get("co2_level"),
                ph_value         = data.get("ph"),
                pressure         = data.get("pressure"),
                battery_level    = robot_status.get("battery"),
                position_x       = _safe(robot_status.get("position"), dict).get("x") if robot_status.get("position") else None,
                position_y       = _safe(robot_status.get("position"), dict).get("y") if robot_status.get("position") else None,
                robot_status     = robot_status,
                chassis_point    = pm["chassis_point"]    if pm else None,
                greenhouse_point = pm["greenhouse_point"] if pm else None,
                mapping_id       = pm.get("mapping_id")  if pm else None,
                raw_data         = payload,
            )
            db.add(t)
            await db.flush()
            # Telemetry remains independently useful.  It also upgrades the
            # matching arrival visit, or creates a fallback visit for older IPCs.
            await self._record_visit(db, robot_id, payload, status='sampled',
                                     telemetry_id=t.id, digest=digest)
            if digest:
                await self._receipt_insert(db, robot_id, msg_id, digest, 'telemetry')
            await db.commit()

        await self._push_realtime(robot_id, greenhouse_id, ts, data, robot_status, pm)
        logger.info(
            f"[MQTT-V9] ✅ 遥测 robot={robot_id}"
            + (f" {pm['chassis_point']}→{pm['greenhouse_point']}" if pm else "")
            + f" T={data.get('temperature')}°C"
        )
        return True

    async def _handle_heartbeat(self, robot_id: str, payload: dict, digest=None):
        async with AsyncSessionLocal() as db:
            msg_id = payload.get("msg_id")
            if digest and await self._receipt_check(db, robot_id, msg_id, digest):
                return True
            result = await db.execute(select(Device).where(
                Device.device_id.in_([robot_id, payload.get("robot_id", "")])
            ))
            device = result.scalar_one_or_none()
            if not device:
                return False
            device.status    = DeviceStatus.ONLINE
            device.last_seen = datetime.now(timezone.utc)
            if digest:
                await self._receipt_insert(db, robot_id, msg_id, digest, 'heartbeat')
            await db.commit()
        try:
            redis = await get_redis()
            await redis.set(f"device:online:{robot_id}", "1", ex=120)
            company_id = await self._company_of(robot_id)
            if not company_id:
                _note_companyless("telemetry_updates", "heartbeat")
            else:
                cache = CacheService(redis, company_id=company_id)
                await cache.publish("telemetry_updates", {
                    "type": "heartbeat", "device_id": robot_id,
                    "battery": payload.get("battery"),
                    "status":  payload.get("status"),
                })
        except Exception as e:
            logger.error(f"[MQTT-V9] 心跳Redis: {e}")
        logger.info(f"[MQTT-V9] 💓 心跳 robot={robot_id} batt={payload.get('battery')}%")
        return True

    async def _company_of(self, device_id: str):
        """topic 里的 device_id → 公司。WS 推送必须知道公司，否则只能落到 unknown
        频道，而监听侧会丢弃 unknown —— 宁可这条实时消息推不出去，也不能推给错的公司。"""
        try:
            async with AsyncSessionLocal() as db:
                row = (await db.execute(text(
                    "SELECT g.company_id FROM devices d "
                    "JOIN greenhouses g ON g.id = d.greenhouse_id "
                    "WHERE d.device_id = :d LIMIT 1"), {"d": device_id})).first()
            return row[0] if row else None
        except Exception as e:
            logger.error(f"[MQTT-V9] 查询设备公司失败 device={device_id}: {e}")
            return None

    async def _handle_state(self, robot_id: str, payload: dict):
        pm = self._validate_point_mapping(payload)
        state = payload.get("state", "")
        logger.info(f"[MQTT-V9] 🔄 状态 robot={robot_id} state={state}"
                    + (f" @ {pm['chassis_point']}→{pm['greenhouse_point']}" if pm else ""))
        try:
            redis = await get_redis()
            cache = CacheService(redis, company_id=await self._company_of(robot_id))
            await cache.publish("telemetry_updates", {
                "type": "state", "device_id": robot_id,
                "state": state, "task_id": payload.get("task_id"),
                "point_mapping": pm,
            })
        except Exception: pass

    async def _handle_config_ack(self, robot_id: str, payload: dict):
        cv     = payload.get("config_version")
        pm_ok  = payload.get("point_mapping_sync_status", "synced")
        logger.info(f"[MQTT-V9] 📩 config_ack robot={robot_id} version={cv} mapping={pm_ok}")
        async with AsyncSessionLocal() as db:
            await self._apply_config_ack(db, robot_id, payload)
            await db.commit()
        try:
            redis = await get_redis()
            cache = CacheService(redis, company_id=await self._company_of(robot_id))
            await cache.publish("config_ack_updates", {
                "device_id": robot_id, "config_version": cv,
                "mapping_sync_status": pm_ok,
            })
        except Exception:
            pass

    async def _apply_config_ack(self, db, robot_id, payload):
        cv = payload.get("config_version")
        pm_ok = payload.get("point_mapping_sync_status", "synced")
        result = await db.execute(select(Device).where(Device.device_id == robot_id))
        device = result.scalar_one_or_none()
        if device:
            if cv: device.config_version_synced = int(cv)
            device.mapping_sync_status = (
                MappingSyncStatus.SYNCED if pm_ok == "synced"
                else MappingSyncStatus.FAILED)
            device.mapping_synced_at = datetime.now(timezone.utc)
        if cv:
            release = (await db.execute(select(RobotPointConfigRelease).where(
                RobotPointConfigRelease.robot_id == robot_id,
                RobotPointConfigRelease.config_version == int(cv)))).scalar_one_or_none()
            if release:
                release.sync_status = "applied" if pm_ok == "synced" else "rejected"
                release.sync_detail = payload
                release.applied_at = datetime.now(timezone.utc)

    # ---------- 环境采集配置闭环：设备上行（契约 jy.env.config/1.0） ----------
    _ENV_UID_RE = re.compile(r"^[0-9A-F]{24}$")
    _ENV_NONCE_RE = re.compile(r"^[0-9A-F]{16}$")

    async def _handle_env_device_message(self, device_id: str, msg_type: str, payload: dict):
        """设备通道（agri/device/{id}/up）env 类型入口：topic/body 身份必须一致。

        例外：env_identity_hello_v2 允许 body.device_id 为空 —— 未分配的新板
        本来就没有业务编号，强制一致会把所有新板挡在门外。该消息只登记
        UID+nonce，不写遥测、不改归属，因此放宽是安全的。
        """
        body_dev = str(payload.get("device_id") or "").strip()
        # device 通道兼容 V2 回执：固件走 agri/device/{id}/up 上报 result_v2，
        # 而 V2 处理器只认 agri/dtu/ 前缀。构造等价 topic 复用标准路由，
        # 让 env_identity_result_v2 能更新绑定表状态（否则永远卡 PENDING）。
        if msg_type == "env_identity_result_v2":
            try:
                return await _handle_dtu_v2(
                    f"agri/dtu/{device_id}/up", payload, self)
            except Exception as e:
                logger.exception("[ENV-V2] device 通道转 V2 回执失败 device=%s: %s",
                                 device_id, e)
                return False
        if msg_type == "env_identity_hello_v2":
            if body_dev and body_dev != device_id:
                logger.warning("[ENV-CFG] hello_v2 身份冲突 拒绝 topic=%s body=%s",
                               device_id, body_dev)
                return False
            return await self._handle_env_identity_hello_v2(device_id, payload)
        if body_dev != device_id:
            logger.warning("[ENV-CFG] 设备通道身份不一致 拒绝 topic=%s body=%s type=%s",
                           device_id, body_dev, msg_type)
            return False
        if msg_type == "env_identity_hello":
            return await self._handle_env_identity_hello(device_id, payload)
        if msg_type == "env_commission_result":
            return await self._handle_env_commission_result(device_id, payload)
        if msg_type == "env_config_status":
            return await self._handle_env_config_status(device_id, payload)
        if msg_type == "env_config_result":
            return await self._handle_env_config_result(device_id, payload)
        if msg_type == "env_health":
            # 健康事件：只记日志与事件流水，不入环境遥测
            logger.info(
                "[ENV-HLT] device=%s boot=%s identity_ready=%s box_age_ms=%s soil_age_ms=%s "
                "box_err=%s soil_err=%s soil_proto=%s",
                device_id, payload.get("boot_id"), payload.get("identity_ready"),
                payload.get("box_age_ms"), payload.get("soil_age_ms"),
                payload.get("box_error_total"), payload.get("soil_error_total"),
                payload.get("soil_protocol"))
            return True
        return False

    async def _handle_env_identity_hello_v2(self, device_id: str, payload: dict):
        """v2 握手：只登记待审批，绝不自动绑定业务编号/棚区。

        与 v1 hello 的区别：
          - schema 必须为 2
          - 允许 body.device_id 为空（未分配新板）
          - 不写 device_identity_registry 的 bound_device_id，只记 UID+nonce
        登记结果供 /api/v1/dtu-v2/{dtu_id}/assign 审批时使用。
        """
        if payload.get("schema") != 2:
            logger.warning("[ENV-V2] hello_v2 schema 非 2，拒绝 device=%s schema=%s",
                           device_id, payload.get("schema"))
            return False
        uid = str(payload.get("uid") or "").strip().upper()
        nonce = str(payload.get("nonce") or "").strip().upper()
        if len(uid) != 24 or any(c not in "0123456789ABCDEF" for c in uid):
            logger.warning("[ENV-V2] hello_v2 UID 非法 device=%s uid=%r", device_id, uid)
            return False

        fw = str(payload.get("firmware_version") or "")[:64]
        ver = int(payload.get("identity_version") or 0)
        ready = bool(payload.get("identity_ready"))
        pending = int(payload.get("pending_count") or 0)

        from sqlalchemy import text as _text
        async with AsyncSessionLocal() as db:
            await db.execute(_text(
                "CREATE TABLE IF NOT EXISTS dtu_v2_binding ("
                " dtu_id VARCHAR(64) PRIMARY KEY, uid VARCHAR(24) NOT NULL,"
                " device_id VARCHAR(100) UNIQUE, assignment_version INTEGER NOT NULL DEFAULT 0,"
                " state VARCHAR(20) NOT NULL DEFAULT 'DISCOVERED',"
                " last_nonce VARCHAR(32), operator VARCHAR(100),"
                " created_at TIMESTAMPTZ NOT NULL DEFAULT now(),"
                " updated_at TIMESTAMPTZ NOT NULL DEFAULT now())"))
            row = (await db.execute(_text(
                "SELECT uid, state, device_id, assignment_version, last_nonce FROM dtu_v2_binding WHERE dtu_id=:d FOR UPDATE"),
                {"d": device_id})).first()
            if row and row[0] != uid:
                logger.warning("[ENV-V2] device=%s 的 UID 变更（%s -> %s），拒绝",
                               device_id, row[0], uid)
                await db.commit()
                return False
            if not row:
                await db.execute(_text(
                    "INSERT INTO dtu_v2_binding(dtu_id,uid,state,last_nonce,created_at,updated_at) "
                    "VALUES(:d,:u,'DISCOVERED',:n,now(),now())"),
                    {"d": device_id, "u": uid, "n": nonce or None})
                logger.info("[ENV-V2] 新 DTU 登记待审批 device=%s uid=%s fw=%s",
                            device_id, uid, fw)
            else:
                if matches_pending_hello(row, payload):
                    dev = (await db.execute(_text(
                        "SELECT id FROM devices WHERE device_id=:c"), {"c": row[2]})).first()
                    if dev:
                        await db.execute(_text(
                            "UPDATE dtu_v2_binding SET state='REGISTERED',updated_at=now() WHERE dtu_id=:d"),
                            {"d": device_id})
                        logger.info("[ENV-V2] 在途审批经同启动握手确认 device=%s uid=%s ver=%s", device_id, uid, ver)
                await db.execute(_text(
                    "UPDATE dtu_v2_binding SET last_nonce=CASE WHEN state='ASSIGNMENT_PENDING' THEN last_nonce ELSE :n END, updated_at=now() WHERE dtu_id=:d"),
                    {"n": nonce or None, "d": device_id})
                logger.info("[ENV-V2] hello_v2 device=%s uid=%s state=%s ver=%s ready=%s pending=%s",
                            device_id, uid, row[1], ver, ready, pending)
            await db.commit()
        return True

    async def _handle_env_identity_hello(self, device_id: str, payload: dict):
        """身份握手：未知 UID 只进待登记队列，不自动绑定/顶替。"""
        uid = str(payload.get("uid") or "").strip().upper()
        nonce = str(payload.get("nonce") or "").strip().upper()
        if payload.get("schema") != 1:
            logger.warning("[ENV-ID] hello schema 非 1 device=%s", device_id)
            return False
        if not self._ENV_UID_RE.match(uid):
            logger.warning("[ENV-ID] hello UID 格式非法 device=%s uid=%r", device_id, uid)
            return False
        if payload.get("nonce_ready") and not self._ENV_NONCE_RE.match(nonce):
            logger.warning("[ENV-ID] hello nonce 格式非法 device=%s nonce=%r", device_id, nonce)
            return False
        identity_ready = bool(payload.get("identity_ready"))
        boot_id = int(payload.get("boot_id") or 0)
        now = datetime.now(timezone.utc)
        async with AsyncSessionLocal() as db:
            ident = (await db.execute(select(DeviceIdentity).where(
                DeviceIdentity.uid == uid))).scalar_one_or_none()
            if ident is None:
                db.add(DeviceIdentity(
                    uid=uid, boot_id=boot_id,
                    state=IdentityState.PENDING_REGISTER,
                    last_nonce=nonce or None, last_hello_at=now,
                    identity_ready=identity_ready))
                logger.warning("[ENV-ID] 未知 UID 首报 hello，进入待登记队列 device=%s uid=%s nonce=%s",
                               device_id, uid, nonce)
            else:
                if nonce:
                    ident.last_nonce = nonce
                ident.last_hello_at = now
                ident.identity_ready = identity_ready
                ident.boot_id = boot_id
                if ident.state == IdentityState.REGISTERED and ident.bound_device_id != device_id:
                    logger.warning("[ENV-ID] 已登记 UID 报自其他终端 uid=%s bound=%s report=%s",
                                   uid, ident.bound_device_id, device_id)
            await db.commit()
        logger.info("[ENV-ID] hello device=%s uid=%s ready=%s boot=%s",
                    device_id, uid, identity_ready, boot_id)
        return True

    async def _handle_env_commission_result(self, device_id: str, payload: dict):
        """身份续接回执：必须匹配在途批准，ready/boot 严格，缺/坏 result 拒绝。"""
        try:
            rc = parse_commission_result(payload)
        except ValueError as exc:
            logger.warning("[ENV-ID] commission_result 字段非法 device=%s: %s", device_id, exc)
            return False
        if rc["device_id"] != device_id:
            logger.warning("[ENV-ID] commission_result topic/body 身份不一致 device=%s", device_id)
            return False
        async with AsyncSessionLocal() as db:
            # 批准请求按 nonce + device 唯一匹配，不再按 nonce 找任意 hello 记录
            approval = (await db.execute(
                select(CommissionApproval).where(
                    CommissionApproval.device_id == device_id,
                    CommissionApproval.nonce == rc["nonce"])
                .order_by(CommissionApproval.created_at.desc()).limit(1)
            )).scalar_one_or_none()
            if approval is None:
                logger.warning("[ENV-ID] commission_result 无在途批准 device=%s nonce=%s；拒绝登记",
                               device_id, rc["nonce"])
                return False
            # 已绑定 UID 来自其他终端：立即拒绝并 return，禁止只日志后继续 apply
            bound = (await db.execute(
                select(DeviceIdentity).where(DeviceIdentity.uid == approval.uid)
            )).scalar_one_or_none()
            uid_bound_to = None
            if bound is not None and bound.state == IdentityState.REGISTERED:
                uid_bound_to = bound.bound_device_id
            receipt = dict(rc)
            receipt["uid"] = approval.uid
            decision = evaluate_commission_result(
                approval={"device_id": approval.device_id, "uid": approval.uid,
                          "nonce": approval.nonce, "floor": approval.floor,
                          "state": approval.state},
                receipt=receipt,
                uid_bound_to=uid_bound_to,
            )
            if decision["stop"] and not decision["accept"]:
                logger.warning("[ENV-ID] commission_result 拒绝 device=%s uid=%s reason=%s",
                               device_id, approval.uid, decision["reason"])
                return False
            if not decision["accept"]:
                logger.warning("[ENV-ID] commission_result 无变更 device=%s reason=%s",
                               device_id, decision["reason"])
                return True
            if bound is None:
                logger.warning("[ENV-ID] commission_result 批准 UID 无台账记录 device=%s", device_id)
                return False
            # 幂等：已确认批准重复回执不重复建 history / 不改状态
            if approval.state != APPROVAL_CONFIRMED:
                bound.state = IdentityState.REGISTERED
                bound.bound_device_id = device_id
                bound.identity_ready = True
                bound.boot_id = rc["boot_id"]
                approval.state = APPROVAL_CONFIRMED
                approval.confirmed_at = datetime.now(timezone.utc)
                if decision["write_history"]:
                    db.add(DeviceIdentityHistory(
                        device_id=device_id, uid=bound.uid,
                        bound_from=datetime.now(timezone.utc),
                        operator="commission-receipt",
                        reason=(f"approval={approval.id} result={rc['result']} "
                                f"boot_id={rc['boot_id']} nonce={rc['nonce']}")))
                db.add(EnvConfigAudit(
                    device_id=device_id, version=0, action="commission_confirm",
                    operator="device",
                    note=(f"approval={approval.id} nonce={rc['nonce']} "
                          f"floor={approval.floor} boot={rc['boot_id']} result={rc['result']}")))
                await db.commit()
                logger.info("[ENV-ID] ✅ 身份续接完成 device=%s uid=%s boot=%s",
                            device_id, bound.uid, rc["boot_id"])
            else:
                await db.commit()  # 幂等重复，无任何写入
        return True


    def _reported_is_trusted(self, ident, robot_id: str, uid: str) -> bool:
        """仅把没有绑定到其他终端的 UID 上报当作可信配置状态。"""
        if ident is None:
            return True  # 首次上报，未绑定，不顶替任何设备
        if ident.state == IdentityState.REGISTERED and ident.bound_device_id != robot_id:
            logger.warning("[ENV-CFG] UID 已绑定其他终端，不采信其配置状态 uid=%s bound=%s report=%s",
                           uid, ident.bound_device_id, robot_id)
            return False
        return True

    async def _upsert_reported(self, db, robot_id: str, uid: str, version: int,
                               hash_str: str, boot_id: int, source: str) -> None:
        """持久化设备已核实 reported_version/hash；只前进不回退（P0-3）。"""
        rep = (await db.execute(select(DeviceReportedConfig).where(
            DeviceReportedConfig.device_id == robot_id))).scalar_one_or_none()
        if rep is None:
            db.add(DeviceReportedConfig(
                device_id=robot_id, uid=uid, reported_version=version,
                reported_hash=hash_str, boot_id=boot_id, source=source,
                reported_at=datetime.now(timezone.utc)))
            return
        if version < rep.reported_version:
            logger.warning("[ENV-CFG] reported 版本回退忽略 device=%s 上报=%s 已存=%s",
                           robot_id, version, rep.reported_version)
            return
        if version == rep.reported_version and hash_str != rep.reported_hash:
            logger.warning("[ENV-CFG] reported 同版本指纹冲突 device=%s version=%s",
                           robot_id, version)
            return
        rep.uid = uid
        rep.reported_version = version
        rep.reported_hash = hash_str
        rep.boot_id = boot_id
        rep.source = source
        rep.reported_at = datetime.now(timezone.utc)

    async def _handle_env_config_status(self, robot_id: str, payload: dict):
        """固件上电/周期上报当前生效配置；reported 落库供版本分配使用。"""
        try:
            up = EnvConfigStatusUp(**payload)
        except Exception as exc:
            logger.warning("[ENV-CFG] status 字段不合规 robot=%s: %s", robot_id, exc)
            return True
        if up.device_id != robot_id:
            logger.warning("[ENV-CFG] status 身份不一致 topic=%s payload=%s", robot_id, up.device_id)
            return True
        uid = str(up.uid).strip().upper()
        if not self._ENV_UID_RE.match(uid):
            logger.warning("[ENV-CFG] status UID 非法 robot=%s uid=%r", robot_id, uid)
            return True
        version = int(up.version)
        hash_str = str(up.hash)
        async with AsyncSessionLocal() as db:
            ident = (await db.execute(select(DeviceIdentity).where(
                DeviceIdentity.uid == uid))).scalar_one_or_none()
            if ident is None:
                db.add(DeviceIdentity(uid=uid, firmware=up.firmware,
                    boot_id=int(up.boot_id or 0), state=IdentityState.PENDING_REGISTER))
                logger.warning("[ENV-CFG] 未知 UID 首报，进入待登记队列 robot=%s uid=%s", robot_id, uid)
            else:
                ident.firmware = up.firmware
                ident.boot_id = int(up.boot_id or 0)
            if self._reported_is_trusted(ident, robot_id, uid):
                await self._upsert_reported(db, robot_id, uid, version, hash_str,
                                            int(up.boot_id or 0), "status")
            # 在途版本：同版本同 hash 确认；设备已在更高版本则把在途结案，避免卡 PENDING
            pending = (await db.execute(select(EnvConfigRelease).where(
                EnvConfigRelease.device_id == robot_id,
                EnvConfigRelease.status == ReleaseStatus.PENDING)
                .order_by(desc(EnvConfigRelease.version)).limit(1))).scalar_one_or_none()
            if pending:
                if pending.version == version and str(pending.hash) == hash_str:
                    pending.status = ReleaseStatus.APPLIED
                    pending.applied_version = version
                    pending.applied_hash = hash_str
                    pending.applied_at = datetime.now(timezone.utc)
                    db.add(EnvConfigAudit(device_id=robot_id, version=version,
                        action="apply", operator="device",
                        new_version=version, new_hash=hash_str,
                        note="status 上报确认生效（result 丢失场景的补认）"))
                elif version > pending.version:
                    pending.status = ReleaseStatus.REJECTED
                    pending.failure_reason = f"设备当前版本 {version} 高于在途版本 {pending.version}，在途作废"
                    db.add(EnvConfigAudit(device_id=robot_id, version=pending.version,
                        action="reject", operator="device", new_hash=pending.hash,
                        note=pending.failure_reason))
            await db.commit()
        return True

    async def _handle_env_config_result(self, robot_id: str, payload: dict):
        """回执 version/hash 是"当前生效"，不是请求版本；旧版拒绝不永久卡 PENDING。"""
        try:
            up = EnvConfigResultUp(**payload)
        except Exception as exc:
            logger.warning("[ENV-CFG] result 字段不合规 robot=%s: %s", robot_id, exc)
            return True
        if up.device_id != robot_id:
            logger.warning("[ENV-CFG] result 身份不一致 topic=%s payload=%s", robot_id, up.device_id)
            return True
        result_text = {1: "新生效", 0: "重复免写", -1: "参数错误", -2: "旧版本",
                       -3: "同版本冲突", -4: "持久化失败", -5: "身份不匹配"}.get(
            up.result, f"未知码{up.result}")
        version = int(up.version)
        hash_str = str(up.hash)
        async with AsyncSessionLocal() as db:
            rep = (await db.execute(select(DeviceReportedConfig).where(
                DeviceReportedConfig.device_id == robot_id))).scalar_one_or_none()
            pending = (await db.execute(select(EnvConfigRelease).where(
                EnvConfigRelease.device_id == robot_id,
                EnvConfigRelease.status == ReleaseStatus.PENDING)
                .order_by(desc(EnvConfigRelease.version)).limit(1))).scalar_one_or_none()
            action, _ = classify_config_result(
                up.result,
                result_version=version,
                pending_version=pending.version if pending else None,
                pending_hash_str=str(pending.hash) if pending else None,
                result_hash_str=hash_str,
            )
            await self._upsert_reported(db, robot_id,
                                        rep.uid if rep else "", version, hash_str,
                                        rep.boot_id if rep else 0, "result")
            if action == "APPLY" and pending is not None:
                pending.status = ReleaseStatus.APPLIED
                pending.applied_version = version
                pending.applied_hash = hash_str
                pending.applied_at = datetime.now(timezone.utc)
                db.add(EnvConfigAudit(device_id=robot_id, version=version,
                    action="apply", operator="device", new_version=version, new_hash=hash_str,
                    note=f"设备回执 result={up.result}({result_text})"))
            elif action == "REJECT_STALE" and pending is not None:
                pending.status = ReleaseStatus.REJECTED
                pending.failure_reason = f"设备拒绝/已超前 result={up.result}({result_text})；在途作废"
                db.add(EnvConfigAudit(device_id=robot_id, version=pending.version,
                    action="reject", operator="device", new_hash=pending.hash,
                    note=pending.failure_reason))
            elif action == "KEEP_PENDING" and pending is not None:
                pending.failure_reason = f"设备暂不可写 result={up.result}({result_text})，保留 PENDING 待重试"
                db.add(EnvConfigAudit(device_id=robot_id, version=pending.version,
                    action="fail", operator="device", new_hash=pending.hash,
                    note=pending.failure_reason))
            elif pending is None:
                logger.warning("[ENV-CFG] result 无在途 release device=%s version=%s result=%s",
                               robot_id, version, up.result)
            await db.commit()
        logger.info("[ENV-CFG] result robot=%s version=%s result=%s(%s) action=%s",
                    robot_id, version, up.result, result_text, action)
        return True

    async def _handle_image_notify(self, robot_id: str, payload: dict):
        pm = self._validate_point_mapping(payload)
        logger.info(f"[MQTT-V9] 📷 图片通知 robot={robot_id} url={payload.get('image_url')}"
                    + (f" @ {pm['chassis_point']}" if pm else ""))

    async def _push_realtime(self, device_id, greenhouse_id, ts, data, robot_status, pm,
                             company_id=None):
        data = _normalize_realtime_data(data)
        if company_id is None:
            company_id = await self._company_of(device_id)
        try:
            redis = await get_redis()
            cache = CacheService(redis, company_id=company_id)
            await cache.set_device_online(device_id, True)
            await cache.set_device_status(device_id, {
                "online": True, "last_seen": datetime.now(timezone.utc).isoformat(),
                "data": data, "robot_status": robot_status, "point_mapping": pm,
            })
            if not company_id:
                _note_companyless("telemetry_updates", "realtime")
            else:
                await cache.publish("telemetry_updates", {
                    "device_id": device_id, "greenhouse_id": greenhouse_id,
                    "timestamp": ts.isoformat(), "data": data,
                    "robot_status": robot_status, "point_mapping": pm,
                })
        except Exception as e:
            logger.error(f"[MQTT-V9] Redis推送失败: {e}")


mqtt_service = MQTTService()
