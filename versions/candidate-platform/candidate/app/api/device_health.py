"""设备健康状态聚合（四维度）

为什么需要这个：
  原来的 is_online 只看「120 秒内有没有遥测」，把三件不同的事混成一个状态：
    1. DTU 的 MQTT 连接是否正常
    2. 有没有在传数据
    3. 传感器到底读到了没有
  结果是「DTU 连着但传感器全读不到」这种最常见故障，界面上显示成「在线」，
  运维看不出问题。JY003 就是典型：valid=[0,0,0,0,0,0,0,0] 但显示在线。

四个维度分开表达：
  link   —— DTU 的 MQTT 连接（查 EMQX）
  flow   —— 数据流（查 Redis 标记 + 最近遥测时间）
  acq    —— 采集结果（解析最近一条遥测的 valid 数组）
  config —— 配置状态（查 env_config_releases / env_config_reported）
"""
import os
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import get_current_user
from app.core.company_scope import is_platform, company_filter
from app.core.database import get_db
from app.core.redis import CacheService, get_redis
from app.models.models import Device, Telemetry, User, Greenhouse

logger = logging.getLogger(__name__)

router = APIRouter()

EMQX_BASE = "http://127.0.0.1:18083/api/v5"

# 数据流判定阈值：超过这个时间没收到遥测就算「静默」
# 与 Redis 在线标记的 120 秒保持一致，避免两个口径互相矛盾
FLOW_SILENT_SECONDS = 120

# 采集通道顺序，与固件 data.valid 数组一一对应
CHANNEL_NAMES = [
    "air_temp", "air_humi", "co2", "light",
    "pressure", "soil_temp", "soil_humi", "soil_ec",
]
CHANNEL_LABELS = {
    "air_temp": "空气温度", "air_humi": "空气湿度", "co2": "CO2",
    "light": "光照", "pressure": "气压",
    "soil_temp": "土壤温度", "soil_humi": "土壤湿度", "soil_ec": "土壤EC",
}


async def _emqx_token() -> Optional[str]:
    """取 EMQX API token。失败返回 None，调用方降级为 UNKNOWN。"""
    username=os.getenv("EMQX_DASHBOARD_USERNAME","")
    password=os.getenv("EMQX_DASHBOARD_PASSWORD","")
    if not username or not password:return None
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            r = await c.post(f"{EMQX_BASE}/login",
                             json={"username": username, "password": password})
            if r.status_code == 200:
                return r.json().get("token")
    except Exception as e:
        logger.warning(f"[HEALTH] EMQX 登录失败: {e}")
    return None


async def _emqx_clients() -> Dict[str, Dict[str, Any]]:
    """拉全部客户端，返回 {client_id: 客户端信息}。

    用 client_id 匹配 DTU 序列号——DTU 配置页的 Client ID 就是模块 SN。
    失败返回空字典，调用方按 UNKNOWN 处理，不误判成离线。
    """
    token = await _emqx_token()
    if not token:
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    try:
        async with httpx.AsyncClient(timeout=8) as c:
            r = await c.get(f"{EMQX_BASE}/clients",
                            params={"limit": 500},
                            headers={"Authorization": f"Bearer {token}"})
            if r.status_code != 200:
                return {}
            for it in r.json().get("data", []):
                cid = it.get("clientid")
                if cid:
                    out[cid] = it
    except Exception as e:
        logger.warning(f"[HEALTH] EMQX 客户端列表失败: {e}")
    return out


# 德发设备 channels 的中文键 → 内部通道名。
# 德发只有 6 个通道（无气压、无土壤EC）。
DEFA_CHANNEL_MAP = {
    "空气温度": "air_temp",
    "空气湿度": "air_humi",
    "CO2浓度": "co2",
    "光照强度": "light",
    "土壤温度": "soil_temp",
    "土壤湿度": "soil_humi",
}


