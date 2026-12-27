"""批量等价访问裁决：单次快照、单次策略加载、批量就诊预取与队列级汇总审计。"""

from __future__ import annotations

from uuid import UUID

from django.utils import timezone

from apps.kernel import facade as kernel
from apps.patient_resource import facade as pr

from ..models import AccessPolicy, CriticalValueDelivery, ImagingReport, LabReport, Specimen
from .access_guard import (
    AccessDecision, DEFAULT_MASK, DIAGNOSTIC_TYPES, FHIR_CLINICAL_TYPES, READ_ACTIONS,
    _mask_for, _policy_applies, _technician_diagnostic_relation, models_q_effective,
    normalize_type, sort_policies_for_resolution,
)
from .common import ADMIN_ROLES, DIAG_WRITERS, NURSES, PHYSICIANS, TECHNICIANS


def _canonical_id(value) -> str:
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError, AttributeError):
        return str(value)


def _deny(decision: AccessDecision, reason: str, status: int) -> AccessDecision:
    decision.allowed = False
    decision.decision = "NOT_FOUND" if status == 404 else "DENY"
    decision.reason_code = reason
    decision.status_code = status
    decision.masked = False
    return decision


def _resolve_prefetched(obj, norm_type: str, object_id):
    if obj is None or str(getattr(obj, "pk", "")) != str(object_id):
        return None, None
    if norm_type in ("report", "lab_report"):
        if isinstance(obj, LabReport):
            return "lab_report", obj
        if isinstance(obj, ImagingReport):
            return "imaging_report", obj
        return None, None
    if norm_type == "imaging_report":
        return ("imaging_report", obj) if isinstance(obj, ImagingReport) else (None, None)
    if norm_type in ("specimen", "dispatch"):
        return ("specimen", obj) if isinstance(obj, Specimen) else (None, None)
    if norm_type == "critical_value":
        return ("critical_value", obj) if isinstance(obj, CriticalValueDelivery) else (None, None)
    return None, None


