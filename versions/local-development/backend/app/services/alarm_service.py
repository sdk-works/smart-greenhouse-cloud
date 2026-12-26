"""
alarm_service.py — 设备告警：判定、去重、留痕、广播

为什么要有这一层（2026-11-03）：
  在此之前，"异常"只停在日志里——车端 fault_codes 进内存不落库、环境阈值配置项
  零处读取、离线只靠 Redis key 自然过期、前端铃铛监听了一个后端从不 publish 的
  type。结果是设备坏了没人知道，直到有人主动去翻设备列表。

本模块只做三件事，边界明确：
  1. 判定（reconcile_device）：拿"这一刻的事实"（故障码、在线、最后上报）与
     库里"已知的活跃告警"对账，该生就生、该消就消。判定不依赖历史状态机，
     重启后第一轮就能自愈，不会留下永久的僵尸告警。
  2. 去重：同一设备同一 code 只保留一条未恢复告警，持续异常只累计 occurrences，
     不刷屏。
  3. 广播：变更后 publish 到 alarm_updates:<company>，前端铃铛据此更新。

两条规则（本轮范围）：
  - 车端故障码 FAULT:<name>：来源 teleop relay 的最新 state 帧。
  - 离线 OFFLINE：超过宽限期无任何上报证据。从未接入过的设备不告警
    （"还没接进来"不等于"坏了"），否则一注册就满屏红。
环境阈值（温度/CO2/湿度）本轮不启用：配置项存在但没有可信的越限判定口径，
先不制造假告警。
"""
import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import select, text

from app.core.company_scope import DEFAULT_COMPANY_ID
from app.core.database import AsyncSessionLocal
from app.core.redis import CacheService, get_redis
from app.models.models import Alarm, Device, Greenhouse
from app.services.teleop_relay import relay

log = logging.getLogger(__name__)

# 离线宽限：心跳 60s、Redis 在线键 120s。取 5 分钟，容忍一次漏发/网络抖动，
# 又不会让"车断电后两小时仍显示在线"继续存在。
OFFLINE_GRACE_SECONDS = int(os.getenv("ALARM_OFFLINE_GRACE_SECONDS", "300"))
# 对账周期。20s 足够把"车端故障 → 页面红点"控制在可感知范围内，
# 又不会因为 10Hz 的 state 帧而把数据库写爆。
WATCHDOG_INTERVAL_SECONDS = int(os.getenv("ALARM_WATCHDOG_INTERVAL_SECONDS", "20"))
# 活跃告警的 last_seen 刷新间隔：避免每轮对账都写一次库
DEDUP_REFRESH_SECONDS = 60
# Redis 在线键缺失时的兜底窗口（与 workbench._device_summary 同一口径）
LAST_SEEN_FALLBACK_SECONDS = 600

ALARM_CHANNEL = "alarm_updates"

CODE_OFFLINE = "OFFLINE"
# 2026-11-20 P2：德发拉取超期。证据只看 telemetry 实际入库时间，
# 不依据厂家 comm_sta / valid（含义未确认）。阈值随分时轮询表自适应。
CODE_PULL_STALE = "PULL_STALE:"
CODE_PULL_LINK_DOWN = "PULL_LINK_DOWN"
# 分时轮询表（与直播间 defa-poller.py 的 POLL_SCHEDULE_BJT 必须一致）
_POLL_SCHEDULE_BJT = [(0, 4, 300), (4, 5, 120), (5, 6, 60),
                      (6, 22, 30), (22, 23, 60), (23, 24, 120)]
PULL_TOLERANCE = int(os.getenv("ALARM_PULL_TOLERANCE", "3"))
PULL_MIN_THRESHOLD = int(os.getenv("ALARM_PULL_MIN_THRESHOLD_SECONDS", "600"))
PULL_LINK_MIN_PEERS = int(os.getenv("ALARM_PULL_LINK_MIN_PEERS", "2"))
# 服务启动宽限：重启后这段时间内不判拉取超期（覆盖重启/部署窗口）
PULL_RESTART_GRACE = int(os.getenv("ALARM_PULL_RESTART_GRACE_SECONDS", "300"))
_PROCESS_STARTED_AT = datetime.now(timezone.utc)


def _poll_interval_bjt(ts: datetime) -> int:
    h = ts.astimezone(timezone(timedelta(hours=8))).hour
    for start, end, sec in _POLL_SCHEDULE_BJT:
        if start <= h < end:
            return sec
    return 30


