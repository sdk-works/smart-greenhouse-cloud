"""Minimal read-only platform backend adaptation for P1 (FastAPI drop-in).

Intended installation path in the real platform repository:
    app/api/robot_patrol_display.py

This module is additive: it changes no existing model/schema and defines only
GET endpoints.  It reuses the existing authentication dependency and company /
greenhouse scoping helpers, and never imports MQTT, teleop relay or dispatch.
The versioned reference boundary (`jy.robot.patrol-display/1.0`) lives in
contracts/patrol_display_contract.py + candidate/patrol_display_adapter.py;
because no confirmed vehicle message format exists, this router only projects
existing platform rows and explicitly reports missing map identity, heading and
calibration as blocked_missing_input.  It must not be described as vehicle
connected.
"""

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import check_permission, get_current_user
from app.core.company_scope import can_access_company, company_filter, is_platform
from app.core.database import get_db
from app.models.models import (
    Device, DeviceType, Greenhouse, InspectionPoint, RobotPointMapping,
    RobotTask, Telemetry, User,
)

router = APIRouter()

STALE_AFTER_S = 5.0
OFFLINE_AFTER_S = 10.0
LIVE_LABEL = "实时定位"
STALE_LABEL = "过期-最后位置"
OFFLINE_LABEL = "失联-最后位置"
UNKNOWN_RUN_TEXT = "无当前运行"


async def _scoped_robot(db: AsyncSession, user: User, device_id: str) -> Device:
    """Resolve business devices.device_id with company + greenhouse scope.

    Cross-company / out-of-scope devices return 404 (do not leak existence).
    """
    check_permission(user, "view_data")
    query = select(Device).where(
        Device.device_id == device_id,
        Device.device_type == DeviceType.ROBOT,
    )
    if not is_platform(user):
        query = query.join(
            Greenhouse, Device.greenhouse_id == Greenhouse.id
        ).where(company_filter(user, Greenhouse.company_id))
    dev = (await db.execute(query)).scalar_one_or_none()
    if dev is None:
        raise HTTPException(status_code=404, detail="设备不存在")
    if not is_platform(user):
        gh = await db.get(Greenhouse, dev.greenhouse_id) if dev.greenhouse_id else None
        if gh is None or not can_access_company(user, gh.company_id):
            raise HTTPException(status_code=404, detail="设备不存在")
    principal = getattr(user, "_platform_principal", None)
    allowed = getattr(principal, "greenhouse_ids", None) if principal is not None else None
    if allowed is not None and dev.greenhouse_id not in allowed:
        raise HTTPException(status_code=404, detail="设备不存在")
    return dev


def _utc(value):
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _iso(value):
    return _utc(value).isoformat().replace("+00:00", "Z") if value is not None else None


