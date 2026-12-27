"""危急值工作队列与护理/医技授权就诊范围收口。"""

from __future__ import annotations

from django.db.models import Q

from apps.patient_resource import facade as pr

from ..models import CriticalValueDelivery
from .access_guard import AccessDecision
from .common import NURSES, PHYSICIANS, TECHNICIANS, staff_snapshot


def authorized_encounter_ids(actor, *, role=None, staff=None) -> set[str]:
    staff = staff or staff_snapshot(actor)
    if role and staff.get("role") != role:
        return set()
    if staff.get("role") not in NURSES | PHYSICIANS:
        return set()
    ids: set[str] = set()
    offset = 0
    while offset < 5000:
        result = pr.list_encounters(actor=actor, limit=200, offset=offset)
        items = result.get("items") or []
        ids.update(str(item["encounter_id"]) for item in items if item.get("encounter_id"))
        if len(items) < 200:
            break
        offset += 200
    return ids


def _scope_decision(staff, *, purpose, tenant_id, resource_type="critical_value"):
    return AccessDecision(
        allowed=True, decision="ALLOW", reason_code="WORK_QUEUE_ALLOW", status_code=200,
        resource_type=resource_type, action="LIST",
        purpose=str(purpose or "CLINICAL").upper(), tenant_id=str(tenant_id or "default"),
        staff=staff,
    )


def build_physician_critical_scope(actor, *, tenant_id="default", purpose="CLINICAL", staff=None):
    staff = staff or staff_snapshot(actor)
    if staff.get("role") not in PHYSICIANS:
        return None
    encounters = pr.list_encounters(actor=actor, limit=200).get("items") or []
    encounter_ids = [
        item.get("encounter_id") for item in encounters if item.get("encounter_id")
    ]
    decision = _scope_decision(staff, purpose=purpose, tenant_id=tenant_id)
    queryset = CriticalValueDelivery.objects.filter(
        Q(target_doctor_id=staff["id"]) | Q(encounter_id__in=encounter_ids)
    )
    return decision, queryset


def build_critical_work_scope(actor, *, tenant_id="default", purpose="CLINICAL", staff=None):
    staff = staff or staff_snapshot(actor)
    role = staff.get("role")
    if role in PHYSICIANS:
        return build_physician_critical_scope(
            actor, tenant_id=tenant_id, purpose=purpose, staff=staff,
        )
    if role not in NURSES | TECHNICIANS:
        return None
    decision = _scope_decision(
        staff, purpose=purpose, tenant_id=tenant_id,
        resource_type="critical_value",
    )
    if role in NURSES:
        ids = authorized_encounter_ids(actor, role="nurse", staff=staff)
        return decision, CriticalValueDelivery.objects.filter(encounter_id__in=ids)
    return decision, CriticalValueDelivery.objects.all()
