"""统一临床对象访问策略：REST 与 FHIR 共用的 ScopeGuard 判定与全量审计。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from django.utils import timezone

from apps.kernel import facade as kernel
from apps.patient_resource import facade as pr
from dawn_his.exceptions import DomainError

from ..models import (
    AccessPolicy, CriticalValueDelivery, ImagingReport, LabReport, Specimen,
)
from .common import (
    ADMIN_ROLES, DIAG_WRITERS, NURSES, PHYSICIANS, TECHNICIANS,
    canonical_json, error, staff_snapshot, uuid_value,
)

READ_ACTIONS = {"READ", "SEARCH", "LIST", "TREND", "EXPORT"}
WRITE_ACTIONS = {"WRITE", "CREATE", "UPDATE", "DELETE", "AMEND", "COLLECT", "RECEIVE",
                 "REJECT", "RECOLLECT", "CONSUME", "DISPOSE", "CANCEL", "HANDOVER"}
DIAGNOSTIC_TYPES = {
    "lab_report", "labreport", "diagnosticreport", "imaging_report", "imagingreport",
    "imagingstudy", "specimen", "critical_value", "critical_delivery", "dispatch",
    "report", "object", "clinical_object", "trend",
}
FHIR_CLINICAL_TYPES = {
    "patient", "encounter", "medicationrequest", "medicationadministration",
    "condition", "allergyintolerance", "documentreference", "composition",
    "procedure", "observation", "diagnosticreport", "imagingstudy", "specimen",
}
TYPE_ALIASES = {
    "lab": "lab_report", "laboratory_report": "lab_report", "lab_report": "lab_report",
    "labreport": "lab_report", "diagnosticreport": "lab_report",
    "diagnostic_report": "lab_report", "report": "report",
    "imaging": "imaging_report", "imaging_report": "imaging_report",
    "imagingreport": "imaging_report", "imagingstudy": "imaging_report",
    "imaging_study": "imaging_report",
    "specimen": "specimen", "标本": "specimen",
    "critical_value": "critical_value", "critical_delivery": "critical_value",
    "criticalvaluedelivery": "critical_value", "critical_value_delivery": "critical_value",
    "dispatch": "dispatch", "trend": "trend", "object": "object",
    "clinical_object": "object", "all": "object",
}
DEFAULT_MASK = {
    "result_json": "MASKED", "report_json": "MASKED", "value_snapshot": "MASKED",
    "observations": "MASKED", "items": "MASKED", "critical_items": "MASKED",
    "patient_name": "MASKED", "name": "MASKED", "mrn": "MASKED",
}


@dataclass
class AccessDecision:
    allowed: bool
    decision: str
    reason_code: str
    status_code: int
    resource_type: str = ""
    action: str = ""
    masked: bool = False
    field_mask: dict = field(default_factory=dict)
    patient_id: str | None = None
    encounter_id: str | None = None
    purpose: str = "CLINICAL"
    tenant_id: str = "default"
    break_glass: bool = False
    break_glass_reason: str = ""
    staff: dict | None = None
    object_type: str | None = None
    object_id: str | None = None
    resolved_object: Any = None

    def __getitem__(self, key):
        return getattr(self, key)

    def get(self, key, default=None):
        return getattr(self, key, default)

    def to_dict(self) -> dict:
        return {
            "allowed": self.allowed, "decision": self.decision,
            "reason_code": self.reason_code, "status_code": self.status_code,
            "resource_type": self.resource_type, "action": self.action,
            "masked": self.masked, "field_mask": self.field_mask,
            "patient_id": self.patient_id, "encounter_id": self.encounter_id,
            "purpose": self.purpose, "tenant_id": self.tenant_id,
            "break_glass": self.break_glass,
        }


def normalize_type(resource_type) -> str:
    text = str(resource_type or "").strip().lower().replace("-", "_")
    return TYPE_ALIASES.get(text, text)


def resolve_local_object(resource_type, object_id, object_type=None):
    """返回 (local_type, obj) 或 (None, None)；支持显式 object_type 别名。"""
    key = uuid_value(object_id, code="ACCESS_OBJECT_NOT_FOUND", status=404)
    kind = normalize_type(object_type or resource_type)
    if kind in ("report", "lab_report"):
        row = LabReport.objects.filter(pk=key).first()
        if row is not None:
            return "lab_report", row
        row = ImagingReport.objects.filter(pk=key).first()
        if row is not None:
            return "imaging_report", row
        return None, None
    if kind == "imaging_report":
        row = ImagingReport.objects.filter(pk=key).first()
        return ("imaging_report", row) if row is not None else (None, None)
    if kind in ("specimen", "dispatch"):
        row = Specimen.objects.filter(pk=key).first()
        return ("specimen", row) if row is not None else (None, None)
    if kind == "critical_value":
        row = CriticalValueDelivery.objects.filter(pk=key).first()
        return ("critical_value", row) if row is not None else (None, None)
    return None, None


def _audit_decision(decision: AccessDecision, *, action_suffix: str = "") -> None:
    staff = decision.staff or {}
    actor_id = str(staff.get("id") or "anonymous")
    actor_name = str(staff.get("username") or staff.get("display_name") or actor_id)
    actor_role = str(staff.get("role") or "unknown")
    act = decision.action or "READ"
    audit_action = f"ACCESS_{'DENY' if not decision.allowed else decision.decision}_{act}"
    detail = {
        "decision": decision.decision, "reason_code": decision.reason_code,
        "resource_type": decision.resource_type, "action": act,
        "patient_id": decision.patient_id, "encounter_id": decision.encounter_id,
        "purpose": decision.purpose, "tenant_id": decision.tenant_id,
        "masked": decision.masked, "break_glass": decision.break_glass,
        "object_type": decision.object_type, "object_id": decision.object_id,
    }
    bf = bool(decision.break_glass)
    bf_reason = decision.break_glass_reason if len(decision.break_glass_reason.strip()) >= 8 else "break glass read"
    kernel.record_audit(
        actor_id=actor_id, actor_name=actor_name, actor_role=actor_role,
        action=audit_action, resource_type=decision.resource_type or "clinical_object",
        resource_id=str(decision.object_id or decision.resource_type or "scope"),
        result="SUCCESS" if decision.allowed else "DENIED",
        purpose_of_use=decision.purpose, break_glass=bf, break_glass_reason=bf_reason if bf else "",
        detail=detail,
    )


def _deny(decision: AccessDecision, reason: str, status: int, audit: bool = True) -> AccessDecision:
    decision.allowed = False
    decision.decision = "NOT_FOUND" if status == 404 else "DENY"
    decision.reason_code = reason
    decision.status_code = status
    decision.masked = False
    if audit:
        _audit_decision(decision)
    return decision


def sort_policies_for_resolution(policies) -> list:
    """具体资源类型优先，其后按版本/生效时间/主键确定性降序。"""
    ordered = list(policies)
    ordered.sort(key=lambda p: (int(p.version or 0), p.effective_from, str(p.pk)), reverse=True)
    ordered.sort(key=lambda p: p.resource_type in ("object", "*", ""))
    return ordered


def _resolve_policy(role: str, resource_type: str, action: str, now: datetime):
    base = resource_type
    canonical = normalize_type(resource_type)
    types = {base, canonical, "object", "*"}
    actions = {action, "*"}
    qs = AccessPolicy.objects.filter(
        role_code=role, status="ACTIVE", resource_type__in=types,
        action__in=actions, effective_from__lte=now,
    ).filter(models_q_effective(now)).order_by("-version", "-effective_from", "-pk")
    return (sort_policies_for_resolution(qs) or [None])[0]


def models_q_effective(now: datetime):
    from django.db.models import Q

    return Q(effective_to__isnull=True) | Q(effective_to__gt=now)


def _policy_applies(policy: AccessPolicy, staff: dict, patient_id, encounter_id, purpose=""):
    rule = policy.scope_rule or {}
    if rule.get("allow") is False or rule.get("deny") is True:
        return False, "POLICY_DENY"
    dept_codes = rule.get("department_codes") or rule.get("departments")
    if dept_codes and staff.get("department_code") not in set(dept_codes):
        return False, "POLICY_DEPARTMENT_DENIED"
    patient_ids = rule.get("patient_ids")
    if patient_ids and str(patient_id) not in {str(x) for x in patient_ids}:
        return False, "POLICY_PATIENT_DENIED"
    encounter_ids = rule.get("encounter_ids")
    if encounter_ids and str(encounter_id) not in {str(x) for x in encounter_ids}:
        return False, "POLICY_ENCOUNTER_DENIED"
    purposes = rule.get("purposes")
    if purposes:
        allowed = purposes if isinstance(purposes, (list, tuple, set)) else [purposes]
        wanted = {str(item).strip().upper() for item in allowed if str(item).strip()}
        if wanted and str(purpose or "").strip().upper() not in wanted:
            return False, "POLICY_PURPOSE_DENIED"
    return True, "POLICY_ALLOW"


def _mask_for(policy: AccessPolicy | None) -> tuple[bool, dict]:
    if policy is None:
        return False, {}
    mask = policy.field_mask if isinstance(policy.field_mask, dict) else {}
    rule = policy.scope_rule if isinstance(policy.scope_rule, dict) else {}
    if mask:
        return True, dict(mask)
    if rule.get("mask") is True or rule.get("deidentify") is True:
        return True, dict(DEFAULT_MASK)
    return False, {}


def _break_glass_active(actor, staff: dict, patient_id) -> bool:
    refs = [str(patient_id)]
    try:
        patient = pr.get_patient_min(str(patient_id))
        if patient.get("mrn"):
            refs.append(str(patient["mrn"]))
    except Exception:
        pass
    for ref in refs:
        try:
            if kernel.has_active_break_glass(actor, ref):
                return True
            if kernel.has_active_break_glass(actor, str(patient_id)):
                return True
        except Exception:
            continue
    return False


def _technician_diagnostic_relation(staff: dict, norm_type: str) -> bool:
    """医技技师在诊断类对象上按检验/影像执行岗位放行，不要求等于临床就诊科室。"""
    return staff.get("role") in TECHNICIANS and (
        norm_type in DIAGNOSTIC_TYPES or norm_type in FHIR_CLINICAL_TYPES
    )


def evaluate_clinical_object_access(
    actor,
    resource_type,
    action,
    *,
    patient_id=None,
    encounter_id=None,
    object_id=None,
    purpose="CLINICAL",
    tenant_id="default",
    object_type=None,
    ip_address=None,
    audit=True,
) -> AccessDecision:
    act = str(action or "READ").strip().upper()
    purpose_text = str(purpose or "CLINICAL").strip().upper()
    tenant_text = str(tenant_id or "").strip()
    norm_type = normalize_type(resource_type)
    decision = AccessDecision(
        allowed=False, decision="DENY", reason_code="ACCESS_DENIED", status_code=403,
        resource_type=str(resource_type or norm_type), action=act,
        purpose=purpose_text, tenant_id=tenant_text,
    )
    try:
        staff = staff_snapshot(actor)
    except DomainError:
        decision.reason_code = "AUTH_REQUIRED"
        decision.status_code = 401
        if audit:
            _audit_decision(decision)
        return decision
    decision.staff = staff
    if not tenant_text:
        return _deny(decision, "ACCESS_SCOPE_MISSING", 400, audit)
    resolved_kind = None
    obj = None
    if object_id is not None:
        try:
            resolved_kind, obj = resolve_local_object(norm_type, object_id, object_type=object_type)
        except DomainError:
            resolved_kind, obj = None, None
        if obj is None:
            decision.object_id = str(object_id)
            return _deny(decision, "ACCESS_OBJECT_NOT_FOUND", 404, audit)
        decision.object_type = resolved_kind
        decision.object_id = str(obj.pk)
        decision.resolved_object = obj
        obj_patient = str(getattr(obj, "patient_id", "") or "")
        obj_encounter = str(getattr(obj, "encounter_id", "") or "")
        if patient_id is not None and str(patient_id) != obj_patient:
            return _deny(decision, "ACCESS_DENIED", 403, audit)
        if encounter_id is not None and str(encounter_id) != obj_encounter:
            return _deny(decision, "ACCESS_DENIED", 403, audit)
        patient_id = patient_id or obj_patient or None
        encounter_id = encounter_id or obj_encounter or None
    if patient_id is not None:
        decision.patient_id = str(patient_id)
    if encounter_id is not None:
        decision.encounter_id = str(encounter_id)
    encounter = None
    if encounter_id is not None:
        try:
            encounter = pr.get_encounter(str(encounter_id))
        except Exception:
            return _deny(decision, "ACCESS_OBJECT_NOT_FOUND", 404, audit)
        enc_patient = str(encounter.get("patient_id") or "")
        if decision.patient_id is None:
            decision.patient_id = enc_patient
        elif decision.patient_id != enc_patient:
            return _deny(decision, "ACCESS_DENIED", 403, audit)
        if decision.encounter_id is not None and str(decision.encounter_id) != str(encounter.get("encounter_id")):
            return _deny(decision, "ACCESS_DENIED", 403, audit)
        decision.encounter_id = str(encounter.get("encounter_id"))
    if decision.patient_id is None and decision.encounter_id is None:
        return _deny(decision, "ACCESS_SCOPE_MISSING", 400, audit)

    role = staff.get("role")
    is_read = act in READ_ACTIONS
    policy = _resolve_policy(role, norm_type, act, timezone.now())
    if policy is not None:
        ok, reason = _policy_applies(
            policy, staff, decision.patient_id, decision.encounter_id, purpose=purpose_text,
        )
        if not ok:
            return _deny(decision, reason if reason != "POLICY_ALLOW" else "ACCESS_DENIED",
                         403, audit)
    policy_allow = bool(policy and isinstance(policy.scope_rule, dict) and policy.scope_rule.get("allow") is True)

    relation_ok = False
    if encounter is not None:
        dept = encounter.get("department_code")
        attending = encounter.get("attending_id")
        if role in PHYSICIANS:
            relation_ok = (
                str(attending) == str(staff["id"]) if attending
                else bool(dept and staff.get("department_code") == dept)
            )
        elif role in NURSES:
            relation_ok = bool(dept and staff.get("department_code") == dept)
        elif role in TECHNICIANS:
            relation_ok = _technician_diagnostic_relation(staff, norm_type)
    elif decision.patient_id is not None:
        if role in TECHNICIANS:
            relation_ok = _technician_diagnostic_relation(staff, norm_type)
        else:
            try:
                pr.check_patient_access_scope(actor, decision.patient_id)
                relation_ok = True
            except Exception:
                relation_ok = False

    if role in ADMIN_ROLES:
        if not is_read:
            return _deny(decision, "ACCESS_WRITE_FORBIDDEN", 403, audit)
        decision.allowed = True
        decision.decision = "MASK"
        decision.masked = True
        decision.field_mask = dict(DEFAULT_MASK)
        decision.reason_code = "ADMIN_MASKED_READ"
        decision.status_code = 200
        if audit:
            _audit_decision(decision)
        return decision
    if role == "researcher":
        if not is_read:
            return _deny(decision, "ACCESS_WRITE_FORBIDDEN", 403, audit)
        if policy_allow or (purpose_text == "RESEARCH" and decision.patient_id):
            policy_masked, policy_mask = _mask_for(policy)
            merged_mask = dict(DEFAULT_MASK)
            if policy_masked and policy_mask:
                merged_mask.update(policy_mask)
            decision.allowed = True
            decision.decision = "MASK"
            decision.masked = True
            decision.field_mask = merged_mask
            decision.reason_code = "POLICY_ALLOW" if policy_allow else "RESEARCH_DEIDENTIFIED"
            decision.status_code = 200
            if audit:
                _audit_decision(decision)
            return decision
        return _deny(decision, "ACCESS_DENIED", 403, audit)

    if norm_type not in DIAGNOSTIC_TYPES and norm_type not in FHIR_CLINICAL_TYPES and role not in DIAG_WRITERS:
        return _deny(decision, "ACCESS_DENIED", 403, audit)
    if norm_type in FHIR_CLINICAL_TYPES and not is_read and role in ADMIN_ROLES:
        return _deny(decision, "ACCESS_WRITE_FORBIDDEN", 403, audit)

    if (
        not relation_ok
        and norm_type == "critical_value"
        and act in ("LIST", "READ")
        and isinstance(obj, CriticalValueDelivery)
        and obj.target_doctor_id is not None
        and str(obj.target_doctor_id) == str(staff.get("id") or "")
    ):
        relation_ok = True
    if not relation_ok and policy_allow:
        relation_ok = True
    break_glass = False
    if not relation_ok:
        if is_read and norm_type in DIAGNOSTIC_TYPES and _break_glass_active(actor, staff, decision.patient_id):
            relation_ok = True
            break_glass = True
        else:
            return _deny(decision, "ACCESS_DENIED", 403, audit)
    if not is_read:
        if role not in DIAG_WRITERS and role != "sys_admin":
            return _deny(decision, "ACCESS_WRITE_FORBIDDEN", 403, audit)
        if break_glass:
            return _deny(decision, "ACCESS_WRITE_FORBIDDEN", 403, audit)
    masked, mask = _mask_for(policy)
    decision.allowed = True
    decision.decision = "MASK" if masked else "ALLOW"
    decision.masked = masked
    decision.field_mask = mask
    decision.break_glass = break_glass
    decision.break_glass_reason = "emergency access" if break_glass else ""
    decision.reason_code = "BREAK_GLASS_READ" if break_glass else (
        "POLICY_ALLOW" if policy_allow else "CARE_RELATION_ALLOW"
    )
    decision.status_code = 200
    if audit:
        _audit_decision(decision)
    return decision


def evaluate_physician_critical_care_scope(actor, *, tenant_id="default", purpose="CLINICAL"):
    from .critical_scope import build_physician_critical_scope
    return build_physician_critical_scope(actor, tenant_id=tenant_id, purpose=purpose)


def enforce_decision(decision: AccessDecision) -> AccessDecision:
    if decision.allowed:
        return decision
    if decision.status_code == 404:
        error("ACCESS_OBJECT_NOT_FOUND", "范围内不存在该对象", 404)
    if decision.reason_code == "ACCESS_SCOPE_MISSING":
        error("ACCESS_SCOPE_MISSING", "缺少租户/患者/就诊范围", 400)
    if decision.reason_code == "AUTH_REQUIRED":
        error("AUTH_REQUIRED", "需要有效员工身份", 401)
    if decision.reason_code in ("ACCESS_WRITE_FORBIDDEN",):
        error("ACCESS_WRITE_FORBIDDEN", "禁止写入该对象", 403)
    error(decision.reason_code or "ACCESS_DENIED", "无权访问该临床对象", decision.status_code, decision.to_dict())
