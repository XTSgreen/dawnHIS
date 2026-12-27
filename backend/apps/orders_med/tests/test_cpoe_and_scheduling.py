"""CPOE 用药安全硬拦截与 Asia/Shanghai 排程、PRN、TEMP 测试。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal

import pytest
from django.utils import timezone

from apps.orders_med import facade
from apps.orders_med.models import ClinicalOrder, OrderSafetySnapshot, TempOrderQuota
from apps.orders_med.services.common import SHANGHAI
from .helpers import (
    STRONG, add_allergy, key, make_active_order, make_catalog, make_plans, setup_med,
)


@pytest.mark.django_db(transaction=True)
def test_cpoe_hard_stops_and_order_state_machine():
    ctx = setup_med("cpoe")
    make_catalog("ALG1", allergy_group="PEN", drug_name="青霉素类")
    add_allergy(ctx, "PEN")
    with pytest.raises(facade.DomainError) as exc:
        facade.draft_order(
            ctx["encounter_id"], "ALG1", "10", actor=ctx["doc"],
            idempotency_key=key("alg"),
        )
    assert exc.value.code == "DRUG_ALLERGY_HARD_STOP_409"
    assert ClinicalOrder.objects.count() == 0

    make_catalog("DOSE1", dose_max="50", daily_max_dose="100")
    with pytest.raises(facade.DomainError) as exc:
        facade.draft_order(
            ctx["encounter_id"], "DOSE1", "60", actor=ctx["doc"], idempotency_key=key("dose-max"),
        )
    assert exc.value.code == "DOSE_RANGE_EXCEEDED_422"
    with pytest.raises(facade.DomainError) as exc:
        facade.draft_order(
            ctx["encounter_id"], "DOSE1", "30", freq_code="QID", actor=ctx["doc"],
            idempotency_key=key("dose-daily"),
        )
    assert exc.value.code == "DOSE_RANGE_EXCEEDED_422"

    make_catalog("INT1", interaction_drug_codes=["INT2"])
    make_catalog("INT2")
    int2 = make_active_order(ctx, "INT2")
    assert int2["status"] == "ACTIVE"
    with pytest.raises(facade.DomainError) as exc:
        facade.draft_order(
            ctx["encounter_id"], "INT1", "10", actor=ctx["doc"], idempotency_key=key("inter"),
        )
    assert exc.value.code == "INTERACTION_HARD_STOP_409"

    make_catalog("DUP1")
    make_active_order(ctx, "DUP1")
    with pytest.raises(facade.DomainError) as exc:
        facade.draft_order(
            ctx["encounter_id"], "DUP1", "10", actor=ctx["doc"], idempotency_key=key("dup"),
        )
    assert exc.value.code == "DUPLICATE_DRUG_ORDER_409"

    make_catalog("NORM1")
    with pytest.raises(facade.DomainError) as exc:
        facade.draft_order(
            ctx["encounter_id"], "NORM1", "10", actor=ctx["nurse"], idempotency_key=key("nurse-draft"),
        )
    assert exc.value.code == "PRESCRIBER_FORBIDDEN_403"
    with pytest.raises(facade.DomainError) as exc:
        facade.draft_order(
            ctx["encounter_id"], "NORM1", "10", actor=ctx["other_doc"],
            idempotency_key=key("other-draft"),
        )
    assert exc.value.code == "PRESCRIBER_FORBIDDEN_403"
    draft = facade.draft_order(
        ctx["encounter_id"], "NORM1", "10", actor=ctx["doc"], idempotency_key="cpoe-draft",
    )
    assert draft["status"] == "DRAFT" and draft["safety_snapshot"]["result_level"] == "PASS"
    assert OrderSafetySnapshot.objects.filter(order_id=draft["order_id"]).count() == 1
    replay = facade.draft_order(
        ctx["encounter_id"], "NORM1", "10", actor=ctx["doc"], idempotency_key="cpoe-draft",
    )
    assert replay["order_id"] == draft["order_id"]
    with pytest.raises(facade.DomainError) as exc:
        facade.draft_order(
            ctx["encounter_id"], "NORM1", "11", actor=ctx["doc"], idempotency_key="cpoe-draft",
        )
    assert exc.value.code == "IDEMPOTENCY_MISMATCH_409"
    with pytest.raises(facade.DomainError) as exc:
        facade.verify_order(
            draft["order_id"], expected_version=draft["version"], actor=ctx["other_doc"],
            idempotency_key=key("verify-other"),
        )
    assert exc.value.code == "ORDER_VERIFY_FORBIDDEN_403"
    with pytest.raises(facade.DomainError) as exc:
        facade.verify_order(draft["order_id"], expected_version=None, actor=ctx["doc"],
                            idempotency_key=key("verify-nomat"))
    assert exc.value.code == "IF_MATCH_REQUIRED_428"
    with pytest.raises(facade.DomainError) as exc:
        facade.verify_order(
            draft["order_id"], expected_version=99, actor=ctx["doc"], idempotency_key=key("verify-stale"),
        )
    assert exc.value.code == "ORDER_STALE_409"
    verified = facade.verify_order(
        draft["order_id"], expected_version=draft["version"], opinion="同意",
        actor=ctx["doc"], idempotency_key="cpoe-verify",
    )
    assert verified["status"] == "VERIFIED" and verified["version"] == 1
    assert OrderSafetySnapshot.objects.filter(order_id=draft["order_id"]).count() == 2
    replay_v = facade.verify_order(
        draft["order_id"], expected_version=draft["version"], opinion="同意",
        actor=ctx["doc"], idempotency_key="cpoe-verify",
    )
    assert replay_v["version"] == verified["version"]
    activated = facade.activate_order(
        draft["order_id"], expected_version=verified["version"], actor=ctx["doc"],
        idempotency_key="cpoe-activate",
    )
    assert activated["status"] == "ACTIVE" and activated["version"] == 2
    discontinued = facade.discontinue_order(
        draft["order_id"], reason_code="CLINICAL_CHANGE", expected_version=activated["version"],
        actor=ctx["doc"], idempotency_key="cpoe-stop",
    )
    assert discontinued["status"] == "DISCONTINUED"
    with pytest.raises(facade.DomainError) as exc:
        facade.discontinue_order(
            draft["order_id"], expected_version=discontinued["version"], actor=ctx["doc"],
            idempotency_key=key("stop-again"),
        )
    assert exc.value.code == "ORDER_ALREADY_TERMINAL_409"


@pytest.mark.django_db(transaction=True)
def test_fixed_times_cross_year_q8h_and_timezone_validation():
    ctx = setup_med("sched")
    make_catalog("FIX1")
    start = datetime(2026, 12, 31, 23, 30, tzinfo=SHANGHAI)
    end = datetime(2027, 1, 2, 0, 30, tzinfo=SHANGHAI)
    order = make_active_order(
        ctx, "FIX1", freq_code="FIXED_TIMES", start_at=start, end_at=end,
    )
    with pytest.raises(facade.DomainError) as exc:
        facade.generate_execution_plans(
            order["order_id"], timezone_name="UTC", actor=ctx["doc"],
            idempotency_key=key("tz-bad"),
        )
    assert exc.value.code == "TIMEZONE_INVALID_422"
    result = make_plans(
        ctx, order["order_id"], fixed_times=["00:00", "08:00"],
    )
    assert result["timezone"] == "Asia/Shanghai" and result["total_count"] == 3
    expected = [
        datetime(2026, 12, 31, 16, 0, tzinfo=dt_timezone.utc),
        datetime(2027, 1, 1, 0, 0, tzinfo=dt_timezone.utc),
        datetime(2027, 1, 1, 16, 0, tzinfo=dt_timezone.utc),
    ]
    for idx, plan in enumerate(result["plans"]):
        assert plan["seq"] == idx + 1
        assert datetime.fromisoformat(plan["planned_at"]).astimezone(dt_timezone.utc) == expected[idx]
    assert [p["local_date"] for p in result["plans"]] == ["2027-01-01", "2027-01-01", "2027-01-02"]
    assert [p["local_time"] for p in result["plans"]] == ["00:00:00", "08:00:00", "00:00:00"]
    with pytest.raises(facade.DomainError) as exc:
        make_plans(ctx, order["order_id"], fixed_times=["00:00"])
    assert exc.value.code == "PLAN_DUPLICATE_409"

    make_catalog("Q8H1")
    q_start = datetime(2027, 1, 1, 6, 0, tzinfo=SHANGHAI)
    q_end = q_start + timedelta(hours=25)
    q_order = make_active_order(
        ctx, "Q8H1", freq_code="Q8H", start_at=q_start, end_at=q_end,
    )
    q_result = make_plans(ctx, q_order["order_id"])
    assert q_result["total_count"] == 4
    local_times = [
        datetime.fromisoformat(p["planned_at"]).astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M")
        for p in q_result["plans"]
    ]
    assert local_times == [
        "2027-01-01 06:00", "2027-01-01 14:00", "2027-01-01 22:00", "2027-01-02 06:00",
    ]


@pytest.mark.django_db(transaction=True)
def test_plan_pause_resume_cancel_discontinue_and_prn_eligibility():
    ctx = setup_med("plc")
    make_catalog("TEMP1")
    now = timezone.now()
    order = make_active_order(
        ctx, "TEMP1", freq_code="TEMP", total_doses=2, start_at=now - timedelta(seconds=5),
    )
    plans = make_plans(ctx, order["order_id"], interval_hours=0.001)["plans"]
    assert len(plans) == 2 and all(p["status"] == "READY" for p in plans)
    assert TempOrderQuota.objects.get(order_id=order["order_id"]).total_doses == 2
    plan2 = plans[1]
    paused = facade.pause_plan(
        plan2["plan_id"], reason="等待评估", expected_version=plan2["version"],
        actor=ctx["doc"], idempotency_key=key("pause"),
    )
    assert paused["status"] == "PAUSED"
    with pytest.raises(facade.DomainError) as exc:
        facade.pause_plan(
            plan2["plan_id"], reason="重复", expected_version=paused["version"],
            actor=ctx["doc"], idempotency_key=key("pause2"),
        )
    assert exc.value.code == "PLAN_NOT_PAUSABLE_409"
    resumed = facade.resume_plan(
        plan2["plan_id"], expected_version=paused["version"], actor=ctx["doc"],
        idempotency_key=key("resume"),
    )
    assert resumed["status"] == "READY"
    cancelled = facade.cancel_plan(
        plan2["plan_id"], reason="调整", expected_version=resumed["version"], actor=ctx["doc"],
        idempotency_key=key("cancel-plan"),
    )
    assert cancelled["status"] == "CANCELLED"
    with pytest.raises(facade.DomainError) as exc:
        facade.cancel_plan(
            plan2["plan_id"], reason="再次", expected_version=cancelled["version"],
            actor=ctx["doc"], idempotency_key=key("cancel-plan2"),
        )
    assert exc.value.code == "PLAN_TERMINAL_409"
    stopped = facade.discontinue_order(
        order["order_id"], reason_code="THERAPY_COMPLETE", expected_version=2,
        actor=ctx["doc"], idempotency_key=key("stop"),
    )
    assert stopped["status"] == "DISCONTINUED"
    plan1 = facade.get_execution_plan(plans[0]["plan_id"], actor=ctx["doc"])
    assert plan1["status"] == "CANCELLED"
    with pytest.raises(facade.DomainError) as exc:
        facade.resume_plan(
            plans[0]["plan_id"], expected_version=plan1["version"], actor=ctx["doc"],
            idempotency_key=key("resume-after-stop"),
        )
    assert exc.value.code == "RESUME_AFTER_DISCONTINUE_409"

    make_catalog("PRN1", prn_max_per_day=2)
    prn_order = make_active_order(
        ctx, "PRN1", freq_code="PRN", max_doses=2, prn_max_per_day=2,
        indication_codes=["PAIN"], total_doses=2,
    )
    prn_plans = make_plans(ctx, prn_order["order_id"], max_doses=2)["plans"]
    assert len(prn_plans) == 2 and prn_plans[0]["prn_flags"]["prn"] is True
    with pytest.raises(facade.DomainError) as exc:
        facade.check_prn_eligibility(
            prn_order["order_id"], prn_plans[0]["plan_id"], "FEVER", actor=ctx["nurse"],
        )
    assert exc.value.code == "PRN_INDICATION_REQUIRED_422"
    eligible = facade.check_prn_eligibility(
        prn_order["order_id"], prn_plans[0]["plan_id"], "PAIN", actor=ctx["nurse"],
    )
    assert eligible["allowed"] is True and eligible["remaining_count"] == 2