def _acq_defa(raw: Dict[str, Any]) -> Dict[str, Any]:
    """德发设备采集判定。

    德发 raw_data 结构：
      {"valid":[1,1,...], "comm_sta":0, "comm_sta_abnormal":false,
       "channels":{"空气温度":{"raw":277,"coef":0.1,"unit":"℃"}, ...}}

    【关键】三个字段各有含义，缺一不可：
      comm_sta_abnormal  —— 设备自报通讯是否异常。True 就是传感器读不到，
                            这是最权威的判断依据，优先级最高。
      valid              —— 各通道本次采集是否有效。与 JY 系列语义一致，
                            全 0 表示全部通道无效。
      channels.raw       —— 上次读到的寄存器原始值。即使通讯异常，
                            这里也可能残留旧值，不能单独作为有效依据。

    上一版只看 channels.raw 有值就判 OK，导致 4 台通讯异常的设备
    （valid 全 0、comm_sta_abnormal=True）被显示成正常，
    其中一台土壤湿度还是 0.0%——那是无效值被当成了真实读数。
    """
    if not isinstance(raw, dict):
        return {"state": "UNKNOWN", "valid_count": 0, "total_count": 0,
                "failed_channels": [], "failed_labels": [],
                "note": "德发报文格式异常"}

    channels = raw.get("channels") if isinstance(raw.get("channels"), dict) else {}
    valid = raw.get("valid")
    abnormal = raw.get("comm_sta_abnormal")
    comm_sta = raw.get("comm_sta")

    total = len(DEFA_CHANNEL_MAP)

    # 1. 设备自报通讯异常 —— 最权威，直接判失败
    if abnormal is True:
        return {
            "state": "FAILED",
            "valid_count": 0,
            "total_count": total,
            "failed_channels": list(DEFA_CHANNEL_MAP.values()),
            "failed_labels": [CHANNEL_LABELS.get(k, k) for k in DEFA_CHANNEL_MAP.values()],
            "note": f"设备自报通讯异常（comm_sta={comm_sta}），传感器读数不可信",
        }

    # 2. valid 数组存在时以它为准（与 JY 系列一致）
    if isinstance(valid, list) and len(valid) > 0:
        n_valid = sum(1 for v in valid if v)
        # valid 可能按 8 通道上报，德发实际只有 6 个，取交集长度
        judged = min(len(valid), total)
        n_ok = sum(1 for i in range(judged) if valid[i])
        if n_ok == 0:
            return {
                "state": "FAILED", "valid_count": 0, "total_count": judged,
                "failed_channels": list(DEFA_CHANNEL_MAP.values()),
                "failed_labels": [CHANNEL_LABELS.get(k, k) for k in DEFA_CHANNEL_MAP.values()],
                "note": "全部通道采集无效（valid 全 0）",
            }
        if n_ok < judged:
            failed = [list(DEFA_CHANNEL_MAP.values())[i] for i in range(judged) if not valid[i]]
            return {
                "state": "PARTIAL", "valid_count": n_ok, "total_count": judged,
                "failed_channels": failed,
                "failed_labels": [CHANNEL_LABELS.get(k, k) for k in failed],
                "note": "部分通道采集无效",
            }
        return {
            "state": "OK", "valid_count": n_ok, "total_count": judged,
            "failed_channels": [], "failed_labels": [],
            "note": "全部通道采集有效",
        }

    # 3. 没有 valid 字段时，退回按 channels.raw 判断（老固件兼容）
    if not channels:
        return {"state": "UNKNOWN", "valid_count": 0, "total_count": 0,
                "failed_channels": [], "failed_labels": [],
                "note": "德发报文缺少 channels 与 valid，无法判断采集"}

    ok: List[str] = []
    failed: List[str] = []
    for zh_name, internal in DEFA_CHANNEL_MAP.items():
        ch = channels.get(zh_name)
        if not isinstance(ch, dict) or ch.get("raw") is None:
            failed.append(internal)
            continue
        try:
            float(ch["raw"])
            ok.append(internal)
        except (TypeError, ValueError):
            failed.append(internal)

    judged_total = len(ok) + len(failed)
    if judged_total == 0:
        state = "UNKNOWN"
    elif not ok:
        state = "FAILED"
    elif not failed:
        state = "OK"
    else:
        state = "PARTIAL"
    return {
        "state": state, "valid_count": len(ok), "total_count": judged_total,
        "failed_channels": failed,
        "failed_labels": [CHANNEL_LABELS.get(k, k) for k in failed],
        "note": "固件未上报 valid，按 channels 原始值判断",
    }

