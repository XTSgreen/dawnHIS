"""统一给药管道：五查八对、最小间隔、PRN 日上限、令牌原子消费、补录与事务原子性。"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import DatabaseError, connection, transaction
from django.utils import timezone

from apps.kernel.models import AuditLog, EventLog, OutboxEvent
from apps.orders_med import facade
from apps.orders_med.models import (
    ClinicalOverrideApproval, MedAdminEventLink, MedicationAdministration, MedicationTask,
    OrderExecutionPlan, OverrideConsumption, PrnAdministrationGuard,
    RetrospectiveAdminReview, SkinTestGateEvidence,
)
from .helpers import (
    STRONG, issue_token, key, make_active_order, make_batch, make_catalog,
    make_dispensed_order, make_plans, review_approved, setup_med,
)


def _admin_kwargs(ctx, data, **overrides):
    order = data["order"]
    values = {
        "plan_id": data["plan"]["plan_id"], "order_id": order["order_id"],
        "patient_no": ctx["mrn"], "batch_no": "B1", "dose_given": order["dose"],
        "route": "PO",
    }
    values.update(overrides)
    return values


def _raw_error(sql, params):
    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(sql, params)
    return str(exc.value).lower()


@pytest.mark.django_db(transaction=True)
def test_unified_admin_five_rights_atomic_mar_event_task_and_idempotency():
    ctx = setup_med("adm")
    make_catalog("DRUG-M")
    data = make_dispensed_order(
        ctx, "DRUG-M", dose="10", total_doses=1, order_kwargs={"freq_code": "TEMP"},
    )
    for override, code in (
        ({"patient_no": ""}, "INVALID_REQUEST_422"),
        ({"batch_no": ""}, "INVALID_REQUEST_422"),
        ({"dose_given": "0"}, "INVALID_REQUEST_422"),
        ({"route": "BAD-ROUTE"}, "ROUTE_INVALID_422"),
    ):
        with pytest.raises(facade.DomainError) as exc:
            facade.execute_medication_administration(
                actor=ctx["nurse"], idempotency_key=key("adm-bad"),
                **_admin_kwargs(ctx, data, **override),
            )
        assert exc.value.code == code
    assert MedicationAdministration.objects.count() == 0
    assert OrderExecutionPlan.objects.get(pk=data["plan"]["plan_id"]).status == "READY"
    result = facade.execute_medication_administration(
        actor=ctx["nurse"], idempotency_key="adm-ok", **_admin_kwargs(ctx, data),
    )
    assert result["status"] == "EXECUTED" and result["plan_status"] == "EXECUTED"
    assert result["event_id"] and result["outbox_event_id"] and result["task_id"]
    mar = MedicationAdministration.objects.get(pk=result["mar_id"])
    assert mar.is_retrospective is False and mar.status == "EXECUTED"
    assert mar.batch_no == "B1" and mar.dose_given == Decimal("10")
    assert abs((mar.administered_at - timezone.now()).total_seconds()) < 60
    plan = OrderExecutionPlan.objects.get(pk=data["plan"]["plan_id"])
    assert plan.status == "EXECUTED" and plan.executed_count == 1
    link = MedAdminEventLink.objects.get(mar=mar)
    assert str(link.event_id) == result["event_id"]
    assert str(link.task_id) == result["task_id"]
    task = MedicationTask.objects.get(pk=result["task_id"])
    assert task.status == "COMPLETED" and task.completed_by == ctx["nurse"].pk
    event = EventLog.objects.get(pk=result["event_id"])
    assert event.event_type == "NURSE_ADMINISTERED"
    outbox = OutboxEvent.objects.get(pk=result["outbox_event_id"])
    assert outbox.topic == "NURSE_ADMINISTERED"
    assert AuditLog.objects.filter(
        action="EXECUTE_MEDICATION_ADMINISTRATION", resource_id=result["mar_id"],
    ).exists()
    replay = facade.execute_medication_administration(
        actor=ctx["nurse"], idempotency_key="adm-ok", **_admin_kwargs(ctx, data),
    )
    assert replay["mar_id"] == result["mar_id"]
    assert MedicationAdministration.objects.count() == 1
    assert EventLog.objects.filter(event_type="NURSE_ADMINISTERED").count() == 1
    assert MedicationTask.objects.count() == 1
    with pytest.raises(facade.DomainError) as exc:
        facade.execute_medication_administration(
            actor=ctx["nurse"], idempotency_key="adm-ok",
            **_admin_kwargs(ctx, data, dose_given="9"),
        )
    assert exc.value.code == "IDEMPOTENCY_MISMATCH_409"
    with pytest.raises(facade.DomainError) as exc:
        facade.execute_medication_administration(
            actor=ctx["nurse"], idempotency_key=key("adm-dup"), **_admin_kwargs(ctx, data),
        )
    assert exc.value.code == "ADMIN_DUPLICATE_409"
    assert MedicationAdministration.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_min_interval_window_override_and_prn_daily_limit_reset():
    ctx = setup_med("iv")
    make_catalog("DRUG-I")
    now = timezone.now()
    data = make_dispensed_order(
        ctx, "DRUG-I", dose="10", total_doses=2,
        order_kwargs={"freq_code": "TEMP", "min_interval_minutes": 240,
                      "start_at": now - timedelta(seconds=5)},
        plan_kwargs={"interval_hours": 0.001},
    )
    order = data["order"]
    plan1, plan2 = data["plans"][0], data["plans"][1]
    assert plan2["status"] == "READY"
    facade.execute_medication_administration(
        plan1["plan_id"], order_id=order["order_id"], patient_no=ctx["mrn"],
        batch_no="B1", dose_given="10", route="PO", actor=ctx["nurse"],
        idempotency_key=key("iv-first"),
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.execute_medication_administration(
            plan2["plan_id"], order_id=order["order_id"], patient_no=ctx["mrn"],
            batch_no="B1", dose_given="10", route="PO", actor=ctx["nurse"],
            idempotency_key=key("iv-no-token"),
        )
    assert exc.value.code == "MIN_INTERVAL_NOT_MET_409"
    wrong = issue_token(ctx, order, plan2["plan_id"], override_type="WINDOW_OVERRIDE")
    with pytest.raises(facade.DomainError) as exc:
        facade.execute_medication_administration(
            plan2["plan_id"], order_id=order["order_id"], patient_no=ctx["mrn"],
            batch_no="B1", dose_given="10", route="PO", approval_no=wrong["approval_no"],
            actor=ctx["nurse"], idempotency_key=key("iv-wrong-type"),
        )
    assert exc.value.code == "OVERRIDE_BINDING_MISMATCH_409"
    assert ClinicalOverrideApproval.objects.get(
        approval_no=wrong["approval_no"],
    ).status == "ISSUED"
    assert MedicationAdministration.objects.count() == 1
    assert OrderExecutionPlan.objects.get(pk=plan2["plan_id"]).status == "READY"
    right = issue_token(ctx, order, plan2["plan_id"], override_type="MIN_INTERVAL_OVERRIDE")
    executed = facade.execute_medication_administration(
        plan2["plan_id"], order_id=order["order_id"], patient_no=ctx["mrn"],
        batch_no="B1", dose_given="10", route="PO", approval_no=right["approval_no"],
        actor=ctx["nurse"], idempotency_key=key("iv-ok"),
    )
    assert executed["approval_consumed"] is True
    approval = ClinicalOverrideApproval.objects.get(approval_no=right["approval_no"])
    assert approval.status == "CONSUMED"
    assert str(OverrideConsumption.objects.get(approval=approval).mar_id) == executed["mar_id"]
    assert ClinicalOverrideApproval.objects.get(
        approval_no=wrong["approval_no"],
    ).status == "ISSUED"

    # 超计划给药窗需 WINDOW_OVERRIDE
    w_ctx = setup_med("wn")
    make_catalog("DRUG-W")
    old_start = timezone.now() - timedelta(hours=1)
    w_data = make_dispensed_order(
        w_ctx, "DRUG-W", dose="10", total_doses=1,
        order_kwargs={"freq_code": "TEMP", "window_seconds": 30, "start_at": old_start},
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.execute_medication_administration(
            actor=w_ctx["nurse"], idempotency_key=key("wn-no-token"),
            **_admin_kwargs(w_ctx, w_data),
        )
    assert exc.value.code == "WINDOW_OVERRIDE_REQUIRED_409"
    window_token = issue_token(
        w_ctx, w_data["order"], w_data["plan"]["plan_id"], override_type="WINDOW_OVERRIDE",
    )
    w_ok = facade.execute_medication_administration(
        actor=w_ctx["nurse"], idempotency_key=key("wn-ok"),
        approval_no=window_token["approval_no"], **_admin_kwargs(w_ctx, w_data),
    )
    assert w_ok["status"] == "EXECUTED" and w_ok["approval_consumed"] is True

    # PRN 适应证、日次数/日剂量与跨日重置
    p_ctx = setup_med("pr")
    make_catalog("DRUG-P", prn_max_per_day=2, daily_max_dose="20")
    p_data = make_dispensed_order(
        p_ctx, "DRUG-P", dose="10", total_doses=3,
        order_kwargs={"freq_code": "PRN", "max_doses": 3, "prn_max_per_day": 2,
                      "indication_codes": ["PAIN"], "max_daily_dose": "20"},
        plan_kwargs={"max_doses": 3},
    )
    p_order = p_data["order"]
    p1, p2, p3 = p_data["plans"]
    with pytest.raises(facade.DomainError) as exc:
        facade.execute_medication_administration(
            p1["plan_id"], order_id=p_order["order_id"], patient_no=p_ctx["mrn"],
            batch_no="B1", dose_given="10", route="PO", indication_code="FEVER",
            actor=p_ctx["nurse"], idempotency_key=key("pr-bad-ind"),
        )
    assert exc.value.code == "PRN_INDICATION_REQUIRED_422"
    for idx, plan in enumerate((p1, p2)):
        facade.execute_medication_administration(
            plan["plan_id"], order_id=p_order["order_id"], patient_no=p_ctx["mrn"],
            batch_no="B1", dose_given="10", route="PO", indication_code="PAIN",
            actor=p_ctx["nurse"], idempotency_key=key(f"pr-ok-{idx}"),
        )
    with pytest.raises(facade.DomainError) as exc:
        facade.execute_medication_administration(
            p3["plan_id"], order_id=p_order["order_id"], patient_no=p_ctx["mrn"],
            batch_no="B1", dose_given="10", route="PO", indication_code="PAIN",
            actor=p_ctx["nurse"], idempotency_key=key("pr-limit"),
        )
    assert exc.value.code == "PRN_DAILY_LIMIT_409"
    assert MedicationAdministration.objects.filter(order_id=p_order["order_id"]).count() == 2
    assert PrnAdministrationGuard.objects.filter(order_id=p_order["order_id"]).count() == 1
    tomorrow = timezone.now() + timedelta(days=1)
    with patch("apps.orders_med.services.administration.db_now", return_value=tomorrow), \
            patch("apps.orders_med.services.schedules.db_now", return_value=tomorrow):
        feasible = facade.check_prn_eligibility(
            p_order["order_id"], p3["plan_id"], "PAIN", actor=p_ctx["nurse"],
        )
        assert feasible["allowed"] is True and feasible["remaining_count"] == 2
        facade.execute_medication_administration(
            p3["plan_id"], order_id=p_order["order_id"], patient_no=p_ctx["mrn"],
            batch_no="B1", dose_given="10", route="PO", indication_code="PAIN",
            actor=p_ctx["nurse"], idempotency_key=key("pr-next-day"),
        )
    assert PrnAdministrationGuard.objects.filter(order_id=p_order["order_id"]).count() == 2
    assert MedicationAdministration.objects.filter(order_id=p_order["order_id"]).count() == 3


@pytest.mark.django_db(transaction=True)
def test_retrospective_dual_review_check_constraints_and_trigger_immutability():
    ctx = setup_med("ret")
    make_catalog("DRUG-RET")
    data = make_dispensed_order(
        ctx, "DRUG-RET", dose="10", total_doses=1, order_kwargs={"freq_code": "TEMP"},
    )
    order = data["order"]
    plan = data["plan"]
    occurred = (timezone.now() - timedelta(hours=1)).isoformat()
    base = {
        "plan_id": plan["plan_id"], "order_id": order["order_id"], "patient_no": ctx["mrn"],
        "batch_no": "B1", "dose_given": "10", "route": "PO", "occurred_at": occurred,
        "reason_code": "WARD_EMERGENCY", "evidence_ref": "EVID-2026-01",
    }
    with pytest.raises(facade.DomainError) as exc:
        facade.record_retrospective_administration(
            actor=ctx["nurse"], idempotency_key=key("ret-no-evidence"),
            **{**base, "evidence_ref": "", "reviewer_a_id": ctx["nurse"].pk,
               "reviewer_b_id": ctx["nurse2"].pk, "reviewer_a_password": STRONG,
               "reviewer_b_password": STRONG},
        )
    assert exc.value.code == "RETROSPECTIVE_EVIDENCE_MISSING_422"
    with pytest.raises(facade.DomainError) as exc:
        facade.record_retrospective_administration(
            actor=ctx["nurse"], idempotency_key=key("ret-no-review"), **base,
        )
    assert exc.value.code == "RETROSPECTIVE_REVIEW_REQUIRED_409"
    with pytest.raises(facade.DomainError) as exc:
        facade.record_retrospective_administration(
            actor=ctx["nurse"], idempotency_key=key("ret-same-review"), **base,
            reviewer_a_id=ctx["nurse"].pk, reviewer_b_id=ctx["nurse"].pk,
            reviewer_a_password=STRONG, reviewer_b_password=STRONG,
        )
    assert exc.value.code == "RETROSPECTIVE_REVIEW_REQUIRED_409"
    with pytest.raises(facade.DomainError) as exc:
        facade.record_retrospective_administration(
            actor=ctx["nurse"], idempotency_key=key("ret-wrong-pw"), **base,
            reviewer_a_id=ctx["nurse"].pk, reviewer_b_id=ctx["nurse2"].pk,
            reviewer_a_password="wrong", reviewer_b_password=STRONG,
        )
    assert exc.value.code == "RETROSPECTIVE_REVIEW_REQUIRED_409"
    with pytest.raises(facade.DomainError) as exc:
        facade.record_retrospective_administration(
            actor=ctx["nurse"], idempotency_key=key("ret-future"), **{**base, "occurred_at": (
                timezone.now() + timedelta(hours=1)
            ).isoformat()},
            reviewer_a_id=ctx["nurse"].pk, reviewer_b_id=ctx["nurse2"].pk,
            reviewer_a_password=STRONG, reviewer_b_password=STRONG,
        )
    assert exc.value.code == "RETROSPECTIVE_TIME_INVALID_422"
    with pytest.raises(facade.DomainError) as exc:
        facade.record_retrospective_administration(
            actor=ctx["pharmacist"], idempotency_key=key("ret-pharm"), **base,
            reviewer_a_id=ctx["nurse"].pk, reviewer_b_id=ctx["nurse2"].pk,
            reviewer_a_password=STRONG, reviewer_b_password=STRONG,
        )
    assert exc.value.code == "RETROSPECTIVE_NOT_ALLOWED_403"
    retro = facade.record_retrospective_administration(
        actor=ctx["nurse"], idempotency_key="ret-ok", **base,
        reviewer_a_id=ctx["nurse"].pk, reviewer_b_id=ctx["nurse2"].pk,
        reviewer_a_password=STRONG, reviewer_b_password=STRONG,
    )
    assert retro["status"] == "RETROSPECTIVE" and retro["is_retrospective"] is True
    mar = MedicationAdministration.objects.get(pk=retro["mar_id"])
    assert mar.is_retrospective is True and mar.status == "RETROSPECTIVE"
    assert str(mar.retrospective_review_id) == retro["retrospective_review_id"]
    review = RetrospectiveAdminReview.objects.get(pk=retro["retrospective_review_id"])
    assert review.reviewer_a != review.reviewer_b
    assert MedAdminEventLink.objects.filter(mar=mar).exists()
    assert EventLog.objects.filter(pk=retro["event_id"]).first().event_type == (
        "RETROSPECTIVE_MEDICATION_ADMINISTERED"
    )
    mar_table = MedicationAdministration._meta.db_table
    assert "om_" in _raw_error(
        f'UPDATE "{mar_table}" SET dose_given = 99 WHERE id = %s', [mar.pk.hex],
    )
    assert "om_" in _raw_error(f'DELETE FROM "{mar_table}" WHERE id = %s', [mar.pk.hex])
    link = MedAdminEventLink.objects.get(mar=mar)
    link_table = MedAdminEventLink._meta.db_table
    assert "om_" in _raw_error(f'DELETE FROM "{link_table}" WHERE id = %s', [link.pk.hex])
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            MedicationAdministration.objects.create(
                order_id=order["order_id"], plan_id=plan["plan_id"], admin_seq=2,
                encounter_id=order["encounter_id"], patient_id=order["patient_id"],
                patient_no=ctx["mrn"], drug_code="DRUG-RET", batch=data["batch"],
                batch_no="B1", dose_given=Decimal("10"), route="PO",
                administered_at=timezone.now(), is_retrospective=True,
                retrospective_review_id=None, executed_by=ctx["nurse"].pk,
                status="RETROSPECTIVE", idempotency_key=key("ret-missing-review"),
            )


@pytest.mark.django_db(transaction=True)
def test_long_binding_required_and_discontinued_order_blocks_plan_and_admin():
    ctx = setup_med("lg")
    make_catalog("DRUG-LONG")
    order = make_active_order(ctx, "DRUG-LONG", dose="10", freq_code="LONG")
    plan = make_plans(ctx, order["order_id"])["plans"][0]
    assert plan["rule_type"] == "LONG" and plan["status"] == "READY"
    review_approved(ctx, order["order_id"], expected_version=order["version"])
    make_batch("DRUG-LONG", ctx=ctx, batch_no="B1", on_hand="30")
    facade.dispense_order(
        order["order_id"], qty="10", actor=ctx["pharmacist"], idempotency_key=key("lg-disp"),
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.execute_medication_administration(
            plan["plan_id"], order_id=order["order_id"], patient_no=ctx["mrn"],
            batch_no="B1", dose_given="10", route="PO", actor=ctx["nurse"],
            idempotency_key=key("lg-no-bind"),
        )
    assert exc.value.code == "LONG_PLAN_NOT_BOUND_409"
    with pytest.raises(facade.DomainError) as exc:
        facade.bind_long_order_plan(
            order["order_id"], plan["plan_id"], actor=ctx["other_doc"],
            idempotency_key=key("lg-bind-other"),
        )
    assert exc.value.code == "LONG_BIND_FORBIDDEN_403"
    binding = facade.bind_long_order_plan(
        order["order_id"], plan["plan_id"], actor=ctx["doc"], idempotency_key=key("lg-bind"),
    )
    assert binding["plan_id"] == plan["plan_id"]
    executed = facade.execute_medication_administration(
        plan["plan_id"], order_id=order["order_id"], patient_no=ctx["mrn"],
        batch_no="B1", dose_given="10", route="PO", actor=ctx["nurse"],
        idempotency_key=key("lg-admin"),
    )
    assert executed["status"] == "EXECUTED"
    # 停嘱后禁止再生成或执行新计划
    make_catalog("DRUG-DC")
    dc_order = make_active_order(ctx, "DRUG-DC", freq_code="TEMP", total_doses=1)
    dc_plan = make_plans(ctx, dc_order["order_id"])["plans"][0]
    facade.discontinue_order(
        dc_order["order_id"], expected_version=dc_order["version"], actor=ctx["doc"],
        idempotency_key=key("dc-stop"),
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.execute_medication_administration(
            dc_plan["plan_id"], order_id=dc_order["order_id"], patient_no=ctx["mrn"],
            batch_no="B1", dose_given="10", route="PO", actor=ctx["nurse"],
            idempotency_key=key("dc-admin"),
        )
    assert exc.value.code == "ORDER_DISCONTINUED_409"
    with pytest.raises(facade.DomainError) as exc:
        make_plans(ctx, dc_order["order_id"])
    assert exc.value.code == "ORDER_NOT_ACTIVE_409"


@pytest.mark.django_db(transaction=True)
def test_admin_transaction_rolls_back_on_event_commit_failure():
    ctx = setup_med("atm")
    make_catalog("DRUG-AT")
    data = make_dispensed_order(
        ctx, "DRUG-AT", dose="10", total_doses=1, order_kwargs={"freq_code": "TEMP"},
    )
    before_events = EventLog.objects.count()
    before_outbox = OutboxEvent.objects.count()
    before_links = MedAdminEventLink.objects.count()
    with patch(
        "apps.kernel.facade.commit_domain_events", side_effect=RuntimeError("outbox down"),
    ):
        with pytest.raises(RuntimeError):
            facade.execute_medication_administration(
                actor=ctx["nurse"], idempotency_key=key("atm-fail"),
                **_admin_kwargs(ctx, data),
            )
    assert MedicationAdministration.objects.count() == 0
    assert MedicationTask.objects.count() == 0
    assert SkinTestGateEvidence.objects.count() == 0
    assert EventLog.objects.count() == before_events
    assert OutboxEvent.objects.count() == before_outbox
    assert MedAdminEventLink.objects.count() == before_links
    plan = OrderExecutionPlan.objects.get(pk=data["plan"]["plan_id"])
    assert plan.status == "READY" and plan.executed_count == 0


@pytest.mark.django_db(transaction=True)
def test_mar_list_and_detail_restricted_to_authorized_ward_and_break_glass():
    from apps.kernel import facade as kernel
    from .helpers import make_user

    ctx = setup_med("marscope")
    make_catalog("DRUG-MARSC")
    data = make_dispensed_order(
        ctx, "DRUG-MARSC", dose="10", total_doses=1, order_kwargs={"freq_code": "TEMP"},
    )
    executed = facade.execute_medication_administration(
        actor=ctx["nurse"], idempotency_key=key("marscope-admin"),
        **_admin_kwargs(ctx, data),
    )
    mar_id = executed["mar_id"]
    assert facade.get_mar(mar_id, actor=ctx["nurse"])["mar_id"] == mar_id
    opd_nurse = make_user("marscope_opd_nurse", "nurse", ctx["opd"])
    opd_doc = make_user("marscope_opd_doc", "outpatient_doc", ctx["opd"])
    auditor = make_user("marscope_auditor", "sec_auditor", ctx["ed"])
    for actor in (opd_nurse, opd_doc):
        assert facade.list_mars(actor=actor)["count"] == 0
        with pytest.raises(facade.DomainError) as exc:
            facade.get_mar(mar_id, actor=actor)
        assert exc.value.code == "FORBIDDEN_403"
    assert facade.list_mars(actor=ctx["admin"])["count"] == 1
    assert facade.list_mars(actor=ctx["director"])["count"] == 1
    assert facade.list_mars(actor=auditor)["count"] == 1
    kernel.open_break_glass(
        actor=opd_nurse, patient_ref=ctx["patient_id"],
        reason="跨病区紧急抢救需要调阅给药记录", ttl_minutes=30,
        idempotency_key=key("marscope-bg"),
    )
    assert facade.list_mars(actor=opd_nurse)["count"] == 1
    assert facade.get_mar(mar_id, actor=opd_nurse)["mar_id"] == mar_id
