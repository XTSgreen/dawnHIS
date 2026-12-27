"""十角色能力作用域模型与岗位默认工作台单一映射（DAG 最底层）。"""

from __future__ import annotations

from enum import Enum


class ScopePolicy(str, Enum):
    OWN_DEPT = "OWN_DEPT"
    OWN_WARD = "OWN_WARD"
    WORK_QUEUE = "WORK_QUEUE"
    CROSS_DEPT_BILLING = "CROSS_DEPT_BILLING"
    EXPLICIT_OBJECT = "EXPLICIT_OBJECT"
    AUDIT_ALL = "AUDIT_ALL"


SCOPE_POLICY_DESCRIPTIONS: dict[str, str] = {
    ScopePolicy.OWN_DEPT.value: "仅限本人所属科室对象",
    ScopePolicy.OWN_WARD.value: "仅限本人所属病区/护理单元对象",
    ScopePolicy.WORK_QUEUE.value: "仅限授权工作队列及受派发任务",
    ScopePolicy.CROSS_DEPT_BILLING.value: "财务收费/结算跨临床科室最小就诊与患者标识",
    ScopePolicy.EXPLICIT_OBJECT.value: "仅限显式授权或本人负责对象",
    ScopePolicy.AUDIT_ALL.value: "审计只读全域与不可变留痕",
}

ROLE_CODES: tuple[str, ...] = (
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

LICENSE_ROLES: frozenset[str] = frozenset(
    {"outpatient_doc", "inpatient_doc", "nurse", "pharmacist"}
)

CLINICAL_ROLES: frozenset[str] = frozenset(
    {"outpatient_doc", "inpatient_doc", "nurse", "pharmacist"}
)
PHYSICIAN_ROLES: frozenset[str] = frozenset({"outpatient_doc", "inpatient_doc"})
PHARMACY_ROLES: frozenset[str] = frozenset({"pharmacist"})
DIAGNOSTICS_TECH_ROLES: frozenset[str] = frozenset({"technician"})
BILLING_ROLES: frozenset[str] = frozenset({"front_desk", "sys_admin", "ops_director"})
AUDIT_ROLES: frozenset[str] = frozenset({"sec_auditor", "sys_admin"})
ADMIN_ROLES: frozenset[str] = frozenset({"sys_admin", "ops_director"})

CAPABILITY_GROUPS: dict[str, frozenset[str]] = {
    "CLINICAL_ROLES": CLINICAL_ROLES,
    "PHYSICIAN_ROLES": PHYSICIAN_ROLES,
    "PHARMACY_ROLES": PHARMACY_ROLES,
    "DIAGNOSTICS_TECH_ROLES": DIAGNOSTICS_TECH_ROLES,
    "BILLING_ROLES": BILLING_ROLES,
    "AUDIT_ROLES": AUDIT_ROLES,
    "ADMIN_ROLES": ADMIN_ROLES,
}

ROLE_DEFAULT_WORKBENCH: dict[str, str] = {
    "sys_admin": "admin_overview",
    "sec_auditor": "audit_overview",
    "front_desk": "cashier_desk",
    "outpatient_doc": "opd_workbench",
    "inpatient_doc": "ipd_workbench",
    "nurse": "nurse_workbench",
    "pharmacist": "pharmacy_workbench",
    "technician": "diagnostics_workbench",
    "ops_director": "ops_command_center",
    "researcher": "research_workbench",
}

ROLE_SCOPE_POLICY: dict[str, ScopePolicy] = {
    "sys_admin": ScopePolicy.EXPLICIT_OBJECT,
    "sec_auditor": ScopePolicy.AUDIT_ALL,
    "front_desk": ScopePolicy.CROSS_DEPT_BILLING,
    "outpatient_doc": ScopePolicy.EXPLICIT_OBJECT,
    "inpatient_doc": ScopePolicy.OWN_WARD,
    "nurse": ScopePolicy.OWN_WARD,
    "pharmacist": ScopePolicy.WORK_QUEUE,
    "technician": ScopePolicy.WORK_QUEUE,
    "ops_director": ScopePolicy.EXPLICIT_OBJECT,
    "researcher": ScopePolicy.EXPLICIT_OBJECT,
}
ROLE_DEFAULT_SCOPE = ROLE_SCOPE_POLICY
ROLE_WORKBENCH = ROLE_DEFAULT_WORKBENCH


def get_role_scope_policy(role: str) -> ScopePolicy:
    return ROLE_SCOPE_POLICY.get(str(role), ScopePolicy.EXPLICIT_OBJECT)


def role_capability_groups(role: str) -> list[str]:
    return sorted(
        name for name, roles in CAPABILITY_GROUPS.items() if str(role) in roles
    )


ROLE_CAPABILITY_GROUPS: dict[str, list[str]] = {
    role: role_capability_groups(role) for role in ROLE_CODES
}


def scope_policy_catalog() -> list[dict[str, str]]:
    return [
        {"code": policy.value, "description": SCOPE_POLICY_DESCRIPTIONS[policy.value]}
        for policy in ScopePolicy
    ]