def _acq_state(raw: Dict[str, Any]) -> Dict[str, Any]:
    """解析采集结果，按设备报文类型分流。

    平台上有两代设备，raw_data 结构完全不同：
      JY 系列：{"data":{"temperature":..., "valid":[1,1,...]}}
      德发系列：{"valid":[0,0,...], "channels":{"空气温度":{"raw":277,...}}}

    valid 语义也不同（JY=数据有效，德发=标定确认），
    所以必须先按结构分流，不能统一按 data.valid 判。
    """
    raw = raw or {}

    if raw.get("source") == "defa" or isinstance(raw.get("channels"), dict):
        return _acq_defa(raw)

    data = raw.get("data") or {}
    valid = data.get("valid")

    if isinstance(valid, list) and len(valid) > 0:
        ok_idx = [i for i, v in enumerate(valid) if v]
        total = len(valid)
        n_ok = len(ok_idx)
        if n_ok == 0:
            state = "FAILED"
        elif n_ok == total:
            state = "OK"
        else:
            state = "PARTIAL"
        failed = [CHANNEL_NAMES[i] for i in range(min(total, len(CHANNEL_NAMES)))
                  if not valid[i]]
        return {
            "state": state,
            "valid_count": n_ok,
            "total_count": total,
            "failed_channels": failed,
            "failed_labels": [CHANNEL_LABELS.get(k, k) for k in failed],
        }

    # 老固件没有 valid：看关键字段是否有值
    keys = ["temperature", "humidity", "co2", "light",
            "pressure", "soil_temperature", "soil_moisture", "soil_ec"]
    n_ok = sum(1 for k in keys if data.get(k) is not None)
    if n_ok == 0:
        state = "FAILED"
    elif n_ok == len(keys):
        state = "OK"
    else:
        state = "PARTIAL"
    return {
        "state": state,
        "valid_count": n_ok,
        "total_count": len(keys),
        "failed_channels": [],
        "failed_labels": [],
        "note": "固件未上报 valid 数组，按字段是否有值推断",
    }


async def _dtu_sn_map(db: AsyncSession) -> Dict[str, str]:
    """dtu_id(DTU 模块 SN) -> device_id(业务编号)。

    平台没有独立的 SN 映射表，映射只存在于 dtu_v2_binding。
    查不到就是查不到，返回空字典，调用方降级处理。
    """
    from sqlalchemy import text as _text
    try:
        rows = (await db.execute(_text(
            "select dtu_id, device_id from dtu_v2_binding "
            "where device_id is not null"
        ))).all()
        return {str(r[0]): str(r[1]) for r in rows}
    except Exception as e:
        logger.warning(f"[HEALTH] 读 dtu_v2_binding 失败: {e}")
        return {}


