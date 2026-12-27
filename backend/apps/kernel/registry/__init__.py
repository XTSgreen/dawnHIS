"""Dawn HIS 内核统一契约注册层（DAG 最底端，无任何业务反向依赖）。"""

from __future__ import annotations

from . import ai_slots, capabilities, terminals, vocabularies
from .ai_slots import (
    AI_MODES,
    HIGH_RISK_MAX_MODE,
    SLOT_DESCRIPTORS,
    SlotDescriptor,
    get_slot_descriptor,
    list_slot_descriptors,
    serialize_slot_descriptors,
)
from .capabilities import (
    ADMIN_ROLES,
    AUDIT_ROLES,
    BILLING_ROLES,
    CAPABILITY_GROUPS,
    CLINICAL_ROLES,
    DIAGNOSTICS_TECH_ROLES,
    LICENSE_ROLES,
    PHARMACY_ROLES,
    PHYSICIAN_ROLES,
    ROLE_CODES,
    ROLE_DEFAULT_WORKBENCH,
    ROLE_SCOPE_POLICY,
    ScopePolicy,
    get_role_scope_policy,
    role_capability_groups,
    scope_policy_catalog,
)
from .terminals import (
    DEFAULT_TERMINALS,
    PUBLIC_TERMINALS,
    ROLE_ALLOWED_TERMINAL_TYPES,
    ROLE_TERMINAL_TEMPLATES,
    ROLE_WORKSTATION_TYPES,
    TERMINAL_TYPE_ALIASES,
    allowed_terminal_types,
    default_terminal_code,
    normalize_terminal_type,
    terminal_registry_catalog,
)
from .vocabularies import (
    CRITICAL_VALUE_LEVELS,
    DEPARTMENT_CODES,
    DEPARTMENT_CODE_ALIASES,
    HL7_PAYLOAD_FIELDS,
    ID_TYPES,
    ORDER_FREQUENCIES,
    PRESCRIPTION_REVIEW_DECISIONS,
    RETURN_DISPOSITIONS,
    convert_dose_to_dispense_qty,
    convert_dose_to_package_qty,
    normalize_consult_decision,
    normalize_critical_level,
    normalize_department_code,
    normalize_id_type,
    normalize_order_frequency,
    normalize_return_disposition,
    normalize_review_decision,
    normalize_unit,
    pick_hl7_payload_field,
    vocabulary_catalog,
)

CONTRACT_VERSION = "v3.0-batch1"

__all__ = [
    "ADMIN_ROLES", "AI_MODES", "AUDIT_ROLES", "BILLING_ROLES",
    "CAPABILITY_GROUPS", "CLINICAL_ROLES", "CONTRACT_VERSION",
    "CRITICAL_VALUE_LEVELS", "DEFAULT_TERMINALS", "DEPARTMENT_CODES",
    "DEPARTMENT_CODE_ALIASES", "DIAGNOSTICS_TECH_ROLES", "HIGH_RISK_MAX_MODE",
    "HL7_PAYLOAD_FIELDS", "ID_TYPES", "LICENSE_ROLES", "ORDER_FREQUENCIES",
    "PHARMACY_ROLES", "PHYSICIAN_ROLES", "PRESCRIPTION_REVIEW_DECISIONS",
    "PUBLIC_TERMINALS", "RETURN_DISPOSITIONS", "ROLE_ALLOWED_TERMINAL_TYPES",
    "ROLE_CODES", "ROLE_DEFAULT_WORKBENCH", "ROLE_SCOPE_POLICY",
    "ROLE_TERMINAL_TEMPLATES", "ROLE_WORKSTATION_TYPES", "SLOT_DESCRIPTORS",
    "ScopePolicy", "SlotDescriptor", "TERMINAL_TYPE_ALIASES",
    "ai_slots", "allowed_terminal_types", "capabilities",
    "convert_dose_to_dispense_qty", "convert_dose_to_package_qty",
    "default_terminal_code", "get_contracts_snapshot", "get_role_scope_policy",
    "get_slot_descriptor", "list_slot_descriptors", "normalize_consult_decision",
    "normalize_critical_level", "normalize_department_code", "normalize_id_type",
    "normalize_order_frequency", "normalize_return_disposition",
    "normalize_review_decision", "normalize_terminal_type", "normalize_unit",
    "pick_hl7_payload_field", "role_capability_groups", "scope_policy_catalog",
    "serialize_slot_descriptors", "terminal_registry_catalog", "terminals",
    "vocabularies", "vocabulary_catalog",
]


def get_contracts_snapshot() -> dict:
    """版本化只读契约快照：角色/终端/作用域/词表/已注册 AI 插槽。"""
    roles = {
        role: {
            "default_workbench": ROLE_DEFAULT_WORKBENCH.get(role),
            "scope_policy": ROLE_SCOPE_POLICY[role].value,
            "capability_groups": role_capability_groups(role),
            "default_terminal_code": ROLE_TERMINAL_TEMPLATES[role],
            "workstation_type": ROLE_WORKSTATION_TYPES[role],
            "allowed_terminal_types": list(ROLE_ALLOWED_TERMINAL_TYPES[role]),
        }
        for role in ROLE_CODES
    }
    policies = scope_policy_catalog()
    return {
        "version": CONTRACT_VERSION,
        "roles": roles,
        "role_terminals": roles,
        "scope_policies": policies,
        "scopes": policies,
        "terminals": terminal_registry_catalog(),
        "vocabularies": vocabulary_catalog(),
        "ai_slots": serialize_slot_descriptors(),
    }