def pull_stale_threshold(now: datetime) -> int:
    """当前时刻的单棚超期阈值（秒）= max(轮询周期*容忍, 退避上限*容忍, 绝对下限)。

    退避上限 60s 与采集器 backoff 上限一致。
    """
    iv = _poll_interval_bjt(now)
    return max(iv * PULL_TOLERANCE, 60 * PULL_TOLERANCE, PULL_MIN_THRESHOLD)
CODE_FAULT_PREFIX = "FAULT:"

STATUS_ACTIVE = "active"
STATUS_ACKED = "acked"
STATUS_RESOLVED = "resolved"

# ── 故障码释义 ────────────────────────────────────────────────
# 名称来自车端 protocol.FAULT_NAMES（0x01..0x0E 全表）。页面直接显示中文，
# 不让运维去查十六进制表。
FAULT_TEXT = {
    "ultrasonic_triggered": "超声波避障触发",
    "estop_triggered": "急停按钮按下",
    "park_brake_triggered": "驻车制动触发",
    "charging": "充电中",
    "front_left_drive_fault": "左前驱动故障",
    "front_right_drive_fault": "右前驱动故障",
    "rear_left_drive_fault": "左后驱动故障",
    "rear_right_drive_fault": "右后驱动故障",
    "front_left_steer_fault": "左前转向故障",
    "front_right_steer_fault": "右前转向故障",
    "rear_left_steer_fault": "左后转向故障",
    "rear_right_steer_fault": "右后转向故障",
    "remote_timeout": "遥控链路超时",
    "watchdog": "底盘看门狗触发",
}

# 充电不是故障：车上报它是为了说明"为什么不动"，报警只会制造噪音。
IGNORED_FAULTS = {"charging"}

# 影响行驶安全 / 需要人到现场的，直接 critical；其余是 warning。
CRITICAL_FAULTS = {
    "estop_triggered",
    "front_left_drive_fault", "front_right_drive_fault",
    "rear_left_drive_fault", "rear_right_drive_fault",
    "front_left_steer_fault", "front_right_steer_fault",
    "rear_left_steer_fault", "rear_right_steer_fault",
}


def fault_text(name: str) -> str:
    return FAULT_TEXT.get(name) or f"未知故障 {name}"


def fault_level(name: str) -> str:
    if name in CRITICAL_FAULTS or name.startswith("unknown_"):
        return "critical"
    return "warning"


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def alarm_dict(row: Alarm) -> Dict[str, Any]:
    """对外结构。字段名与前端 alarmView 一一对应，不做二次映射。"""
    return {
        "id": row.id,
        "device_id": row.device_id,
        "device_name": row.device_name,
        "device_pk": row.device_pk,
        "greenhouse_id": row.greenhouse_id,
        "code": row.code,
        "kind": row.kind,
        "level": row.level,
        "title": row.title,
        "detail": row.detail,
        "status": row.status,
        "occurrences": row.occurrences,
        "first_seen_at": _iso(row.first_seen_at),
        "last_seen_at": _iso(row.last_seen_at),
        "acked_at": _iso(row.acked_at),
        "acked_by": row.acked_by,
        "resolved_at": _iso(row.resolved_at),
        "resolve_reason": row.resolve_reason,
        "extra": row.extra,
    }


def _event(kind: str, row: Alarm) -> Dict[str, Any]:
    """WS 推送体。type=alert 是前端既有约定，不要再造新类型。"""
    return {"type": "alert", "event": kind, "alarm": alarm_dict(row),
            "ts": datetime.now(timezone.utc).isoformat()}


async def publish(events: Sequence[Dict[str, Any]], company_id: Optional[str]) -> None:
    """广播到本公司频道。推送失败不能影响判定结果，异常只记日志。"""
    if not events:
        return
    try:
        redis = await get_redis()
        cache = CacheService(redis, company_id or DEFAULT_COMPANY_ID)
        for ev in events:
            await cache.publish(ALARM_CHANNEL, ev)
    except Exception as exc:      # Redis 抖动时"告警已落库"仍是事实
        log.warning(f"[alarm] 广播失败（已落库，不影响页面对账）: {exc}")


async def _active_row(db, device_pk: str, code: str) -> Optional[Alarm]:
    return (await db.execute(
        select(Alarm).where(
            Alarm.device_pk == device_pk,
            Alarm.code == code,
            Alarm.status != STATUS_RESOLVED,
        ).order_by(Alarm.first_seen_at.desc()).limit(1)
    )).scalars().first()