async def _health_of(db: AsyncSession, device: Device,
                     clients: Dict[str, Dict[str, Any]],
                     sn_map: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    did = device.device_id
    sn_map = sn_map or {}

    # ── 1. 数据流先算：链路判定要用它兜底 ──────────────────
    row = (await db.execute(
        select(Telemetry).where(Telemetry.device_id == device.id)
        .order_by(desc(Telemetry.timestamp)).limit(1)
    )).scalars().first()

    now = datetime.now(timezone.utc)
    if row is None:
        flow = {"state": "NEVER", "last_seen": None, "gap_seconds": None}
    else:
        ts = row.timestamp
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        gap = int((now - ts).total_seconds())
        flow = {
            "state": "FLOWING" if gap <= FLOW_SILENT_SECONDS else "SILENT",
            "last_seen": ts.isoformat(),
            "gap_seconds": gap,
            "msg_id": row.msg_id,
        }

    # ── 2. 链路：DTU 的 MQTT 连接 ─────────────────────────
    # EMQX 的 Client ID 是 DTU 模块 SN，不是业务编号。
    # 平台没有独立 SN 映射表，只有 dtu_v2_binding 里少数几条。
    # 因此三级降级，宁可不判也不误判：
    #   a) 有 SN 映射 → 精确查 EMQX
    #   b) 查不到映射但数据还在流 → 链路必然通（数据能上来就说明连上了，
    #      这是物理事实，比 EMQX 查询更可靠）
    #   c) 都不满足 → UNKNOWN，不判掉线
    client_ids = []
    cfg = device.config or {}
    for key in ("client_id", "dtu_sn", "dtu_client_id"):
        v = cfg.get(key)
        if v:
            client_ids.append(str(v))
    # 反查：哪个 SN 映射到本设备
    for sn, dev in sn_map.items():
        if dev == did and sn != did:
            client_ids.append(sn)

    link: Dict[str, Any] = {"state": "UNKNOWN", "client_id": None}

    if client_ids:
        hit = next((c for c in client_ids if c in clients), None)
        if hit:
            info = clients[hit]
            link = {
                "state": "DISCONNECTED" if info.get("connected") is False else "CONNECTED", "client_id": hit,
                "source": "EMQX",
                "connected_at": info.get("connected_at"),
                "ip": info.get("ip_address"),
                "proto": info.get("proto_name"),
            }
        elif flow["state"] == "FLOWING":
            # 有 SN 记录但 EMQX 查不到，同时数据还在流。
            # 数据能上来说明连接必然存在（物理事实），
            # 查不到多半是 SN 记录本身不准（例如 dtu_id 误存成业务编号）。
            # 查不到不足以判掉线，标 UNKNOWN 并说明原因。
            link = {"state": "UNKNOWN", "client_id": client_ids[0],
                    "source": "INFERRED",
                    "note": ("EMQX 未查到该 Client ID，但数据仍在流动，"
                             "推断链路正常；SN 记录可能不准确（"
                             f"记录值 {client_ids[0]}）")}
        elif clients:
            # EMQX 可达、查不到连接、且数据也不流 → 可以判定掉线
            link = {"state": "DISCONNECTED", "client_id": client_ids[0],
                    "source": "EMQX",
                    "note": "EMQX 中无此 Client ID 的连接，且数据已停止"}
        else:
            link = {"state": "UNKNOWN", "client_id": client_ids[0],
                    "note": "EMQX 不可达，无法判断链路"}
    elif flow["state"] == "FLOWING":
        # 没有 SN 映射，但 2 分钟内还在收数据 → 链路一定是通的
        link = {"state": "CONNECTED", "client_id": None,
                "source": "INFERRED",
                "note": "平台未存该设备的 DTU SN，按「数据仍在流动」推断链路正常"}
    elif not clients:
        link = {"state": "UNKNOWN", "client_id": None,
                "note": "EMQX 不可达且无 SN 映射，无法判断链路"}
    else:
        link = {"state": "UNKNOWN", "client_id": None,
                "note": "平台未存该设备的 DTU SN，且无近期数据，无法判断链路"}

    # ── 3. 采集：解析最近一条的 valid ─────────────────────
    acq = _acq_state(row.raw_data or {}) if row is not None else {
        "state": "UNKNOWN", "valid_count": 0, "total_count": 0,
        "failed_channels": [], "failed_labels": [],
        "note": "从未收到遥测，无法判断采集",
    }
    # 2026-12-24 阶段E：补传样本不得冒充实时读数。
    # acq 依据的是"最近一条入库报文"，断网补传时该样本可能很旧；
    # time_quality=0 表示无可信采样时间——把采样时间与接收时间一并给出，
    # 并显式标注样本时效性，页面/运维可区分"实时采集结果"与"补传历史样本"。
    if row is not None:
        acq["received_at"] = row.timestamp.isoformat() if row.timestamp else None
        acq["sampled_at"] = row.sampled_at.isoformat() if row.sampled_at else None
        acq["sample_time_quality"] = row.time_quality
        if row.time_quality == 0 or row.sampled_at is None:
            acq["sample_freshness"] = "unknown_sample_time"
            acq["note"] = ((acq.get("note") or "") +
                           "；最近样本无可信采样时间（可能为断网补传），"
                           "本结果不代表设备当前实时采集状态").strip("；")
        else:
            # 采样时间可信但明显陈旧（采样→接收间隔超过静默阈值）：
            # 同样是补传特征，不能因为"数据在流"就冒充实时读数。
            recv = row.timestamp.replace(tzinfo=timezone.utc) if row.timestamp.tzinfo is None else row.timestamp
            smp = row.sampled_at.replace(tzinfo=timezone.utc) if row.sampled_at.tzinfo is None else row.sampled_at
            lag = int((recv - smp).total_seconds())
            if lag > FLOW_SILENT_SECONDS:
                acq["sample_freshness"] = "stale_sample"
                acq["sample_lag_seconds"] = lag
                acq["note"] = ((acq.get("note") or "") +
                               f"；样本采样于 {lag // 60} 分钟前（疑似断网补传），"
                               "不代表设备当前实时采集状态").strip("；")
            else:
                acq["sample_freshness"] = "device_utc"

    # ── 4. 配置：下发版本 vs 设备核实版本 ─────────────────
    from app.models.env_config import EnvConfigRelease, DeviceReportedConfig
    rel = (await db.execute(
        select(EnvConfigRelease).where(EnvConfigRelease.device_id == did)
        .order_by(desc(EnvConfigRelease.version)).limit(1)
    )).scalars().first()
    rep = (await db.execute(
        select(DeviceReportedConfig).where(DeviceReportedConfig.device_id == did)
    )).scalars().first()

    applied_v = rel.version if rel is not None else None
    applied_status = str(rel.status) if rel is not None and rel.status else None
    reported_v = rep.reported_version if rep is not None else None

    if applied_v is None:
        config = {"state": "UNCONFIGURED", "applied_version": None,
                  "reported_version": reported_v,
                  "note": "从未下发配置，设备使用固件内置默认值"}
    elif applied_status and str(applied_status).upper() == "PENDING":
        config = {"state": "PENDING", "applied_version": applied_v,
                  "reported_version": reported_v,
                  "note": "已下发但设备未回执"}
    elif applied_status and str(applied_status).upper() == "REJECTED":
        config = {"state": "REJECTED", "applied_version": applied_v,
                  "reported_version": reported_v,
                  "note": "设备拒绝了该配置，请检查参数是否合法"}
    elif reported_v is not None and reported_v >= applied_v:
        config = {"state": "CONFIGURED", "applied_version": applied_v,
                  "reported_version": reported_v}
    else:
        config = {"state": "PENDING", "applied_version": applied_v,
                  "reported_version": reported_v,
                  "note": "设备未核实到最新版本"}

    return {"device_id": did, "link": link, "flow": flow,
            "acq": acq, "config": config}


def _summary(h: Dict[str, Any]) -> Dict[str, Any]:
    """给出一个能直接展示的总体结论，避免前端自己拼逻辑。

    优先级：链路断 > 没数据 > 采集失败 > 正常
    这样最严重的问题永远显示在最前面。
    """
    link, flow, acq = h["link"]["state"], h["flow"]["state"], h["acq"]["state"]

    if link == "DISCONNECTED":
        return {"level": "error", "text": "DTU 掉线", "code": "LINK_DOWN"}
    if link == "UNKNOWN" and flow == "FLOWING":
        # 数据在流但查不到链路：正常，只是没存 SN
        pass
    if flow == "NEVER":
        return {"level": "warn", "text": "从未上报数据", "code": "NO_DATA"}
    if flow == "SILENT":
        gap = h["flow"].get("gap_seconds") or 0
        return {"level": "warn", "text": f"数据中断 {gap // 60} 分钟",
                "code": "DATA_SILENT"}
    if acq == "FAILED":
        # 德发设备能自报通讯状态，比 JY 系列多一层信息：
        # 通讯异常说明传感器根本没读上，和「读到但值不合理」是两回事。
        note = (h["acq"].get("note") or "")
        if "通讯异常" in note:
            return {"level": "error", "text": "通讯异常，读不到传感器",
                    "code": "COMM_ABNORMAL", "detail": note}
        return {"level": "error", "text": "传感器采集失败",
                "code": "ACQ_FAILED", "detail": note}
    if acq == "PARTIAL":
        n = h["acq"].get("valid_count", 0)
        t = h["acq"].get("total_count", 0)
        return {"level": "warn", "text": f"部分通道异常（{n}/{t} 正常）",
                "code": "ACQ_PARTIAL"}
    # 走到这里说明：链路通、数据在流、采集有效。
    # 但这只是「设备与数据层面」无异常，不等于「作物生长条件正常」——
    # 平台目前没有作物适宜区间依据，无从判断 7℃ 对辣椒苗是冷还是适宜。
    # 所以这里不输出「正常」，只陈述客观状态。
    if h["config"]["state"] == "UNCONFIGURED":
        return {
            "level": "info",
            "text": "设备在线，数据在更新",
            "code": "OK_UNCONFIGURED",
            "detail": "采集配置未下发，设备使用出厂默认参数；"
                      "作物适宜范围未设置，暂不判断数值好坏。",
        }
    return {
        "level": "info",
        "text": "设备在线，数据在更新",
        "code": "OK",
        "detail": "作物适宜范围未设置，暂不判断数值好坏。",
    }


@router.get("/health")
async def list_device_health(db: AsyncSession = Depends(get_db),
                             user: User = Depends(get_current_user)):
    """全部设备的健康状态。一次拉 EMQX，避免 N 次请求。"""
    query=select(Device)
    if not is_platform(user):query=query.join(Greenhouse,Device.greenhouse_id==Greenhouse.id).where(company_filter(user,Greenhouse.company_id))
    devices = (await db.execute(query)).scalars().all()
    clients = await _emqx_clients()
    sn_map = await _dtu_sn_map(db)
    out = []
    for d in devices:
        try:
            h = await _health_of(db, d, clients, sn_map)
            h["name"] = d.name
            h["device_type"] = str(d.device_type) if d.device_type else None
            h["summary"] = _summary(h)
            out.append(h)
        except Exception as e:
            logger.error(f"[HEALTH] {d.device_id} 计算失败: {e}")
            out.append({"device_id": d.device_id, "name": d.name,
                        "error": str(e)[:200],
                        "summary": {"level": "warn", "text": "状态计算失败",
                                    "code": "ERROR"}})
    return {"items": out, "emqx_ok": bool(clients)}


@router.get("/{device_id}/health")
async def device_health(device_id: str, db: AsyncSession = Depends(get_db),
                        user: User = Depends(get_current_user)):
    query=select(Device).where(Device.device_id==device_id)
    if not is_platform(user):query=query.join(Greenhouse,Device.greenhouse_id==Greenhouse.id).where(company_filter(user,Greenhouse.company_id))
    dev = (await db.execute(query)).scalars().first()
    if dev is None:
        raise HTTPException(status_code=404, detail="设备不存在")
    clients = await _emqx_clients()
    sn_map = await _dtu_sn_map(db)
    h = await _health_of(db, dev, clients, sn_map)
    h["name"] = dev.name
    h["device_type"] = str(dev.device_type) if dev.device_type else None
    h["summary"] = _summary(h)
    # 与列表端点对齐：前端需要区分「EMQX 查不到」与「真离线」
    h["emqx_ok"] = bool(clients)
    return h


# ── 设备离线对账 ──────────────────────────────────────────────
# devices.status 只在上报时被写成 ONLINE，没有任何代码写回 OFFLINE，
# 于是它变成「曾经上线过」的痕迹而不是当前状态。
# 实测矛盾：is_online=True 3 台，status='online' 7 台。
#
# 这里补一个对账任务：把长时间没上报的 ONLINE 设备置为 OFFLINE。
# 阈值 5 分钟 = 生产节律 60s × 5，留足网络抖动容错。
OFFLINE_AFTER_SECONDS = FLOW_SILENT_SECONDS
_offline_task: Optional[asyncio.Task] = None


async def offline_reconcile_once() -> int:
    """把超时未上报的 ONLINE 设备置为 OFFLINE，返回改动条数。"""
    from sqlalchemy import update
    from app.core.database import AsyncSessionLocal

    cutoff = datetime.now(timezone.utc) - timedelta(seconds=OFFLINE_AFTER_SECONDS)
    async with AsyncSessionLocal() as db:
        stmt = (
            update(Device)
            .where(Device.status == "ONLINE")
            .where((Device.last_seen == None) | (Device.last_seen < cutoff))  # noqa: E711
            .values(status="OFFLINE")
        )
        r = await db.execute(stmt)
        await db.commit()
        return r.rowcount or 0


async def offline_reconcile_loop() -> None:
    """常驻对账。启动后先等 10s，避开启动阶段抢连接。"""
    await asyncio.sleep(10)
    while True:
        try:
            n = await offline_reconcile_once()
            if n:
                logger.info(f"[HEALTH] 离线对账：{n} 台设备置为 OFFLINE")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[HEALTH] 离线对账异常，继续下一轮")
        await asyncio.sleep(60)


def start_offline_reconcile() -> asyncio.Task:
    global _offline_task
    if _offline_task is None or _offline_task.done():
        _offline_task = asyncio.create_task(offline_reconcile_loop())
    return _offline_task
