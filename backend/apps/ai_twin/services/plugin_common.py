"""声明式微插件共享常量、身份解析、可见性与审计辅助。"""

from __future__ import annotations

from uuid import UUID

from apps.kernel import facade as kernel
from dawn_his.exceptions import DomainError

from ..dto import canonical_json, jsonable
from ..models import MicroPluginDefinition

ADMIN_ROLES = {"sys_admin", "medical_director", "admin"}
CLINICAL_ROLES = {
    "outpatient_doc", "inpatient_doc", "nurse", "pharmacist",
    "dept_director", "chief_physician", "medical_director",
}
PROMOTE_DEPT_ROLES = ADMIN_ROLES | {
    "dept_director", "chief_physician", "outpatient_doc", "inpatient_doc",
}
SCOPE_ORDER = ("PRIVATE", "DEPT_SHARED", "HOSPITAL_APPROVED")
DEMO_PLUGIN_KEY = "cardio_lab_trend_risk_v1"
DEMO_PLUGIN_NAME = "心内科检验趋势与风险提示"


def error(code, message, status=409, detail=None):
    raise DomainError(code, message, status, detail)


def actor_context(actor) -> dict:
    if actor is None:
        error("AUTH_REQUIRED", "需要有效员工身份", 401)
    if isinstance(actor, dict):
        raw_id = actor.get("id") or actor.get("pk")
        role = str(actor.get("role") or "")
        name = str(actor.get("display_name") or actor.get("username") or role or "staff")
    else:
        raw_id = getattr(actor, "pk", None) or getattr(actor, "id", None)
        role = str(getattr(actor, "role", "") or "")
        name = str(
            getattr(actor, "display_name", "")
            or getattr(actor, "username", "") or role
        )
    if not raw_id:
        error("AUTH_REQUIRED", "需要有效员工身份", 401)
    try:
        snap = kernel.get_staff_identity_snapshot(raw_id, include_department_code=True)
    except Exception:
        error("AUTH_REQUIRED", "员工身份校验失败", 401)
    if not snap or not snap.get("is_active"):
        error("AUTH_REQUIRED", "需要有效员工身份", 401)
    return {
        "id": str(snap.get("id") or raw_id),
        "role": str(snap.get("role") or role),
        "name": name,
        "department_code": str(snap.get("department_code") or ""),
    }


def is_admin(info: dict) -> bool:
    return info["role"] in ADMIN_ROLES


def is_owner(info: dict, plugin) -> bool:
    return str(plugin.owner_id) == info["id"]


def iso(value):
    return value.isoformat() if value else None


def plugin_to_dict(plugin, *, viewer_info=None) -> dict:
    dsl = plugin.dsl_json if isinstance(plugin.dsl_json, dict) else {}
    raw_inputs = dsl.get("inputs")
    inputs = jsonable(raw_inputs) if isinstance(raw_inputs, (list, tuple)) else []
    data = {
        "plugin_id": str(plugin.plugin_id), "plugin_key": plugin.plugin_key,
        "name": plugin.name, "description": plugin.description,
        "scope_level": plugin.scope_level, "department_code": plugin.department_code,
        "owner_id": plugin.owner_id, "owner_name": plugin.owner_name,
        "version": int(plugin.version), "status": plugin.status,
        "dsl_schema_version": plugin.dsl_schema_version,
        "dsl_json": jsonable(plugin.dsl_json), "dsl_hash": plugin.dsl_hash,
        "title": str(dsl.get("title") or plugin.name),
        "summary": str(dsl.get("summary") or plugin.description),
        "inputs": inputs,
        "approved_by": plugin.approved_by, "approved_at": iso(plugin.approved_at),
        "tripped_by": plugin.tripped_by, "tripped_reason": plugin.tripped_reason,
        "tripped_at": iso(plugin.tripped_at),
        "created_at": iso(plugin.created_at), "updated_at": iso(plugin.updated_at),
    }
    if viewer_info is not None and is_owner(viewer_info, plugin):
        data["prompt_summary"] = plugin.prompt_summary
    return data


def get_plugin_or_404(plugin_id):
    try:
        key = UUID(str(plugin_id))
    except (TypeError, ValueError, AttributeError):
        error("PLUGIN_NOT_FOUND", "微插件不存在", 404)
    plugin = MicroPluginDefinition.objects.filter(plugin_id=key).first()
    if plugin is None:
        error("PLUGIN_NOT_FOUND", "微插件不存在", 404)
    return plugin


def can_view(info: dict, plugin) -> bool:
    if is_admin(info) or is_owner(info, plugin):
        return True
    if plugin.scope_level == "DEPT_SHARED":
        return bool(
            plugin.department_code and info["department_code"] == plugin.department_code
        )
    if plugin.scope_level == "HOSPITAL_APPROVED":
        return info["role"] in CLINICAL_ROLES
    return False


def visible_or_403(info: dict, plugin):
    if not can_view(info, plugin):
        error("FORBIDDEN_403", "无权访问该微插件", 403)
    return plugin


def dsl_hash(dsl: dict) -> str:
    import hashlib

    return hashlib.sha256(canonical_json(dsl).encode("utf-8")).hexdigest()


def audit(info: dict, action: str, plugin, detail=None, result="SUCCESS"):
    kernel.record_audit(
        actor_id=info["id"], actor_name=info.get("name", ""),
        actor_role=info.get("role", ""), action=action,
        resource_type="micro_plugin", resource_id=str(plugin.plugin_id),
        result=result, detail=jsonable(detail or {}),
    )


__all__ = [
    "ADMIN_ROLES", "CLINICAL_ROLES", "DEMO_PLUGIN_KEY", "DEMO_PLUGIN_NAME",
    "PROMOTE_DEPT_ROLES", "SCOPE_ORDER", "actor_context", "audit", "can_view",
    "dsl_hash", "error", "get_plugin_or_404", "is_admin", "is_owner", "iso",
    "plugin_to_dict", "visible_or_403",
]