async def _raise(db, device: Device, code: str, *, kind: str, level: str,
                 title: str, detail: Optional[str] = None,
                 company_id: Optional[str] = None,
                 extra: Optional[Dict[str, Any]] = None) -> Tuple[Alarm, bool]:
    """幂等 raise：已存在未恢复告警则只累计，不新建。返回 (行, 是否新建)。

    不在这里 commit —— 调用方把一台设备的全部判定一次性提交，
    避免"广播出去了但事务还没提交"的假状态。
    """
    now = datetime.now(timezone.utc)
    row = await _active_row(db, device.id, code)
    if row is not None:
        # 节流：对账每 20s 一轮，若每轮都 UPDATE，occurrences 会变成"轮次数"而不是
        # "发生了多少次"，离线 detail 里的分钟数也会让每轮都写库。只在刷新窗口到了
        # 或等级变化时才落一次。
        last = row.last_seen_at
        due = last is None or (now - last).total_seconds() >= DEDUP_REFRESH_SECONDS
        if due or row.level != level:
            row.last_seen_at = now
            row.occurrences = (row.occurrences or 1) + 1
            row.level = level
            row.title = title
            if detail:
                row.detail = detail
            if extra is not None:
                row.extra = extra
        return row, False

    row = Alarm(
        company_id=company_id or DEFAULT_COMPANY_ID,
        greenhouse_id=device.greenhouse_id,
        device_pk=device.id,
        device_id=device.device_id,
        device_name=device.name,
        code=code, kind=kind, level=level, title=title, detail=detail,
        status=STATUS_ACTIVE, occurrences=1,
        first_seen_at=now, last_seen_at=now, extra=extra,
    )
    db.add(row)
    await db.flush()          # 拿到默认值，不提交
    return row, True


async def _resolve(db, row: Alarm, reason: str) -> bool:
    if row.status == STATUS_RESOLVED:
        return False
    row.status = STATUS_RESOLVED
    row.resolved_at = datetime.now(timezone.utc)
    row.resolve_reason = reason
    return True


async def _active_of(db, device_pk: str, prefix: str) -> List[Alarm]:
    return list((await db.execute(
        select(Alarm).where(
            Alarm.device_pk == device_pk,
            Alarm.status != STATUS_RESOLVED,
            Alarm.code.like(f"{prefix}%"),
        )
    )).scalars().all())