class BatchAccessEvaluator:
    """在同一请求快照内复刻 evaluate_clinical_object_access 的全部分支。"""

    def __init__(self, actor, staff: dict, *, purpose="CLINICAL", tenant_id="default"):
        self.actor = actor
        self.staff = staff
        self.purpose = str(purpose or "CLINICAL")
        self.tenant_id = str(tenant_id or "default")
        self.now = timezone.now()
        self._policies = None
        self._policy_cache: dict[tuple[str, str], AccessPolicy | None] = {}
        self._encounters: dict[str, dict | None] = {}
        self._candidate_patient_ids: set[str] = set()
        self._patient_mins: dict[str, dict] | None = None
        self._bg_refs: set[str] | None = None
        self._bg_cache: dict[str, bool] = {}

    def set_candidate_patient_ids(self, patient_ids) -> None:
        self._candidate_patient_ids = {str(item) for item in patient_ids if item is not None}

    def prefetch_encounters(self, encounter_ids) -> None:
        keys = {_canonical_id(item) for item in encounter_ids if item is not None}
        if not keys:
            return
        refs = pr.get_encounter_refs_batch(keys)
        for key in keys:
            self._encounters[key] = refs.get(key)

    def _get_encounter(self, encounter_id):
        key = _canonical_id(encounter_id)
        if key not in self._encounters:
            try:
                refs = pr.get_encounter_refs_batch([key])
            except Exception:
                refs = {}
            self._encounters[key] = refs.get(key)
        return self._encounters[key]

    def _ensure_policies(self) -> list[AccessPolicy]:
        if self._policies is None:
            rows = AccessPolicy.objects.filter(
                role_code=self.staff.get("role"), status="ACTIVE",
                action__in=("LIST", "READ", "*"), effective_from__lte=self.now,
            ).filter(models_q_effective(self.now)).order_by(
                "-version", "-effective_from", "-pk",
            )
            self._policies = sort_policies_for_resolution(rows)
        return self._policies

    def _resolve_policy(self, resource_type: str, action: str) -> AccessPolicy | None:
        key = (str(resource_type), str(action))
        if key in self._policy_cache:
            return self._policy_cache[key]
        norm = normalize_type(resource_type)
        types = {resource_type, norm, "object", "*"}
        actions = {action, "*"}
        role = self.staff.get("role")
        selected = None
        for policy in self._ensure_policies():
            if policy.role_code != role:
                continue
            if policy.resource_type in types and policy.action in actions:
                selected = policy
                break
        self._policy_cache[key] = selected
        return selected

    def _patient_min_refs(self) -> dict[str, dict]:
        if self._patient_mins is None:
            ids = sorted(self._candidate_patient_ids)
            try:
                self._patient_mins = pr.get_patients_min_batch(ids) if ids else {}
            except Exception:
                self._patient_mins = {}
        return self._patient_mins

    def _break_glass_active(self, patient_id) -> bool:
        if patient_id is None:
            return False
        key = str(patient_id)
        if key in self._bg_cache:
            return self._bg_cache[key]
        active = False
        try:
            if self._bg_refs is None:
                raw = kernel.list_active_break_glass_patient_refs(self.actor) or []
                self._bg_refs = {str(item) for item in raw}
            if key in self._bg_refs:
                active = True
            else:
                patient = self._patient_min_refs().get(key)
                mrn = str(patient.get("mrn") or "") if isinstance(patient, dict) else ""
                if mrn and mrn in self._bg_refs:
                    active = True
        except Exception:
            active = False
        self._bg_cache[key] = active
        return active

    def evaluate(self, resource_type, action, *, local_obj=None, patient_id=None,
                 encounter_id=None, object_id=None, purpose=None, tenant_id=None):
        act = str(action or "READ").strip().upper()
        purpose_text = str(self.purpose if purpose is None else purpose or "CLINICAL").strip().upper()
        tenant_text = str(self.tenant_id if tenant_id is None else tenant_id or "").strip()
        norm_type = normalize_type(resource_type)
        decision = AccessDecision(
            allowed=False, decision="DENY", reason_code="ACCESS_DENIED", status_code=403,
            resource_type=str(resource_type or norm_type), action=act,
            purpose=purpose_text, tenant_id=tenant_text,
        )
        staff = self.staff
        decision.staff = staff
        if not tenant_text:
            return _deny(decision, "ACCESS_SCOPE_MISSING", 400)
        obj = None
        if object_id is not None:
            resolved_kind, obj = _resolve_prefetched(local_obj, norm_type, object_id)
            if obj is None:
                decision.object_id = str(object_id)
                return _deny(decision, "ACCESS_OBJECT_NOT_FOUND", 404)
            decision.object_type = resolved_kind
            decision.object_id = str(obj.pk)
            decision.resolved_object = obj
            obj_patient = str(getattr(obj, "patient_id", "") or "")
            obj_encounter = str(getattr(obj, "encounter_id", "") or "")
            if patient_id is not None and str(patient_id) != obj_patient:
                return _deny(decision, "ACCESS_DENIED", 403)
            if encounter_id is not None and str(encounter_id) != obj_encounter:
                return _deny(decision, "ACCESS_DENIED", 403)
            patient_id = patient_id or obj_patient or None
            encounter_id = encounter_id or obj_encounter or None
        if patient_id is not None:
            decision.patient_id = str(patient_id)
        if encounter_id is not None:
            decision.encounter_id = str(encounter_id)
        encounter = None
        if encounter_id is not None:
            encounter = self._get_encounter(encounter_id)
            if encounter is None:
                return _deny(decision, "ACCESS_OBJECT_NOT_FOUND", 404)
            enc_patient = str(encounter.get("patient_id") or "")
            if decision.patient_id is None:
                decision.patient_id = enc_patient
            elif decision.patient_id != enc_patient:
                return _deny(decision, "ACCESS_DENIED", 403)
            if (decision.encounter_id is not None
                    and str(decision.encounter_id) != str(encounter.get("encounter_id"))):
                return _deny(decision, "ACCESS_DENIED", 403)
            decision.encounter_id = str(encounter.get("encounter_id"))
        if decision.patient_id is None and decision.encounter_id is None:
            return _deny(decision, "ACCESS_SCOPE_MISSING", 400)
        role = staff.get("role")
        is_read = act in READ_ACTIONS
        policy = self._resolve_policy(norm_type, act)
        if policy is not None:
            ok, reason = _policy_applies(
                policy, staff, decision.patient_id, decision.encounter_id,
                purpose=purpose_text,
            )
            if not ok:
                return _deny(
                    decision, reason if reason != "POLICY_ALLOW" else "ACCESS_DENIED", 403,
                )
        policy_allow = bool(
            policy and isinstance(policy.scope_rule, dict)
            and policy.scope_rule.get("allow") is True
        )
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
                    pr.check_patient_access_scope(self.actor, decision.patient_id)
                    relation_ok = True
                except Exception:
                    relation_ok = False
        if role in ADMIN_ROLES:
            if not is_read:
                return _deny(decision, "ACCESS_WRITE_FORBIDDEN", 403)
            decision.allowed = True
            decision.decision = "MASK"
            decision.masked = True
            decision.field_mask = dict(DEFAULT_MASK)
            decision.reason_code = "ADMIN_MASKED_READ"
            decision.status_code = 200
            return decision
        if role == "researcher":
            if not is_read:
                return _deny(decision, "ACCESS_WRITE_FORBIDDEN", 403)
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
                return decision
            return _deny(decision, "ACCESS_DENIED", 403)
        if (norm_type not in DIAGNOSTIC_TYPES and norm_type not in FHIR_CLINICAL_TYPES
                and role not in DIAG_WRITERS):
            return _deny(decision, "ACCESS_DENIED", 403)
        if norm_type in FHIR_CLINICAL_TYPES and not is_read and role in ADMIN_ROLES:
            return _deny(decision, "ACCESS_WRITE_FORBIDDEN", 403)
        if (not relation_ok and norm_type == "critical_value" and act in ("LIST", "READ")
                and isinstance(obj, CriticalValueDelivery) and obj.target_doctor_id is not None
                and str(obj.target_doctor_id) == str(staff.get("id") or "")):
            relation_ok = True
        if not relation_ok and policy_allow:
            relation_ok = True
        break_glass = False
        if not relation_ok:
            if is_read and norm_type in DIAGNOSTIC_TYPES and self._break_glass_active(decision.patient_id):
                relation_ok = True
                break_glass = True
            else:
                return _deny(decision, "ACCESS_DENIED", 403)
        if not is_read:
            if role not in DIAG_WRITERS and role != "sys_admin":
                return _deny(decision, "ACCESS_WRITE_FORBIDDEN", 403)
            if break_glass:
                return _deny(decision, "ACCESS_WRITE_FORBIDDEN", 403)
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
        return decision


