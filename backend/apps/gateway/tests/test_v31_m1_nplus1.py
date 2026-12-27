"""批量授权等价性与 N+1 消除回归测试。"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.diagnostics import facade as diagnostics
from apps.diagnostics.models import AccessPolicy, Specimen
from apps.diagnostics.services.access_guard import (
    AccessDecision, evaluate_clinical_object_access, normalize_type,
)
from apps.diagnostics.services.access_query import serialize_object
from apps.diagnostics.services.access_workqueue import _base_rows
from apps.diagnostics.services.common import staff_snapshot
from apps.kernel.models import Department, StaffUser
from apps.orders_med import facade as orders
from apps.orders_med.models import ClinicalOrder, OrderExecutionPlan
from apps.patient_resource.models import Encounter, Patient


def _user(username, role, dept):
    return StaffUser.objects.create_user(
        username=username, password="Prod#Admin2026x",
        staff_no=f"V31-{username}-{uuid4().hex[:6]}", role=role, department=dept,
        display_name=username, license_no="LIC-V31-0001" if role in {
            "outpatient_doc", "inpatient_doc", "nurse", "pharmacist",
        } else "",
    )


def _patient_mrn(prefix):
    return Patient.objects.create(
        mrn=f"{prefix}-{uuid4().hex[:10].upper()}", name=f"{prefix}患者",
        birth_date=timezone.localdate() - timedelta(days=365 * 40),
        sex="M", status="ACTIVE", department_code="ED",
    )


def _encounter(patient, dept_code, doc):
    return Encounter.objects.create(
        patient=patient, department_code=dept_code, attending_id=doc.pk,
        mode="OUTPATIENT", status="ACTIVE", started_at=timezone.now(),
    )


def _specimens(patient, encounter, count, *, start=0, statuses=None):
    now = timezone.now()
    statuses = statuses or ("APPLIED", "COLLECTED", "RECEIVED", "REQUESTED")
    rows = []
    for index in range(start, start + count):
        moment = now + timedelta(seconds=index)
        rows.append(Specimen(
            barcode=f"V31-SPEC-{uuid4().hex[:14]}", order_id=uuid4(),
            patient_id=patient.pk, encounter_id=encounter.pk,
            status=statuses[index % len(statuses)], item_codes=["K", "NA"],
            created_at=moment, updated_at=moment, version=1,
        ))
    return Specimen.objects.bulk_create(rows)


def _reference_work_queue(actor, resource_type, *, status=None, barcode=None,
                          purpose="CLINICAL", tenant_id="default", limit=50, offset=0):
    kind = normalize_type(resource_type)
    staff = staff_snapshot(actor)
    base = _base_rows(actor, staff, kind, purpose=purpose, tenant_id=tenant_id)
    rows = base
    if status:
        rows = rows.filter(status=str(status).upper())
    elif staff.get("role") in {"nurse"} and kind == "specimen":
        rows = rows.filter(status__in=("REQUESTED", "APPLIED"))
    elif kind == "critical_value":
        rows = rows.filter(status__in=("PENDING", "DELIVERED", "ESCALATED"))
    if barcode and kind == "specimen":
        rows = rows.filter(barcode=str(barcode))
    denied_count = 0
    allowed_rows = []
    for row in rows.order_by("-created_at"):
        common = {
            "patient_id": str(row.patient_id), "encounter_id": str(row.encounter_id),
            "object_id": str(row.pk), "purpose": purpose, "tenant_id": tenant_id,
            "audit": False,
        }
        list_decision = evaluate_clinical_object_access(actor, kind, "LIST", **common)
        if not list_decision.allowed:
            denied_count += 1
            continue
        read_decision = evaluate_clinical_object_access(actor, kind, "READ", **common)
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
    elif denied_count:
        decision_out.update({
            "allowed": False, "decision": "DENY", "reason_code": "ACCESS_DENIED",
            "status_code": 403, "masked": False,
        })
    result = {
        "count": total, "items": items, "objects": items,
        "masked": masked_flag, "decision": decision_out,
    }
    if kind == "specimen":
        result["specimens"] = items
    return result


def _create_plans(encounter, patient, doc, count, *, start=0):
    now = timezone.now()
    local_now = timezone.localtime(now)
    order_rows = []
    for index in range(start, start + count):
        order_rows.append(ClinicalOrder(
            encounter_id=encounter.pk, patient_id=patient.pk,
            order_no=f"V31-ORD-{uuid4().hex[:12]}", order_type="DRUG",
            drug_code="V31-DRUG", dose=Decimal("10"), dose_unit="mg", route="PO",
            freq_code="QD", status="ACTIVE", review_status="APPROVED",
            authorized_qty=Decimal("1"), created_by=doc.pk,
            created_at=now + timedelta(seconds=index),
            updated_at=now + timedelta(seconds=index), version=1,
        ))
    ClinicalOrder.objects.bulk_create(order_rows)
    plan_rows = []
    for index, order in enumerate(order_rows, start=start):
        moment = now + timedelta(minutes=index)
        plan_rows.append(OrderExecutionPlan(
            order=order, seq=1, planned_at=moment,
            local_date=local_now.date(), local_time=local_now.time(),
            rule_type="QD", status="READY" if index % 2 == 0 else "PLANNED",
            max_doses=1, max_daily_dose=Decimal("0"),
            min_interval_minutes=0, window_seconds=0,
            created_at=moment, updated_at=moment, version=1,
        ))
    OrderExecutionPlan.objects.bulk_create(plan_rows)


@pytest.mark.django_db(transaction=True)
def test_work_queue_batch_equivalence_with_per_row_guard_and_pagination():
    ed = Department.objects.create(code="V31-ED", name="急诊科")
    card = Department.objects.create(code="V31-CARD", name="心内科")
    tech = _user("v31_tech", "technician", ed)
    nurse = _user("v31_nurse", "nurse", ed)
    doc = _user("v31_doc", "outpatient_doc", ed)
    other_doc = _user("v31_other_doc", "outpatient_doc", card)
    ed_patient = _patient_mrn("V31ED")
    card_patient = _patient_mrn("V31CARD")
    ed_enc = _encounter(ed_patient, ed.code, doc)
    card_enc = _encounter(card_patient, card.code, other_doc)
    _specimens(ed_patient, ed_enc, 12)
    _specimens(card_patient, card_enc, 12)

    for kwargs in ({}, {"limit": 7, "offset": 3}, {"status": "APPLIED"}):
        assert (
            diagnostics.list_specimens(tech, **kwargs)
            == _reference_work_queue(tech, "specimen", **kwargs)
        )
    assert (
        diagnostics.list_specimens(nurse, limit=5, offset=2)
        == _reference_work_queue(nurse, "specimen", limit=5, offset=2)
    )

    now = timezone.now()
    scope = {"allow": True, "encounter_ids": [str(ed_enc.pk)]}
    for action in ("LIST", "READ"):
        AccessPolicy.objects.create(
            role_code="technician", resource_type="specimen", action=action,
            scope_rule=scope, field_mask={"item_codes": "MASK"},
            effective_from=now - timedelta(hours=1), status="ACTIVE", version=1,
        )
    for kwargs in ({"limit": 5, "offset": 4}, {"limit": 100, "offset": 0}):
        refactored = diagnostics.list_specimens(tech, **kwargs)
        reference = _reference_work_queue(tech, "specimen", **kwargs)
        assert refactored == reference
        assert refactored["count"] == 12 and refactored["masked"] is True
        assert all(item["encounter_id"] == str(ed_enc.pk) for item in refactored["items"])
        assert all(item["item_codes"] == "[MASKED]" for item in refactored["items"])

    AccessPolicy.objects.create(
        role_code="technician", resource_type="specimen", action="LIST",
        scope_rule={"allow": False}, field_mask={},
        effective_from=timezone.now(), status="ACTIVE", version=2,
    )
    denied = diagnostics.list_specimens(tech)
    assert denied == _reference_work_queue(tech, "specimen")
    assert denied["count"] == 0 and denied["items"] == []
    assert denied["decision"]["decision"] == "DENY"
    assert denied["decision"]["status_code"] == 403


@pytest.mark.django_db(transaction=True)
def test_nplus1_sql_counts_constant_for_plans_and_work_queue():
    ed = Department.objects.create(code="V31N-ED", name="急诊科")
    card = Department.objects.create(code="V31N-CARD", name="心内科")
    nurse = _user("v31n_nurse", "nurse", ed)
    tech = _user("v31n_tech", "technician", ed)
    doc = _user("v31n_doc", "outpatient_doc", ed)
    other_doc = _user("v31n_other_doc", "outpatient_doc", card)
    ed_patient = _patient_mrn("V31NED")
    card_patient = _patient_mrn("V31NCARD")
    ed_enc = _encounter(ed_patient, ed.code, doc)
    card_enc = _encounter(card_patient, card.code, other_doc)

    def measure(fn):
        with CaptureQueriesContext(connection) as captured:
            result = fn()
        return len(captured), result

    _create_plans(ed_enc, ed_patient, doc, 5)
    _create_plans(card_enc, card_patient, other_doc, 5)
    plans_sql_small, plans_small = measure(lambda: orders.list_plans(None, actor=nurse))
    assert plans_small["count"] == 5
    _create_plans(ed_enc, ed_patient, doc, 20, start=5)
    _create_plans(card_enc, card_patient, other_doc, 20, start=5)
    plans_sql_large, plans_large = measure(lambda: orders.list_plans(None, actor=nurse))
    assert plans_large["count"] == 25
    assert plans_sql_small <= 15 and plans_sql_large <= 15
    assert plans_sql_large == plans_sql_small

    _specimens(ed_patient, ed_enc, 5, statuses=("APPLIED",))
    diagnostics.list_specimens(tech)
    diagnostics.list_specimens(nurse)
    wq_tech_small, wq_tech_result = measure(
        lambda: diagnostics.list_specimens(tech, limit=25, offset=0),
    )
    wq_nurse_small, wq_nurse_result = measure(
        lambda: diagnostics.list_specimens(nurse, limit=25, offset=0),
    )
    assert wq_tech_result["count"] == 5 and wq_nurse_result["count"] == 5
    _specimens(ed_patient, ed_enc, 20, start=5, statuses=("APPLIED",))
    wq_tech_large, wq_tech_result = measure(
        lambda: diagnostics.list_specimens(tech, limit=25, offset=0),
    )
    wq_nurse_large, wq_nurse_result = measure(
        lambda: diagnostics.list_specimens(nurse, limit=25, offset=0),
    )
    assert wq_tech_result["count"] == 25 and wq_nurse_result["count"] == 25
    for sql_small, sql_large in (
        (wq_tech_small, wq_tech_large), (wq_nurse_small, wq_nurse_large),
    ):
        assert sql_small <= 25 and sql_large <= 25
        assert sql_large == sql_small