@router.get("/{device_id}/patrol-display")
async def get_robot_patrol_display(
    device_id: str,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
):
    """Read-only display projection: route, position, task, collection points.

    No write path, no MQTT publish, no teleop/control and no WebSocket.
    """
    dev = await _scoped_robot(db, user, device_id)
    gh = await db.get(Greenhouse, dev.greenhouse_id) if dev.greenhouse_id else None
    gh_map = (gh.map_data or {}) if gh else {}
    display_cfg = ((dev.config or {}).get("patrol_display") or {})
    map_id = display_cfg.get("map_id") or gh_map.get("map_id")
    map_sha = display_cfg.get("map_sha256") or gh_map.get("map_sha256")

    # Latest platform task for this robot (FK RobotTask.device_id -> devices.id).
    task = (await db.execute(
        select(RobotTask).where(RobotTask.device_id == dev.id)
        .order_by(RobotTask.updated_at.desc(), RobotTask.created_at.desc()).limit(1)
    )).scalar_one_or_none()
    if task is not None:
        task_block = {
            "task_id": task.id,
            "task_name": task.task_name,
            "state": str(task.status),
            "progress": task.progress,
            "waypoint_total": len(task.waypoints or []),
            "source": "platform_robot_task_snapshot",
            "updated_at": _iso(task.updated_at or task.started_at or task.created_at),
        }
    else:
        task_block = {
            "task_id": None,
            "state": "UNKNOWN",
            "progress": None,
            "waypoint_total": 0,
            "source": "none",
            "updated_at": None,
            "progress_text": UNKNOWN_RUN_TEXT,
        }

    # Collection points: platform schematic coordinates only; overlay blocked.
    legacy_waypoints = list(gh_map.get("waypoints") or [])
    points = (await db.execute(
        select(InspectionPoint).where(
            InspectionPoint.greenhouse_id == dev.greenhouse_id,
            InspectionPoint.retired_at.is_(None),
        )
    )).scalars().all() if dev.greenhouse_id else []
    mappings = (await db.execute(
        select(RobotPointMapping).where(
            RobotPointMapping.greenhouse_id == dev.greenhouse_id,
            RobotPointMapping.robot_id == dev.device_id,
            RobotPointMapping.effective_to.is_(None),
        )
    )).scalars().all() if dev.greenhouse_id else []
    mapped = {m.point_id for m in mappings}
    collection_points = []
    for p in points:
        collection_points.append({
            "id": p.id, "label": p.name, "x": p.x, "y": p.y,
            "coord_unit": p.coord_unit or (gh.coord_unit if gh else "schematic"),
            "provenance": "platform_inspection_point",
            "robot_mapped": p.id in mapped,
        })
    for wp in legacy_waypoints:
        collection_points.append({
            "id": wp.get("id"), "label": wp.get("label"), "x": wp.get("x"), "y": wp.get("y"),
            "actions": list(wp.get("actions") or []),
            "coord_unit": gh.coord_unit if gh else "schematic",
            "provenance": "platform_greenhouse_map_data_waypoints",
            "robot_mapped": False,
        })

    # Latest telemetry row (FK Telemetry.device_id -> devices.id).  The model
    # has position_x/position_y but no heading/yaw column.
    row = (await db.execute(
        select(Telemetry).where(Telemetry.device_id == dev.id)
        .order_by(desc(Telemetry.timestamp)).limit(1)
    )).scalars().first()
    now = datetime.now(timezone.utc)
    position = None
    if row is None:
        status = "NO_DATA"
        display_label = "无当前位置"
        reason = "no_platform_telemetry"
    else:
        ts = _utc(row.timestamp)
        age_s = max(0.0, (now - ts).total_seconds())
        if row.time_quality == 0:
            status = "STALE"
            display_label = STALE_LABEL
            reason = "time_quality_untrusted"
        elif age_s > OFFLINE_AFTER_S:
            status = "OFFLINE"
            display_label = OFFLINE_LABEL
            reason = "position_update_timeout"
        elif age_s > STALE_AFTER_S:
            status = "STALE"
            display_label = STALE_LABEL
            reason = "position_stale"
        else:
            status = "LIVE"
            display_label = LIVE_LABEL
            reason = "fresh_update"
        position = {
            "status": status,
            "is_live": status == "LIVE",
            "stale": status != "LIVE",
            "expired": status != "LIVE",
            "display_label": display_label,
            "reason": reason,
            "x_m": row.position_x,
            "y_m": row.position_y,
            "yaw_rad": None,
            "heading_status": "blocked_missing_input",
            "heading_reason": "Telemetry model stores position_x/position_y only; no yaw/heading column",
            "source": "platform_telemetry_latest_row",
            "timestamp": _iso(row.timestamp),
            "sampled_at": _iso(row.sampled_at),
            "time_quality": row.time_quality,
            "age_s": round(age_s, 3) if row is not None else None,
            "position_quality": row.position_quality,
            "map_identity_status": "matched" if map_id and map_sha else "blocked_missing_input",
        }

    return {
        "schema": "jy.robot.patrol-display/1.0",
        "adapter_version": "platform-readonly-projection-v1",
        "read_only": True,
        "control_enabled": False,
        "motion_enabled": False,
        "websocket_channels": [],
        "device": {
            "device_id": dev.device_id,
            "name": dev.name,
            "greenhouse_id": dev.greenhouse_id,
            "greenhouse_name": gh.name if gh else None,
            "status": str(dev.status) if dev.status else None,
            "last_seen": _iso(dev.last_seen),
            "firmware_version": dev.firmware_version,
        },
        "map": {
            "map_id": map_id,
            "map_sha256": map_sha,
            "identity_status": "matched" if map_id and map_sha else "blocked_missing_input",
            "is_current_deployed_map": False,
            "current_deployed_map_provided": False,
            "source_note": "platform models store no map hash column; identity only if config/map_data provides it",
            "platform_map_identity": {
                "status": "blocked_missing_input",
                "reason": "Greenhouse.map_data and MapVersion store no map_id/map_sha256 column",
            },
        },
        "route": {
            "route_id": display_cfg.get("route_id"),
            "route_version": display_cfg.get("route_version"),
            "frame": "map",
            "reference_point": "body_center",
            "polyline_m": [],
            "provenance": "platform_readonly_projection_no_trajectory_table",
            "map_identity_status": "matched" if map_id and map_sha else "blocked_missing_input",
        },
        "collection_points": {
            "platform_waypoints": collection_points,
            "platform_overlay": {
                "status": "blocked_missing_input",
                "reason": "platform waypoints use coord_unit=%s with no map_id/map_sha256 or calibration transform"
                          % (gh.coord_unit if gh else "schematic"),
            },
        },
        "position": position,
        "task": task_block,
        "reference_adapter": {
            "version": "reference-adapter-v1",
            "status": "blocked_missing_input",
            "reason": "no confirmed vehicle message format and no snapshot feed injected into platform router",
        },
        "update": {
            "server_time": now.isoformat().replace("+00:00", "Z"),
            "age_s": position["age_s"] if position else None,
            "is_live": bool(position and position["is_live"]),
            "display_label": position["display_label"] if position else "无当前位置",
            "stale_after_s": STALE_AFTER_S,
            "offline_after_s": OFFLINE_AFTER_S,
        },
    }
