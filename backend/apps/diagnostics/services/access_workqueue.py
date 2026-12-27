"""医技/护理工作队列：候选范围按岗位收口，每条记录逐项经统一 access_guard 裁决后再计数分页。"""

from __future__ import annotations

from ..models import CriticalValueDelivery, ImagingReport, LabReport, Specimen
from .access_batch import BatchAccessEvaluator, record_work_queue_audit
from .access_guard import AccessDecision, normalize_type
from .common import NURSES, TECHNICIANS, staff_snapshot
from .critical_scope import authorized_encounter_ids, build_critical_work_scope

TECH_QUEUE_TYPES = {"specimen", "lab_report", "imaging_report", "critical_value"}
NURSE_QUEUE_TYPES = {"specimen", "critical_value"}
CRITICAL_ACTIVE = ("PENDING", "DELIVERED", "ESCALATED")


def _base_rows(actor, staff, kind, *, purpose, tenant_id):
    role = staff.get("role")
    if role in TECHNICIANS and kind in TECH_QUEUE_TYPES:
        if kind == "critical_value":
            scoped = build_critical_work_scope(
                actor, tenant_id=tenant_id, purpose=purpose, staff=staff,
            )
            return scoped[1] if scoped else CriticalValueDelivery.objects.none()
        if kind == "specimen":
            return Specimen.objects.all()
        if kind == "lab_report":
            return LabReport.objects.all()
        return ImagingReport.objects.all()
    if role in NURSES and kind in NURSE_QUEUE_TYPES:
        if kind == "critical_value":
            scoped = build_critical_work_scope(
                actor, tenant_id=tenant_id, purpose=purpose, staff=staff,
            )
            return scoped[1] if scoped else CriticalValueDelivery.objects.none()
        ids = authorized_encounter_ids(actor, role="nurse", staff=staff)
        return Specimen.objects.filter(encounter_id__in=ids)
    return None


def build_work_queue(actor, resource_type, *, status=None, barcode=None, purpose="CLINICAL",
                     tenant_id="default", limit=50, offset=0):
    kind = normalize_type(resource_type)
    staff = staff_snapshot(actor)
    base = _base_rows(actor, staff, kind, purpose=purpose, tenant_id=tenant_id)
    if base is None:
        return None
    rows = base
    if status:
        rows = rows.filter(status=str(status).upper())
    elif staff.get("role") in NURSES and kind == "specimen":
        rows = rows.filter(status__in=("REQUESTED", "APPLIED"))
    elif kind == "critical_value":
        rows = rows.filter(status__in=CRITICAL_ACTIVE)
    if barcode and kind == "specimen":
        rows = rows.filter(barcode=str(barcode))
    denied_count = 0
    allowed_rows: list[tuple[object, AccessDecision]] = []
    ordered = list(rows.order_by("-created_at"))
    evaluator = BatchAccessEvaluator(actor, staff, purpose=purpose, tenant_id=tenant_id)
    evaluator.set_candidate_patient_ids(str(row.patient_id) for row in ordered)
    evaluator.prefetch_encounters(str(row.encounter_id) for row in ordered)
    for row in ordered:
        common = {
            "local_obj": row, "patient_id": str(row.patient_id),
            "encounter_id": str(row.encounter_id), "object_id": str(row.pk),
            "purpose": purpose, "tenant_id": tenant_id,
        }
        list_decision = evaluator.evaluate(kind, "LIST", **common)
        if not list_decision.allowed:
            denied_count += 1
            continue
        read_decision = evaluator.evaluate(kind, "READ", **common)
        if not read_decision.allowed:
            denied_count += 1
            continue
        if read_decision.masked:
            list_decision.masked = True
            list_decision.field_mask = {
                **(list_decision.field_mask or {}), **(read_decision.field_mask or {}),
            }
            list_decision.decision = "MASK"
        allowed_rows.append((row, list_decision))
    total = len(allowed_rows)
    li = max(0, int(limit if limit is not None else 50))
    off = max(0, int(offset if offset is not None else 0))
    page = allowed_rows[off:off + li]
    from .access_query import serialize_object
    items = [serialize_object(kind, row, decision) for row, decision in page]
    masked_flag = any(item.get("masked") for item in items)
    base_decision = AccessDecision(
        allowed=True, decision="ALLOW", reason_code="WORK_QUEUE_ALLOW", status_code=200,
        resource_type=kind, action="LIST", purpose=str(purpose or "CLINICAL").upper(),
        tenant_id=str(tenant_id or "default"), staff=staff,
    )
    decision_out = page[0][1].to_dict() if page else base_decision.to_dict()
    if page:
        decision_out["masked"] = masked_flag
        if masked_flag:
            decision_out["decision"] = "MASK"
    elif total == 0 and denied_count > 0:
        decision_out.update({
            "allowed": False, "decision": "DENY", "reason_code": "ACCESS_DENIED",
            "status_code": 403, "masked": False,
        })
    record_work_queue_audit(
        staff, kind, returned_count=len(items), total_count=total,
        denied_count=denied_count, masked=masked_flag, purpose=purpose,
        tenant_id=tenant_id,
        break_glass=any(decision.break_glass for _, decision in page),
    )
    result = {
        "count": total, "items": items, "objects": items,
        "masked": masked_flag, "decision": decision_out,
    }
    if kind == "specimen":
        result["specimens"] = items
    return result