def record_work_queue_audit(staff: dict, kind: str, *, returned_count: int, total_count: int,
                            denied_count: int, masked: bool, purpose, tenant_id,
                            break_glass: bool = False) -> None:
    actor_id = str(staff.get("id") or "anonymous")
    actor_name = str(staff.get("username") or staff.get("display_name") or actor_id)
    actor_role = str(staff.get("role") or "unknown")
    purpose_text = str(purpose or "CLINICAL").strip().upper()
    tenant_text = str(tenant_id or "default")
    if total_count == 0 and denied_count > 0:
        decision_name, audit_action, result = "DENY", "ACCESS_DENY_LIST", "DENIED"
    elif masked:
        decision_name, audit_action, result = "MASK", "ACCESS_MASK_LIST", "SUCCESS"
    else:
        decision_name, audit_action, result = "ALLOW", "ACCESS_ALLOW_LIST", "SUCCESS"
    if total_count == 0 and denied_count == 0:
        reason = "WORK_QUEUE_EMPTY"
    elif decision_name == "DENY":
        reason = "ACCESS_DENIED"
    elif decision_name == "MASK":
        reason = "POLICY_ALLOW"
    else:
        reason = "WORK_QUEUE_ALLOW"
    detail = {
        "decision": decision_name, "reason_code": reason, "resource_type": kind,
        "action": "LIST", "purpose": purpose_text, "tenant_id": tenant_text,
        "returned_count": int(returned_count), "total_count": int(total_count),
        "denied_count": int(denied_count), "masked": bool(masked),
        "break_glass": bool(break_glass),
    }
    kernel.record_audit(
        actor_id=actor_id, actor_name=actor_name, actor_role=actor_role,
        action=audit_action, resource_type=kind, resource_id=kind, result=result,
        purpose_of_use=purpose_text, break_glass=bool(break_glass),
        break_glass_reason="work queue break glass read" if break_glass else "",
        detail=detail,
    )
