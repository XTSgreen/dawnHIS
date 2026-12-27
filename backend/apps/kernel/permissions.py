"""十角色工作站权威配置与统一鉴权策略函数。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Iterable

from dawn_his.exceptions import DomainError

ROLE_CODES = (
    "sys_admin",
    "sec_auditor",
    "front_desk",
    "outpatient_doc",
    "inpatient_doc",
    "nurse",
    "pharmacist",
    "technician",
    "ops_director",
    "researcher",
)
LICENSE_ROLES = ("outpatient_doc", "inpatient_doc", "nurse", "pharmacist")

# 唯一权威配置：home_route 全局唯一，终端类型与默认终端严格对齐规格书矩阵。
ROLE_WORKSTATION_CONFIG: dict[str, dict[str, Any]] = {
    "sys_admin": {
        "role": "sys_admin",
        "display_name": "系统管理员",
        "config_version": 1,
        "home_route": "/sys-admin/home",
        "menus": ["dashboard", "users", "terminals", "role-config", "ai-nodes", "ops"],
        "routes": ["/sys-admin/home", "/sys-admin/users", "/sys-admin/terminals"],
        "permissions": [
            "user.manage",
            "role.manage",
            "terminal.manage",
            "system.bootstrap",
            "system.ops",
            "audit.read",
            "break_glass.list",
            "break_glass.revoke",
            "workstation.config",
        
            "ai.slot.read",
            "ai.slot.manage",
            "ai.invoke",
            "ai.evaluate",
            "ai.guardrail.read",
            "ai.guardrail.manage",
            "ai.circuit.operate",
            "ai.circuit.recover",
            "twin.simulate",
            "twin.read",
            "twin.manage",
            "research.cohort.build", "research.cohort.read",
            "research.export.request", "research.export.approve", "research.export.download",
            "fhir.read", "fhir.search", "fhir.everything", "fhir.write.mapped",
            "hl7.ingest", "hl7.raw.read", "hl7.quarantine.review"],
        "license_required": False,
        "dashboard": "admin_overview",
    },
    "sec_auditor": {
        "role": "sec_auditor",
        "display_name": "安全审计员",
        "config_version": 1,
        "home_route": "/security-audit/home",
        "menus": ["dashboard", "audit-search", "audit-chain", "break-glass-review"],
        "routes": ["/security-audit/home", "/security-audit/audit", "/security-audit/chain"],
        "permissions": [
            "audit.read",
            "audit.verify",
            "audit.export",
            "break_glass.list",
            "break_glass.revoke",
            "research.export.approve",
            "research.cohort.read", "hl7.raw.read", "hl7.quarantine.review",
            "fhir.read", "fhir.search", "fhir.everything",
        
            "ai.slot.read",
            "ai.guardrail.read",
            "twin.read",],
        "license_required": False,
        "dashboard": "audit_overview",
    },
    "front_desk": {
        "role": "front_desk",
        "display_name": "前台收费",
        "config_version": 1,
        "home_route": "/cashier/home",
        "menus": ["dashboard", "registration", "cashier", "insurance", "shift"],
        "routes": ["/cashier/home", "/cashier/registration", "/cashier/settlement"],
        "permissions": [
            "patient.register",
            "encounter.create",
            "billing.charge",
            "billing.refund.request",
            "insurance.settle",
            "cashier.shift",
        
            "ai.slot.read",
            "ai.invoke",
            "ai.evaluate",
            "twin.read",],
        "license_required": False,
        "dashboard": "cashier_desk",
    },
    "outpatient_doc": {
        "role": "outpatient_doc",
        "display_name": "门诊医生",
        "config_version": 1,
        "home_route": "/opd/home",
        "menus": ["dashboard", "clinic", "notes", "orders", "critical-values"],
        "routes": ["/opd/home", "/opd/clinic", "/opd/notes", "/opd/orders"],
        "permissions": [
            "encounter.treat",
            "clinical_note.sign",
            "clinical_note.revise",
            "order.create",
            "critical_value.read",
            "critical_value.confirm",
            "break_glass.open",
            "patient.read",
        
            "ai.slot.read",
            "ai.invoke",
            "ai.evaluate",
            "ai.hitl.confirm",
            "twin.read",
            "fhir.read", "fhir.search", "fhir.everything", "fhir.write.mapped",],
        "license_required": True,
        "dashboard": "opd_workbench",
    },
    "inpatient_doc": {
        "role": "inpatient_doc",
        "display_name": "住院医生",
        "config_version": 1,
        "home_route": "/ipd/home",
        "menus": ["dashboard", "wards", "notes", "orders", "discharge"],
        "routes": ["/ipd/home", "/ipd/wards", "/ipd/notes", "/ipd/orders"],
        "permissions": [
            "encounter.admit",
            "encounter.transfer",
            "clinical_note.sign",
            "clinical_note.revise",
            "order.create",
            "critical_value.read",
            "critical_value.confirm",
            "encounter.discharge",
            "break_glass.open",
            "patient.read",
        
            "ai.slot.read",
            "ai.invoke",
            "ai.evaluate",
            "ai.hitl.confirm",
            "twin.read",
            "fhir.read", "fhir.search", "fhir.everything", "fhir.write.mapped",],
        "license_required": True,
        "dashboard": "ipd_workbench",
    },
    "nurse": {
        "role": "nurse",
        "display_name": "护士",
        "config_version": 1,
        "home_route": "/nurse/home",
        "menus": ["dashboard", "tasks", "medication", "specimen", "orders"],
        "routes": ["/nurse/home", "/nurse/tasks", "/nurse/medication"],
        "permissions": [
            "nursing.task",
            "medication.administer",
            "medication.double_check",
            "specimen.collect",
            "order.execute",
            "critical_value.read",
            "break_glass.open",
            "patient.read",
        
            "ai.slot.read",
            "ai.invoke",
            "ai.evaluate",
            "ai.hitl.confirm",
            "twin.read",
            "fhir.read", "fhir.search", "fhir.everything", "fhir.write.mapped",],
        "license_required": True,
        "dashboard": "nurse_workbench",
    },
    "pharmacist": {
        "role": "pharmacist",
        "display_name": "药师",
        "config_version": 1,
        "home_route": "/pharmacy/home",
        "menus": ["dashboard", "review", "dispense", "inventory", "recall"],
        "routes": ["/pharmacy/home", "/pharmacy/review", "/pharmacy/dispense"],
        "permissions": [
            "prescription.review",
            "dispense.issue",
            "inventory.recall",
            "break_glass.pharmacy_read",
            "patient.read",
        
            "ai.slot.read",
            "ai.invoke",
            "ai.evaluate",
            "ai.hitl.confirm",
            "twin.read",
            "fhir.read", "fhir.search", "fhir.everything", "fhir.write.mapped",],
        "license_required": True,
        "dashboard": "pharmacy_workbench",
    },
    "technician": {
        "role": "technician",
        "display_name": "医技",
        "config_version": 1,
        "home_route": "/diagnostics/home",
        "menus": ["dashboard", "specimen", "lis", "pacs", "reports"],
        "routes": ["/diagnostics/home", "/diagnostics/lis", "/diagnostics/pacs"],
        "permissions": [
            "specimen.receive",
            "lis.push",
            "pacs.push",
            "report.publish",
            "break_glass.diag_read",
            "patient.read",
        
            "ai.slot.read",
            "twin.read",
            "fhir.read", "fhir.search", "fhir.everything",
            "hl7.ingest",],
        "license_required": False,
        "dashboard": "diagnostics_workbench",
    },
    "ops_director": {
        "role": "ops_director",
        "display_name": "运营总监",
        "config_version": 1,
        "home_route": "/operations/home",
        "menus": ["dashboard", "tasks", "sla", "supply-demand", "what-if"],
        "routes": ["/operations/home", "/operations/tasks", "/operations/sla"],
        "permissions": [
            "ops.dashboard",
            "ops.sla",
            "ops.what_if",
            "ops.ai",
            "task.manage",
        
            "ai.slot.read",
            "ai.invoke",
            "ai.evaluate",
            "ai.guardrail.read",
            "ai.circuit.operate",
            "ai.circuit.recover",
            "twin.simulate",
            "twin.read",
            "twin.manage",],
        "license_required": False,
        "dashboard": "ops_command_center",
    },
    "researcher": {
        "role": "researcher",
        "display_name": "科研人员",
        "config_version": 1,
        "home_route": "/research/home",
        "menus": ["dashboard", "cohorts", "timeline", "export"],
        "routes": ["/research/home", "/research/cohorts", "/research/timeline"],
        "permissions": [
            "research.cohort",
            "research.cohort.build", "research.cohort.read",
            "research.timeline",
            "research.export.request", "research.export.download",
        
            "ai.slot.read",
            "twin.read",],
        "license_required": False,
        "dashboard": "research_workbench",
    },
}


from apps.kernel.registry import terminals as terminal_registry

for _role_code, _role_config in ROLE_WORKSTATION_CONFIG.items():
    _role_config["workstation_type"] = terminal_registry.ROLE_WORKSTATION_TYPES[_role_code]
    _role_config["allowed_terminal_types"] = list(
        terminal_registry.ROLE_ALLOWED_TERMINAL_TYPES[_role_code]
    )
    _role_config["default_terminal_code"] = terminal_registry.ROLE_TERMINAL_TEMPLATES[_role_code]


def _field(actor: Any, name: str, default: Any = None) -> Any:
    if isinstance(actor, dict):
        return actor.get(name, default)
    return getattr(actor, name, default)


def normalize_actor(actor: Any) -> SimpleNamespace:
    if actor is None:
        raise DomainError("AUTH_REQUIRED", "未认证", 401)
    return SimpleNamespace(
        id=_field(actor, "id"),
        username=_field(actor, "username", ""),
        role=_field(actor, "role", ""),
        display_name=_field(actor, "display_name", ""),
        license_no=_field(actor, "license_no", "") or "",
        is_active=_field(actor, "is_active", True),
        department_id=_field(actor, "department_id"),
        token_version=_field(actor, "token_version", 0),
    )


def get_workstation_config(role: str) -> dict[str, Any]:
    config = ROLE_WORKSTATION_CONFIG.get(str(role))
    if config is None:
        raise DomainError("ROLE_UNKNOWN", f"未登记角色: {role}", 422)
    return {
        **config,
        "menus": list(config["menus"]),
        "routes": list(config["routes"]),
        "permissions": list(config["permissions"]),
    }


def assert_role_terminal_binding(role: str, terminal_type: str) -> None:
    config = get_workstation_config(role)
    if str(terminal_type) not in config["allowed_terminal_types"]:
        raise DomainError(
            "TERMINAL_TYPE_FORBIDDEN",
            f"角色 {role} 不允许绑定终端类型 {terminal_type}",
            403,
        )


def require_roles(actor: Any, allowed_roles: Iterable[str] | str) -> Any:
    if isinstance(allowed_roles, str):
        roles = {allowed_roles}
    else:
        roles = set(allowed_roles)
    normalized = normalize_actor(actor)
    if not normalized.is_active:
        raise DomainError("AUTH_ACCOUNT_DISABLED", "账号已停用", 401)
    if normalized.role not in roles:
        raise DomainError(
            "PERMISSION_DENIED",
            f"角色 {normalized.role} 无权执行该操作",
            403,
            {"required_roles": sorted(roles)},
        )
    return actor


def require_permission(actor: Any, permission: str) -> Any:
    normalized = normalize_actor(actor)
    if not normalized.is_active:
        raise DomainError("AUTH_ACCOUNT_DISABLED", "账号已停用", 401)
    config = get_workstation_config(normalized.role)
    permissions = set(config["permissions"])
    token = str(permission or "")
    matched = token in permissions or "*" in permissions
    if not matched and token.startswith("break_glass."):
        # 破窗开立属于临床基础授权，角色白名单由 break_glass 服务再校验。
        if "break_glass.open" in permissions:
            matched = True
    if not matched:
        raise DomainError(
            "PERMISSION_DENIED",
            f"缺少权限 {permission}",
            403,
            {"permission": permission},
        )
    if config.get("license_required"):
        require_license(actor)
    return actor


def require_license(actor: Any) -> Any:
    normalized = normalize_actor(actor)
    if normalized.role in LICENSE_ROLES:
        license_no = str(normalized.license_no or "").strip()
        if not license_no:
            raise DomainError("LICENSE_REQUIRED", "医护药角色必须配置执业资格证号", 403)
        if len(license_no) < 8:
            raise DomainError("LICENSE_INVALID", "执业资格证号格式非法", 403)
    return actor
