"""就诊列表只读查询（按认证主体角色与科室范围收敛）。"""

from __future__ import annotations

from django.db.models import Q

from ..models import Encounter, Patient
from .common import (
    STAFF_ADMIN, STAFF_CLINICAL, STAFF_REGISTRATION, error, make_context, row, uuid_value,
)
from .encounters import encounter_dto
from .empi import assert_self_patient, canonical_patient


def list_encounters(*, patient_id=None, encounter_id=None, department_code=None, status=None,
                    limit=100, offset=0, actor=None):
    ctx = make_context(actor)
    qs = Encounter.objects.all()
    if ctx.identity:
        target = patient_id or ctx.identity.patient_id
        if not target:
            error("FORBIDDEN_403", "缺少患者身份范围")
        patient = canonical_patient(row(Patient, target))
        assert_self_patient(ctx, patient)
        qs = qs.filter(patient_id=patient.pk)
    elif not ctx.system:
        if not ctx.staff:
            error("FORBIDDEN_403", "需要有效员工身份")
        role = ctx.staff["role"]
        if role not in STAFF_CLINICAL | STAFF_REGISTRATION:
            error("FORBIDDEN_403", "角色无权查询就诊列表")
        if role not in STAFF_ADMIN and role != "front_desk":
            own_department = ctx.staff.get("department_code") or ""
            if not own_department or (department_code and department_code != own_department):
                error("FORBIDDEN_403", "科室范围不匹配")
            qs = qs.filter(department_code=own_department)
            if role in {"outpatient_doc", "inpatient_doc"}:
                qs = qs.filter(Q(attending_id=ctx.actor_id) | Q(attending_id__isnull=True))
    if patient_id not in (None, ""):
        qs = qs.filter(patient_id=uuid_value(patient_id))
    if encounter_id not in (None, ""):
        qs = qs.filter(pk=uuid_value(encounter_id))
    if department_code:
        qs = qs.filter(department_code=str(department_code))
    if status:
        values = [item.strip().upper() for item in str(status).split(",") if item.strip()]
        if values:
            qs = qs.filter(status__in=values)
    total = qs.count()
    offset = max(0, int(offset or 0))
    limit = max(1, min(int(limit or 100), 200))
    items = [encounter_dto(obj) for obj in qs.order_by("-created_at", "pk")[offset:offset + limit]]
    return {"count": total, "items": items, "encounters": items}
