"""护士计划工作队列与总剂次硬上限双保险回归测试。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.orders_med import facade
from apps.orders_med.models import ClinicalOrder, MedicationAdministration, OrderExecutionPlan
from apps.patient_resource import facade as pr
from .helpers import (
    STRONG, key, make_active_order, make_catalog, make_dispensed_order, make_plans, make_user, setup_med,
)


@pytest.mark.django_db(transaction=True)
def test_nurse_list_plans_with_attending_and_scoped_plan_workqueue():
    ctx = setup_med("b5cq")
    make_catalog("ED-QUEUE", pack_dose=1)
    ed_order = make_active_order(ctx, "ED-QUEUE", dose="1", freq_code="TEMP", total_doses=1)
    ed_plan = make_plans(ctx, ed_order["order_id"])["plans"][0]

    opd_doc = make_user("b5cq_opd_doc", "outpatient_doc", ctx["opd"])
    opd_nurse = make_user("b5cq_opd_nurse", "nurse", ctx["opd"])
    opd_enc = pr.create_encounter(
        ctx["patient_id"], "OPD", mode="OUTPATIENT", attending_id=opd_doc.pk,
        actor=ctx["admin"], idempotency_key=key("b5cq-opd-enc"),
    )
    opd_ctx = {"encounter_id": opd_enc["encounter_id"], "doc": opd_doc}
    make_catalog("OPD-QUEUE", pack_dose=1)
    opd_order = make_active_order(
        opd_ctx, "OPD-QUEUE", dose="1", freq_code="TEMP", total_doses=1,
    )
    opd_plan = make_plans(opd_ctx, opd_order["order_id"])["plans"][0]

    nurse = APIClient()
    nurse.force_authenticate(ctx["nurse"])
    listed = nurse.get(f"/api/v3/orders-med/orders/{ed_order['order_id']}/plans")
    assert listed.status_code == 200, listed.content
    assert [row["plan_id"] for row in listed.json()["plans"]] == [ed_plan["plan_id"]]

    queue_resp = nurse.get("/api/v3/orders-med/plans")
    assert queue_resp.status_code == 200, queue_resp.content
    queue = queue_resp.json()
    ids = {row["plan_id"] for row in queue["plans"]}
    assert ed_plan["plan_id"] in ids
    assert opd_plan["plan_id"] not in ids
    row = next(item for item in queue["plans"] if item["plan_id"] == ed_plan["plan_id"])
    for field in (
        "order_id", "encounter_id", "patient_id", "drug_code", "dose", "status", "scheduled_at",
    ):
        assert row.get(field), field
    assert row["status"] in ("PLANNED", "READY")
    assert row["order_id"] == ed_order["order_id"]
    assert row["encounter_id"] == ctx["encounter_id"]

    opd_client = APIClient()
    opd_client.force_authenticate(opd_nurse)
    opd_queue = opd_client.get("/api/v3/orders-med/plans")
    assert opd_queue.status_code == 200
    opd_ids = {item["plan_id"] for item in opd_queue.json()["plans"]}
    assert opd_plan["plan_id"] in opd_ids
    assert ed_plan["plan_id"] not in opd_ids


@pytest.mark.django_db(transaction=True)
def test_order_total_doses_hard_cap_manual_schedule_and_admin_double_gate():
    ctx = setup_med("b5cd")
    make_catalog("CAP-A", pack_dose=1)
    start = timezone.now() + timedelta(hours=1)
    order = make_active_order(
        ctx, "CAP-A", dose="1", freq_code="QD", total_doses=2, start_at=start,
    )
    result = facade.generate_execution_plans(
        order["order_id"], total_doses=5, max_doses=5,
        end_at=start + timedelta(days=10), actor=ctx["doc"],
        idempotency_key=key("b5cd-cap-a"),
    )
    assert result["total_count"] == 2
    assert len(result["plans"]) == 2
    assert [item["seq"] for item in result["plans"]] == [1, 2]
    assert all(item["max_doses"] <= 2 for item in result["plans"])

    make_catalog("CAP-B", pack_dose=1)
    order_b = make_active_order(
        ctx, "CAP-B", dose="1", freq_code="QD", total_doses=2, start_at=start,
    )
    result_b = facade.generate_execution_plans(
        order_b["order_id"], max_doses=9, end_at=start + timedelta(days=10),
        actor=ctx["doc"], idempotency_key=key("b5cd-cap-b"),
    )
    assert result_b["total_count"] == 2
    assert len(result_b["plans"]) == 2

    make_catalog("CAP-ADM", pack_dose=1)
    now = timezone.now()
    data = make_dispensed_order(
        ctx, "CAP-ADM", dose="10", total_doses=2,
        order_kwargs={"freq_code": "TEMP", "start_at": now - timedelta(seconds=20)},
        plan_kwargs={"interval_hours": 0.001},
    )
    assert len(data["plans"]) == 2
    order_id = data["order"]["order_id"]
    for index, plan in enumerate(data["plans"]):
        executed = facade.execute_medication_administration(
            plan["plan_id"], order_id=order_id, patient_no=ctx["mrn"], batch_no="B1",
            dose_given="10", route="PO", actor=ctx["nurse"],
            idempotency_key=key(f"b5cd-ok-{index}"),
        )
        assert executed["status"] == "EXECUTED"
    order_row = ClinicalOrder.objects.get(pk=order_id)
    forced = OrderExecutionPlan.objects.create(
        order=order_row, seq=3, planned_at=now - timedelta(seconds=1),
        local_date=now.date(), local_time=now.time(), rule_type="TEMP", status="READY",
        max_doses=2, max_daily_dose=order_row.max_daily_dose, min_interval_minutes=0,
        window_seconds=0,
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.execute_medication_administration(
            str(forced.pk), order_id=order_id, patient_no=ctx["mrn"], batch_no="B1",
            dose_given="10", route="PO", actor=ctx["nurse"],
            idempotency_key=key("b5cd-third"),
        )
    assert exc.value.code == "ORDER_TOTAL_DOSES_EXCEEDED"
    assert exc.value.status_code == 409
    assert MedicationAdministration.objects.filter(order_id=order_id).count() == 2
    forced.refresh_from_db()
    assert forced.status == "READY"


@pytest.mark.django_db(transaction=True)
def test_retrospective_admin_respects_order_total_doses_hard_cap():
    ctx = setup_med("b5ret")
    make_catalog("RET-CAP", pack_dose=1)
    now = timezone.now()
    data = make_dispensed_order(
        ctx, "RET-CAP", dose="10", total_doses=1,
        order_kwargs={"freq_code": "TEMP", "start_at": now - timedelta(seconds=20)},
    )
    order_id = data["order"]["order_id"]
    executed = facade.execute_medication_administration(
        data["plan"]["plan_id"], order_id=order_id, patient_no=ctx["mrn"],
        batch_no="B1", dose_given="10", route="PO", actor=ctx["nurse"],
        idempotency_key=key("b5ret-first"),
    )
    assert executed["status"] == "EXECUTED"
    order_row = ClinicalOrder.objects.get(pk=order_id)
    forced = OrderExecutionPlan.objects.create(
        order=order_row, seq=2, planned_at=now - timedelta(seconds=10),
        local_date=now.date(), local_time=now.time(), rule_type="TEMP", status="READY",
        max_doses=1, max_daily_dose=order_row.max_daily_dose, min_interval_minutes=0,
        window_seconds=0,
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.record_retrospective_administration(
            str(forced.pk), order_id=order_id, patient_no=ctx["mrn"], batch_no="B1",
            dose_given="10", route="PO", occurred_at=(now - timedelta(minutes=5)).isoformat(),
            reason_code="WARD_EMERGENCY", evidence_ref="EVID-B5RET",
            reviewer_a_id=ctx["nurse"].pk, reviewer_b_id=ctx["nurse2"].pk,
            reviewer_a_password=STRONG, reviewer_b_password=STRONG,
            actor=ctx["nurse"], idempotency_key=key("b5ret-cap"),
        )
    assert exc.value.code == "ORDER_TOTAL_DOSES_EXCEEDED"
    assert exc.value.status_code == 409
    assert MedicationAdministration.objects.filter(order_id=order_id).count() == 1
    forced.refresh_from_db()
    assert forced.status == "READY"
