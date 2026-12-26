"""v2 DTU 身份审批 API（2026-11-25）

职责：把 dtu_v2_binding 里 DISCOVERED 的 DTU 绑定到业务编号（JY002..JY006），
      生成 assign 包并经固定 config 通道下发；接收回执后转 REGISTERED。

安全边界：
  - 必须登录；写操作要求 device_raw_config 权限（与 env_config 一致）
  - 只允许本公司/本租户的编号（JY 前缀 + 数字），跨租户分配拒绝
  - 严格校验 dtu_id 格式、device_code 唯一性、UID 一致性
  - 不返回任何 MQTT 凭据

路由挂载：/api/v1/dtu-v2
"""
import json
import logging
import re
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import text, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import get_current_user, check_permission
from app.core.database import get_db
from app.models.models import User, Device, DeviceType, Greenhouse
from app.core.company_scope import can_access_company, is_platform, company_filter

logger = logging.getLogger(__name__)

router = APIRouter()

DTU_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# 本公司编号：JY + 3~4 位数字；外部客户：大写代码 + '-' + 6 位流水号
DEVICE_CODE_RE = re.compile(r"^(JY[0-9]{3,4}|[A-Z][A-Z0-9]{1,15}-[0-9]{6})$")


class AssignRequest(BaseModel):
    device_code: str = Field(..., max_length=64, description="业务编号，如 JY003")
    greenhouse_id: Optional[str] = Field(None, max_length=64, description="所属棚区")
    dtu_sn: Optional[str] = Field(None, min_length=6, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    operator: Optional[str] = Field(None, max_length=100)
    reason: Optional[str] = Field(None, max_length=200)


class PendingOut(BaseModel):
    dtu_id: str
    uid: str
    state: str
    device_code: Optional[str] = None
    identity_version: int = 0
    last_nonce: Optional[str] = None
    firmware_version: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


@router.get("/pending")
async def list_pending(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """列出待认领 / 进行中的 DTU。普通用户只看得到自己公司的。"""
    check_permission(user, "view_data")

    if is_platform(user):
        rows=(await db.execute(text("SELECT dtu_id,uid,state,device_id,assignment_version,last_nonce,updated_at FROM dtu_v2_binding ORDER BY updated_at DESC LIMIT 200"))).all()
    else:
        visible=select(Device.device_id).join(Greenhouse,Device.greenhouse_id==Greenhouse.id).where(company_filter(user,Greenhouse.company_id))
        codes=(await db.execute(visible)).scalars().all()
        rows=[]
        if codes:
            from sqlalchemy import bindparam
            query=text("SELECT dtu_id,uid,state,device_id,assignment_version,NULL,updated_at FROM dtu_v2_binding WHERE device_id IN :codes ORDER BY updated_at DESC LIMIT 200").bindparams(bindparam("codes",expanding=True))
            rows=(await db.execute(query,{"codes":codes})).all()

    items = []
    for r in rows:
        items.append({
            "dtu_id": r[0], "uid": r[1], "state": r[2],
            "device_code": r[3], "identity_version": r[4] or 0,
            "last_nonce": r[5],
            "updated_at": r[6].isoformat() if r[6] else None,
        })
    return {"items": items, "count": len(items)}


@router.post("/{dtu_id}/assign", status_code=status.HTTP_201_CREATED)
async def assign(
    dtu_id: str,
    body: AssignRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """审批：把 dtu_id 绑定到业务编号，并下发 assign 包。

    前置：该 DTU 必须已经 hello 过（状态 DISCOVERED 或 APPROVED）。
    失败一律返回 4xx，不返回 200。
    """
    check_permission(user, "device_raw_config")

    if not DTU_ID_RE.fullmatch(dtu_id):
        raise HTTPException(400, "dtu_id 格式非法")
    code = body.device_code.strip()
    if not DEVICE_CODE_RE.fullmatch(code):
        raise HTTPException(400, "编号格式非法（本公司应为 JY002 这类，客户为 CODE-000001）")

    row = (await db.execute(text(
        "SELECT uid, state, assignment_version, last_nonce, device_id "
        "FROM dtu_v2_binding WHERE dtu_id=:d FOR UPDATE"), {"d": dtu_id})).first()
    if not row:
        raise HTTPException(409, "该 DTU 尚未上报 hello，无法审批（先让设备上电联网）")

    uid, state, ver, nonce, bound = row
    if state not in ("DISCOVERED", "APPROVED", "ASSIGNMENT_PENDING"):
        raise HTTPException(409, f"当前状态 {state} 不允许分配（已注册的请用改名流程）")
    if not nonce:
        raise HTTPException(409, "该 DTU 无有效 nonce，请等下一次 hello 后重试")

    # 编号唯一性：不能已被别的 DTU 占用
    exist = (await db.execute(text(
        "SELECT dtu_id FROM dtu_v2_binding WHERE device_id=:c AND dtu_id<>:d"),
        {"c": code, "d": dtu_id})).first()
    if exist:
        raise HTTPException(409, f"编号 {code} 已被 DTU {exist[0]} 占用")

    # 业务设备表也要查重（防止和历史设备撞名）
    dev = (await db.execute(text(
        "SELECT id FROM devices WHERE device_id=:c"), {"c": code})).first()
    if dev and bound != code:
        raise HTTPException(409, f"编号 {code} 已存在于设备台账，请换一个编号或先迁移原设备")

    # Persist the approved business target before publishing. A binding alone cannot ingest telemetry.
    gh = None
    if body.greenhouse_id:
        gh = (await db.execute(select(Greenhouse).where(Greenhouse.id == body.greenhouse_id))).scalar_one_or_none()
        if not gh or not can_access_company(user, gh.company_id):
            raise HTTPException(404, "所属棚区不存在")
    if not dev:
        if gh is None:
            raise HTTPException(422, "新设备必须选择所属棚区后审批")
        db.add(Device(device_id=code, name=code, device_type=DeviceType.SENSOR,
                      greenhouse_id=gh.id,
                      config={"identity_dtu_id": dtu_id, "identity_uid": uid}))
        await db.flush()
    elif gh is not None:
        existing = (await db.execute(select(Device).where(Device.device_id == code))).scalar_one()
        if existing.greenhouse_id != gh.id:
            raise HTTPException(409, "已有设备棚区不一致，请通过设备管理迁移")

    physical_sn=body.dtu_sn or (dtu_id if re.fullmatch(r"[0-9]{12,32}",dtu_id) else None)
    if physical_sn:
        conflict=(await db.execute(select(Device.id).where(Device.config["dtu_sn"].as_string()==physical_sn,Device.device_id!=code))).first()
        if conflict:raise HTTPException(409,"DTU SN已绑定其他设备")
        target=(await db.execute(select(Device).where(Device.device_id==code))).scalar_one()
        target.config={**(target.config or {}),"dtu_sn":physical_sn}

    # Retry the same in-flight approval without allocating another version/identity slot.
    if state=="ASSIGNMENT_PENDING":
        if bound!=code:raise HTTPException(409,"已有在途分配，请先撤销后再分配其他编号")
        new_ver=ver
    else:
        new_ver=(ver or 0)+1
    await db.execute(text(
        "UPDATE dtu_v2_binding SET device_id=:c, assignment_version=:v, "
        "state='ASSIGNMENT_PENDING', operator=:op, updated_at=now() WHERE dtu_id=:d"),
        {"c": code, "v": new_ver, "op": body.operator or user.username, "d": dtu_id})
    await db.commit()

    pkt = {
        "type": "env_identity_assign_v2",
        "schema": 2,
        "dtu_id": dtu_id,
        "uid": uid,
        "target_device_id": code,
        "current_device_id": bound or "",
        "nonce": nonce,
        "assignment_version": new_ver,
        "assignment_id": f"asg-{dtu_id}-{new_ver}",
    }

    published = False
    err = None
    try:
        from app.mqtt.mqtt_service import mqtt_service
        published = await mqtt_service.publish_dtu_v2_config(dtu_id, pkt, device_code=code)
        if not published:
            err = "MQTT 未连接或发布失败"
    except Exception as e:
        err = str(e)
        logger.exception("[DTU-V2-API] assign 下发失败 dtu=%s", dtu_id)

    logger.info("[DTU-V2-API] 审批 dtu=%s -> %s ver=%s published=%s operator=%s",
                dtu_id, code, new_ver, published, body.operator or user.username)

    return {
        "dtu_id": dtu_id,
        "device_code": code,
        "assignment_version": new_ver,
        "assignment_id": pkt["assignment_id"],
        "state": "ASSIGNMENT_PENDING",
        "published": published,
        "publish_error": err,
        "note": None if published else "下发失败，设备下次 hello 后可重发（POST 同参数幂等）",
    }


@router.post("/{dtu_id}/resend", status_code=status.HTTP_200_OK)
async def resend(
    dtu_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """重发当前在途的 assign 包（版本不变，设备端幂等）。"""
    check_permission(user, "device_raw_config")

    row = (await db.execute(text(
        "SELECT uid, state, assignment_version, last_nonce, device_id "
        "FROM dtu_v2_binding WHERE dtu_id=:d"), {"d": dtu_id})).first()
    if not row:
        raise HTTPException(404, "该 DTU 无记录")
    uid, state, ver, nonce, code = row
    if state != "ASSIGNMENT_PENDING":
        raise HTTPException(409, f"当前状态 {state} 无在途分配")
    if not nonce or not code:
        raise HTTPException(409, "缺少 nonce 或编号，无法重发")

    pkt = {
        "type": "env_identity_assign_v2", "schema": 2, "dtu_id": dtu_id,
        "uid": uid, "target_device_id": code, "current_device_id": "",
        "nonce": nonce, "assignment_version": ver,
        "assignment_id": f"asg-{dtu_id}-{ver}",
    }
    try:
        from app.mqtt.mqtt_service import mqtt_service
        ok = await mqtt_service.publish_dtu_v2_config(dtu_id, pkt, device_code=code)
        if not ok:
            raise HTTPException(503, "MQTT 未连接，重发失败")
        return {"resent": True, "assignment_version": ver}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(503, f"下发失败: {e}")


@router.delete("/{dtu_id}/assign", status_code=status.HTTP_200_OK)
async def revoke(
    dtu_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """撤销在途分配，释放编号。已 REGISTERED 的不允许撤销（需走改名）。"""
    check_permission(user, "device_raw_config")

    row = (await db.execute(text(
        "SELECT state, device_id FROM dtu_v2_binding WHERE dtu_id=:d"), {"d": dtu_id})).first()
    if not row:
        raise HTTPException(404, "该 DTU 无记录")
    if row[0] == "REGISTERED":
        raise HTTPException(409, "设备已注册，不能撤销分配；请用改名流程")
    if row[0] != "ASSIGNMENT_PENDING":
        raise HTTPException(409, f"当前状态 {row[0]} 无在途分配")

    await db.execute(text(
        "UPDATE dtu_v2_binding SET state='DISCOVERED', device_id=NULL, "
        "updated_at=now(), operator=:op WHERE dtu_id=:d"),
        {"op": user.username, "d": dtu_id})
    await db.commit()
    logger.info("[DTU-V2-API] 撤销分配 dtu=%s 原编号=%s operator=%s",
                dtu_id, row[1], user.username)
    return {"revoked": True, "released_code": row[1]}


class AssetRequest(BaseModel):
    uid: str = Field(..., min_length=24, max_length=24, pattern=r"^[0-9A-F]{24}$")
    dtu_sn: str = Field(..., min_length=6, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")

@router.put("/{dtu_id}/asset")
async def set_asset(dtu_id: str, body: AssetRequest,
                    db: AsyncSession=Depends(get_db),user: User=Depends(get_current_user)):
    """Record the physical DTU SN, without changing device identity or MQTT topics."""
    check_permission(user,"device_raw_config")
    row=(await db.execute(text("SELECT uid,device_id FROM dtu_v2_binding WHERE dtu_id=:d FOR UPDATE"),{"d":dtu_id})).first()
    if not row or row[0]!=body.uid or not row[1]:raise HTTPException(409,"UID/业务绑定不匹配")
    conflict=(await db.execute(select(Device.id).where(Device.config["dtu_sn"].as_string()==body.dtu_sn,Device.device_id!=row[1]))).first()
    if conflict:raise HTTPException(409,"DTU SN已绑定其他设备")
    device=(await db.execute(select(Device).where(Device.device_id==row[1]))).scalar_one_or_none()
    if device is None:raise HTTPException(404,"设备不存在")
    device.config={**(device.config or {}),"dtu_sn":body.dtu_sn}
    await db.commit()
    logger.info("[DTU-V2-API] 资产映射 operator=%s device=%s sn=%s",user.username,row[1],body.dtu_sn)
    return {"device_code":row[1],"uid":row[0],"dtu_sn":body.dtu_sn}
