"""Canonical account capabilities shared by greenhouse and AI requests."""
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Optional

from fastapi import HTTPException

DEFAULT_COMPANY = "c0000000-0000-0000-0000-000000000001"
CAPABILITIES = {
    "greenhouse.read": "温室与数据", "devices.read": "设备台账",
    "images.read": "温室照片", "operations.read": "巡检任务",
    "operations.control": "设备控制", "accounts.manage": "账号与权限",
    "system.manage": "平台配置", "ai.chat": "AI 对话",
    "ai.knowledge": "AI 知识库", "ai.images": "AI 图像工具",
    "ai.review": "专家审核", "ai.team": "团队问答", "ai.models": "模型配置",
}
READ = {"greenhouse.read", "devices.read", "images.read", "ai.chat", "ai.knowledge"}
ROLE_CAPABILITIES = {
    "viewer": READ,
    "operator": READ | {"operations.read", "ai.images"},
    "admin": set(CAPABILITIES) - {"system.manage", "ai.models"},
    "super_admin": set(CAPABILITIES),
}
AI_DOMAINS = ["种植管理", "农业物联网", "农业销售", "设计", "综合办", "车间制造", "车间库管", "车间管理", "运营"]


@dataclass(frozen=True)
class Principal:
    user_id: str
    username: str
    company_id: str
    role: str
    capabilities: frozenset
    greenhouse_ids: Optional[tuple]
    platform_operator: bool = False
    ai_role: str = "employee"
    ai_domains: tuple = tuple(AI_DOMAINS)

    def require(self, capability):
        if capability not in self.capabilities:
            raise HTTPException(403, "账号未获授权：" + CAPABILITIES.get(capability, capability))

    def public(self):
        return {"id": self.user_id, "username": self.username, "company_id": self.company_id,
                "role": self.role, "capabilities": sorted(self.capabilities),
                "greenhouse_ids": None if self.greenhouse_ids is None else list(self.greenhouse_ids),
                "platform_operator": self.platform_operator, "ai_role": self.ai_role,
                "ai_domains": list(self.ai_domains), "active": True, "scope_complete": True}


current_principal = ContextVar("platform_principal", default=None)


def principal_for(user, policy=None):
    role = getattr(user.role, "value", user.role)
    default = ROLE_CAPABILITIES.get(role, set())
    caps = default if policy is None else set(policy.capabilities or [])
    # Operations/admin capabilities never bypass the existing greenhouse role matrix.
    caps = (caps & default) | (caps & {"ai.chat", "ai.knowledge", "ai.images", "ai.review", "ai.team", "ai.models"})
    ai_role = (getattr(policy, "ai_role", None) if policy else None) or ("admin" if role == "super_admin" else "manager" if role == "admin" else "employee")
    if role != "super_admin" and ai_role == "admin" and "ai.models" not in caps:
        ai_role = "manager"
    ids = getattr(policy, "greenhouse_ids", None) if policy else None
    return Principal(str(user.id), user.username, user.company_id or DEFAULT_COMPANY, role,
                     frozenset(caps), None if ids is None else tuple(ids),
                     bool(getattr(user, "is_platform_operator", False) or role == "super_admin"),
                     ai_role, tuple(AI_DOMAINS if policy is None else (policy.ai_domains or [])))


def required_capability(path, method="GET"):
    path = path.removeprefix("/api/v1/").strip("/")
    first = path.split("/", 1)[0]
    if method not in {"GET", "HEAD", "OPTIONS"} and first in {
        "greenhouses", "devices", "env-config", "tasks", "deployments", "inspection-batches", "point-config", "dtu-v2"
    }:
        return "operations.control"
    if first == "platform":
        return "accounts.manage" if "/users" in "/" + path else None
    if first == "auth":
        return "accounts.manage" if "/users" in "/" + path else None
    if first in {"dashboard", "greenhouses", "telemetry", "workbench", "alarms"}:
        return "greenhouse.read"
    if first in {"devices", "device-health", "dtu-v2", "env-config"}:
        return "devices.read"
    if first in {"images", "camera-photos", "photo-catalog"}:
        return "images.read"
    if first in {"deployments", "tasks", "inspection-batches", "point-config"}:
        return "operations.read"
    if first == "robots":
        return "operations.control"
    if first == "settings":
        return "system.manage"
    return None