async def reconcile_device(db, device: Device, *, faults: Sequence[str],
                           online: bool, last_seen: Optional[datetime],
                           company_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """把"这一刻的事实"与"已知活跃告警"对账。返回需要广播的事件（未提交由调用方 commit）。"""
    now = datetime.now(timezone.utc)
    events: List[Dict[str, Any]] = []

    # ── 1. 车端故障码 ──
    current = {str(f) for f in (faults or []) if f}
    actionable = current - IGNORED_FAULTS
    for name in sorted(actionable):
        row, created = await _raise(
            db, device, CODE_FAULT_PREFIX + name,
            kind="fault", level=fault_level(name),
            title=fault_text(name),
            detail=f"车端上报故障码 {name}",
            company_id=company_id, extra={"fault_code": name},
        )
        if created:
            events.append(_event("raised", row))

    for row in await _active_of(db, device.id, CODE_FAULT_PREFIX):
        name = row.code[len(CODE_FAULT_PREFIX):]
        # charging 从不建告警；这里只处理"曾经报过、现在没报了"的
        if name not in actionable:
            if await _resolve(db, row, "fault_cleared"):
                events.append(_event("resolved", row))

    # ── 2. 离线 ──
    offline_row = await _active_row(db, device.id, CODE_OFFLINE)
    if online:
        if offline_row is not None and await _resolve(db, offline_row, "back_online"):
            events.append(_event("resolved", offline_row))
    else:
        # 从未上报过的设备（last_seen 为空）不告警：那是"未接入"，不是"掉了"。
        stale = last_seen is not None and (now - last_seen).total_seconds() >= OFFLINE_GRACE_SECONDS
        if stale:
            minutes = int((now - last_seen).total_seconds() // 60)
            row, created = await _raise(
                db, device, CODE_OFFLINE,
                kind="offline", level="warning",
                title="设备离线",
                detail=f"已 {minutes} 分钟没有任何上报（最后上报 {last_seen.isoformat()}）",
                company_id=company_id,
                extra={"last_seen": last_seen.isoformat(), "silent_minutes": minutes},
            )
            if created:
                events.append(_event("raised", row))

    return events


# ── 在线判定 ──────────────────────────────────────────────────
async def _is_online(cache: CacheService, device: Device,
                     state: Dict[str, Any]) -> bool:
    """在线证据按可信度排序：车端 teleop 实时帧 > Redis 在线键 > last_seen 兜底。

    Redis 在线键只由 MQTT 心跳/遥测写；巡检车走 WS 通道，MQTT 停了不代表掉线，
    所以 teleop 帧优先——否则车在动却被判离线。
    """
    age = state.get("feedback_age_ms")
    try:
        conn = relay.device_info(device.device_id)
    except Exception:
        conn = None
    if conn is not None and (age is None or age <= 3000):
        return True
    try:
        if await cache.get_device_online(device.device_id):
            return True
    except Exception:
        pass
    if device.last_seen is not None:
        delta = (datetime.now(timezone.utc) - device.last_seen).total_seconds()
        return delta <= LAST_SEEN_FALLBACK_SECONDS
    return False


# ── 德发拉取超期（2026-11-20 P2）────────────────────────────────

PULL_TARGET_PREFIX = "defa-lid-"


async def _last_success_map(db, device_ids) -> Dict[str, Optional[datetime]]:
    """每台设备最近一条**成功入库**的 telemetry.timestamp。

    这是唯一的盯数据证据：真的在库里落了行，才算"拉取成功"。
    不看 comm_sta / valid（厂家含义未确认，不能据此判故障）。
    """
    if not device_ids:
        return {}
    rows = (await db.execute(text(
        """
        SELECT d.device_id, max(t.timestamp) AS last_ts
        FROM telemetry t
        JOIN devices d ON d.id = t.device_id
        WHERE d.device_id = ANY(:ids)
        GROUP BY d.device_id
        """
    ), {"ids": list(device_ids)})).fetchall()
    out = {r[0]: r[1] for r in rows}
    for d in device_ids:
        out.setdefault(d, None)
    return out


async def reconcile_pull_stale(db, defa_devices, *, now: Optional[datetime] = None,
                               company_of=None) -> List[Dict[str, Any]]:
    """对所有德发棚做拉取超期对账。返回待广播事件（调用方 commit）。

    区分三种情形：
      单棚超期  → PULL_STALE:<dev>（链路还在，某棚拿不到）
      全部超期  → PULL_STALE 全部 + 额外一条 PULL_LINK_DOWN（整体链路故障）
      从未成功  → 不告警（首次接入/未接进来 ≠ 坏了）
    """
    if not defa_devices:
        return []
    now = now or datetime.now(timezone.utc)
    events: List[Dict[str, Any]] = []

    # 重启宽限：服务刚起来，给采集器把第一轮跑完的时间
    if (now - _PROCESS_STARTED_AT).total_seconds() < PULL_RESTART_GRACE:
        return []

    ids = [d.device_id for d in defa_devices]
    lasts = await _last_success_map(db, ids)
    thr = pull_stale_threshold(now)

    stale, seen, ok = [], [], []
    for dev in defa_devices:
        ls = lasts.get(dev.device_id)
        if ls is None:
            continue                       # 从未成功：不判、不告警
        seen.append(dev)
        age = (now - ls).total_seconds()
        if age > thr:
            stale.append((dev, int(age)))
        else:
            ok.append(dev)

    # 整体链路故障：所有"有成功记录"的棚同时超期
    link_down = (len(seen) >= PULL_LINK_MIN_PEERS and len(stale) == len(seen) and len(stale) > 0)

    for dev, age in stale:
        cid = company_of(dev) if company_of else None
        title = "数据拉取超期"
        detail = (f"最近一次成功入库在 {age} 秒前（阈值 {thr}s，当前轮询周期 "
                  f"{_poll_interval_bjt(now)}s）。采集链路未能更新该棚数据。")
        row, created = await _raise(
            db, dev, CODE_PULL_STALE + dev.device_id,
            kind="pull_stale", level="warning" if age < thr * 3 else "critical",
            title=title, detail=detail, company_id=cid,
            extra={"last_success_age_s": age, "threshold_s": thr,
                   "poll_interval_s": _poll_interval_bjt(now),
                   "link_down": link_down},
        )
        if created:
            events.append(_event("raised", row))

    # 恢复
    for dev in ok:
        row = await _active_row(db, dev.id, CODE_PULL_STALE + dev.device_id)
        if row is not None and await _resolve(db, row, "pull_recovered"):
            events.append(_event("resolved", row))

    # 链路级告警：挂在任一德发设备上（用第一台作为载体，code 已区分）
    carrier = defa_devices[0]
    link_row = await _active_row(db, carrier.id, CODE_PULL_LINK_DOWN)
    if link_down:
        cid = company_of(carrier) if company_of else None
        title = "德发采集链路整体故障"
        detail = (f"{len(stale)} 个棚同时超过阈值（{thr}s）无新数据，"
                  f"判定为采集链路整体故障而非单棚问题。")
        row, created = await _raise(
            db, carrier, CODE_PULL_LINK_DOWN, kind="pull_link", level="critical",
            title=title, detail=detail, company_id=cid,
            extra={"stale_count": len(stale), "threshold_s": thr},
        )
        if created:
            events.append(_event("raised", row))
    elif link_row is not None and await _resolve(db, link_row, "link_recovered"):
        events.append(_event("resolved", link_row))

    return events


async def watchdog_once() -> Dict[str, int]:
    """对账一轮。任何单台设备的异常都不该让整轮停摆。"""
    raw = {"scanned": 0, "raised": 0, "resolved": 0}
    async with AsyncSessionLocal() as db:
        devices = list((await db.execute(select(Device))).scalars().all())
        companies = {g.id: g.company_id for g in
                     (await db.execute(select(Greenhouse))).scalars().all()}
        try:
            redis = await get_redis()
            cache = CacheService(redis)
        except Exception as exc:
            log.warning(f"[alarm] Redis 不可用，本轮跳过: {exc}")
            return raw

        for device in devices:
            raw["scanned"] += 1
            try:
                state = relay.last_state(device.device_id) or {}
                faults = state.get("fault_codes") or []
                online = await _is_online(cache, device, state)
                events = await reconcile_device(
                    db, device, faults=faults, online=online,
                    last_seen=device.last_seen,
                    company_id=companies.get(device.greenhouse_id),
                )
                if events:
                    await db.commit()
                    for ev in events:
                        raw["raised" if ev["event"] == "raised" else "resolved"] += 1
                    await publish(events, companies.get(device.greenhouse_id))
                else:
                    await db.commit()   # 可能是 last_seen 累计，仍需落库
            except Exception as exc:
                await db.rollback()
                log.warning(f"[alarm] 设备 {device.device_id} 对账失败: {exc}")

        # ── 2026-11-20 P2：德发拉取超期（独立 try，失败不影响上面的对账）──
        try:
            defa_devs = [d for d in devices
                         if (d.device_id or "").startswith(PULL_TARGET_PREFIX)]
            if defa_devs:
                pevents = await reconcile_pull_stale(
                    db, defa_devs,
                    company_of=lambda d: companies.get(d.greenhouse_id),
                )
                if pevents:
                    await db.commit()
                    for ev in pevents:
                        raw["raised" if ev["event"] == "raised" else "resolved"] += 1
                    await publish(pevents, None)
                    log.info("[alarm] 拉取超期对账：%s", 
                             ", ".join(f"{e['event']}:{e.get('code')}" for e in pevents))
                else:
                    await db.commit()
        except Exception as exc:
            await db.rollback()
            log.warning(f"[alarm] 拉取超期对账失败（不影响其他规则）: {exc}")
    return raw


_watchdog_task: Optional[asyncio.Task] = None


async def watchdog_loop() -> None:
    """常驻对账任务。启动后先等 5s，避开 init_db / MQTT 抢连接的时刻。"""
    await asyncio.sleep(5)
    while True:
        try:
            stats = await watchdog_once()
            if stats["raised"] or stats["resolved"]:
                log.info(f"[alarm] 对账：扫描 {stats['scanned']}，新增 {stats['raised']}，恢复 {stats['resolved']}")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("[alarm] 对账循环异常，继续下一轮")
        await asyncio.sleep(WATCHDOG_INTERVAL_SECONDS)


def start_watchdog() -> asyncio.Task:
    global _watchdog_task
    if _watchdog_task is None or _watchdog_task.done():
        _watchdog_task = asyncio.create_task(watchdog_loop())
    return _watchdog_task


def stop_watchdog() -> None:
    global _watchdog_task
    if _watchdog_task is not None and not _watchdog_task.done():
        _watchdog_task.cancel()
    _watchdog_task = None


# ── 人工动作 ──────────────────────────────────────────────────
async def ack(db, row: Alarm, user_id: Optional[str]) -> Alarm:
    """确认 ≠ 恢复。确认只表示"人已经看到了"，异常可能还在，状态保持未恢复。"""
    if row.status == STATUS_RESOLVED:
        return row
    row.status = STATUS_ACKED
    row.acked_at = datetime.now(timezone.utc)
    row.acked_by = user_id
    await db.commit()
    await publish([_event("acked", row)], row.company_id)
    return row


async def resolve_manual(db, row: Alarm, user_id: Optional[str],
                         reason: str = "manual") -> Alarm:
    if await _resolve(db, row, reason):
        row.extra = {**(row.extra or {}), "resolved_by": user_id}
        await db.commit()
        await publish([_event("resolved", row)], row.company_id)
    return row
