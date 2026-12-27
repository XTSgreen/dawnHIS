"""明确 total_doses 的 QD 等频次自动排满足额执行计划回归测试。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone as dt_timezone

import pytest
from django.utils import timezone

from apps.orders_med import facade
from apps.orders_med.models import OrderExecutionPlan
from .helpers import key, make_active_order, make_catalog, make_plans, setup_med


@pytest.mark.django_db(transaction=True)
def test_qd_total_doses_ten_generates_ten_interval_plans_and_qty_consistent():
    ctx = setup_med("b5plan")
    make_catalog("QD10", pack_dose=1)
    order = make_active_order(
        ctx, "QD10", dose="1", freq_code="QD", total_doses=10,
    )
    result = make_plans(ctx, order["order_id"])
    assert result["total_count"] == 10
    assert len(result["plans"]) == 10
    assert [plan["seq"] for plan in result["plans"]] == list(range(1, 11))
    times = [datetime.fromisoformat(plan["planned_at"]) for plan in result["plans"]]
    for previous, current in zip(times, times[1:]):
        assert (current.astimezone(dt_timezone.utc) - previous.astimezone(dt_timezone.utc)).total_seconds() == 24 * 3600
    assert OrderExecutionPlan.objects.filter(order_id=order["order_id"]).count() == 10
    assert order["authorized_qty"] == "10.0000"


@pytest.mark.django_db(transaction=True)
def test_qd_total_doses_ten_with_fourteen_day_window_caps_at_ten():
    ctx = setup_med("b5plan14")
    make_catalog("QD10W", pack_dose=1)
    start = timezone.now() + timedelta(hours=1)
    order = make_active_order(
        ctx, "QD10W", dose="1", freq_code="QD", total_doses=10,
        start_at=start, end_at=start + timedelta(days=14),
    )
    from apps.gateway.services.outbox_projector import process_outbox_once
    process_outbox_once(limit=100)
    plans = list(
        OrderExecutionPlan.objects.filter(order_id=order["order_id"]).order_by("seq")
    )
    assert len(plans) == 10
    assert [plan.seq for plan in plans] == list(range(1, 11))
    assert all(plan.status == "PLANNED" for plan in plans)

    make_catalog("QD10M", pack_dose=1)
    manual = make_active_order(
        ctx, "QD10M", dose="1", freq_code="QD", total_doses=10,
        start_at=start, end_at=start + timedelta(days=14),
    )
    result = make_plans(ctx, manual["order_id"])
    assert result["total_count"] == 10
    assert len(result["plans"]) == 10


@pytest.mark.django_db(transaction=True)
def test_due_planned_plan_becomes_ready_and_executes_while_future_is_blocked():
    from apps.orders_med import facade
    from apps.orders_med.models import OrderExecutionPlan
    from .helpers import make_dispensed_order, setup_med

    ctx = setup_med("b5due")
    make_catalog("DUE1", pack_dose=1)
    future = timezone.now() + timedelta(hours=6)
    data = make_dispensed_order(
        ctx, "DUE1", dose="1", total_doses=1,
        order_kwargs={"freq_code": "TEMP", "start_at": future},
    )
    plan_id = data["plan"]["plan_id"]
    plan_row = OrderExecutionPlan.objects.get(pk=plan_id)
    assert plan_row.status == "PLANNED"
    with pytest.raises(facade.DomainError) as exc:
        facade.execute_medication_administration(
            plan_id, order_id=data["order"]["order_id"], patient_no=ctx["mrn"],
            batch_no="B1", dose_given="1", route="PO", actor=ctx["nurse"],
            idempotency_key=key("b5-due-early"),
        )
    assert exc.value.code == "PLAN_NOT_READY_409"
    plan_row.refresh_from_db()
    assert plan_row.status == "PLANNED"
    plan_row.planned_at = timezone.now() - timedelta(seconds=1)
    plan_row.window_seconds = 30
    plan_row.save(update_fields=["planned_at", "window_seconds"])
    executed = facade.execute_medication_administration(
        plan_id, order_id=data["order"]["order_id"], patient_no=ctx["mrn"],
        batch_no="B1", dose_given="1", route="PO", actor=ctx["nurse"],
        idempotency_key=key("b5-due-ok"),
    )
    assert executed["status"] == "EXECUTED" and executed["plan_status"] == "EXECUTED"


@pytest.mark.django_db(transaction=True)
def test_bid_q6h_and_stat_frequency_windows():
    ctx = setup_med("b5plan2")
    make_catalog("BID6", pack_dose=1)
    bid = make_active_order(ctx, "BID6", dose="1", freq_code="BID", total_doses=6)
    bid_plans = make_plans(ctx, bid["order_id"])["plans"]
    assert len(bid_plans) == 6
    t0 = datetime.fromisoformat(bid_plans[0]["planned_at"])
    t1 = datetime.fromisoformat(bid_plans[1]["planned_at"])
    assert (t1 - t0).total_seconds() == 12 * 3600

    make_catalog("STAT1", pack_dose=1)
    stat = make_active_order(ctx, "STAT1", dose="1", freq_code="STAT", total_doses=1)
    assert facade.ensure_execution_plans_for_order(
        stat["order_id"], idempotency_key=key("b5-stat-plan"),
    )["total_count"] == 1
