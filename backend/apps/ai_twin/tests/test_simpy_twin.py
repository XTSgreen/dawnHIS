"""SimPy 温启动 What-If 仿真、固定种子可复现、基线 delta、快照与租户隔离测试。"""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

from apps.ai_twin import facade
from apps.ai_twin.models import SimulationRun
from apps.patient_resource.models import Bed, DoctorSchedule, QueueTicket, ScheduleSlot
from .helpers import expect_error, key, setup_ai


def _seed_resources(ctx):
    ward = uuid4()
    for idx, status in enumerate(
        ["OCCUPIED", "OCCUPIED", "OCCUPIED", "RESERVED", "RESERVED"]
        + ["AVAILABLE"] * 5
    ):
        Bed.objects.create(
            ward_id=ward, department_code="ED", code=f"B-{idx}",
            status=status, version=1,
        )
    now = timezone.now()
    schedule = DoctorSchedule.objects.create(
        doctor_id=ctx["doc"].pk, department_code="ED",
        start_at=now, end_at=now + timedelta(hours=4), capacity=8,
        status="PUBLISHED", version=1,
    )
    for idx in range(2):
        ScheduleSlot.objects.create(
            schedule=schedule, slot_date=now.date(),
            start_at=now + timedelta(minutes=30 * idx),
            end_at=now + timedelta(minutes=30 * idx + 20),
            capacity=4, used=0, status="OPEN", version=1,
        )
    QueueTicket.objects.create(
        schedule=None, encounter_id=ctx["encounter_id"], patient_id=ctx["patient_id"],
        department_code="ED", ticket_no=1, priority=0,
        enqueued_at=now - timedelta(minutes=10), status="WAITING", version=1,
    )


def _submit(ctx, scenario_type, params, *, snapshot_digest, seed=42, horizon=60,
            idem=None, actor_key="admin"):
    return facade.submit_simulation(ctx[actor_key], {
        "scenario_type": scenario_type, "params": params, "seed": seed,
        "horizon_min": horizon, "snapshot_digest": snapshot_digest,
        "idempotency_key": idem or key(f"sim-{scenario_type}"),
    })


@pytest.mark.django_db(transaction=True)
def test_simpy_warm_start_three_scenarios_reproducible_and_delta():
    ctx = setup_ai("sim")
    _seed_resources(ctx)
    snap = facade.snapshot_meta(ctx["admin"], horizon_min=60)
    assert len(snap["digest"]) == 64
    assert snap["beds"]["total"] == 10
    assert snap["beds"]["occupied"] == 3 and snap["beds"]["reserved"] == 2
    assert snap["schedules"]["open_slots"] == 2
    assert snap["queue"]["waiting"] == 1

    cases = {
        "BED": {"beds": 10, "extra_beds": 2, "arrival_rate": 18, "los_min": 20},
        "SCHEDULE": {"doctors": 2, "extra_clinics": 1, "arrival_rate": 8,
                     "slot_minutes": 15},
        "QUEUE": {"servers": 3, "extra_servers": 1, "arrival_rate": 10,
                  "service_time_min": 5},
    }
    results = {}
    idems = {}
    for scenario_type, params in cases.items():
        idem = f"sim-{scenario_type}-repro"
        idems[scenario_type] = idem
        submitted = _submit(ctx, scenario_type, params, snapshot_digest=snap["digest"],
                            idem=idem)
        assert submitted["status"] == "QUEUED" and submitted["replayed"] is False
        run1 = facade.run_simulation(submitted["simulation_id"], actor=ctx["admin"])
        assert run1["status"] == "SUCCEEDED"
        assert len(run1["result_digest"]) == 64
        for metric in ("avg_wait_min", "p50_wait_min", "p90_wait_min",
                       "occupancy_rate", "queue_peak", "completed", "rejected"):
            assert metric in run1["metrics"] and metric in run1["baseline_metrics"]
            assert metric in run1["delta"]
        assert run1["metrics"] != run1["baseline_metrics"]

        again = _submit(ctx, scenario_type, params, snapshot_digest=snap["digest"])
        run2 = facade.run_simulation(again["simulation_id"], actor=ctx["admin"])
        assert run2["status"] == "SUCCEEDED"
        assert run2["metrics"] == run1["metrics"]
        assert run2["baseline_metrics"] == run1["baseline_metrics"]
        assert run2["delta"] == run1["delta"]
        results[scenario_type] = run1

    bed = results["BED"]
    assert bed["delta"]["occupancy_rate"] <= 0
    assert bed["metrics"]["occupancy_rate"] != bed["baseline_metrics"]["occupancy_rate"]
    assert any("warm_start=true" == item for item in bed["assumptions"])

    # 幂等重放与摘要冲突
    replay = _submit(ctx, "BED", cases["BED"], snapshot_digest=snap["digest"],
                     idem=idems["BED"])
    assert replay["replayed"] is True
    assert replay["simulation_id"] == bed["simulation_id"]
    with expect_error("SIM_IDEMPOTENCY_CONFLICT", 409):
        _submit(ctx, "BED", {"beds": 11, "extra_beds": 2, "arrival_rate": 18,
                             "los_min": 20},
                snapshot_digest=snap["digest"], idem=idems["BED"])
    existing = facade.list_simulations(ctx["admin"])
    assert existing["count"] >= 6


@pytest.mark.django_db(transaction=True)
def test_twin_stale_snapshot_param_bounds_tenant_isolation_and_cancel():
    ctx = setup_ai("twin")
    snap = facade.snapshot_meta(ctx["admin"], horizon_min=60)

    # 过期快照摘要 409
    with expect_error("SIM_SNAPSHOT_STALE", 409):
        _submit(ctx, "BED", {"beds": 5, "arrival_rate": 4}, snapshot_digest="a" * 64)

    # 参数越界与身份字段夹带 422
    bad_params = [
        ("BED", {"beds": -1}),
        ("BED", {"beds": 2.5}),
        ("BED", {"unknown_field": 1}),
        ("BED", {"patient_id": str(ctx["patient_id"]), "beds": 5}),
        ("BED", {"task": "13800138000", "beds": 5}),
        ("BED", {"arrival_rate": -2}),
        ("BED", {"no_show_rate": 2.0}),
        ("WARD", {"beds": 5}),
    ]
    for scenario_type, params in bad_params:
        with expect_error("SIM_PARAM_INVALID", 422):
            _submit(ctx, scenario_type, params, snapshot_digest=snap["digest"])
    with expect_error("SIM_PARAM_INVALID", 422):
        _submit(ctx, "BED", {"beds": 5}, snapshot_digest=snap["digest"], seed=-1)
    with expect_error("SIM_PARAM_INVALID", 422):
        _submit(ctx, "BED", {"beds": 5}, snapshot_digest=snap["digest"], horizon=0)
    with expect_error("SIM_PARAM_INVALID", 422):
        _submit(ctx, "BED", {"beds": 5}, snapshot_digest="short")

    # 提交后快照变化 -> 运行时 409 且终态 FAILED
    submitted = _submit(ctx, "BED", {"beds": 5, "arrival_rate": 4},
                        snapshot_digest=snap["digest"], idem="twin-stale")
    Bed.objects.create(
        ward_id=uuid4(), department_code="ED", code="B-NEW",
        status="AVAILABLE", version=1,
    )
    with expect_error("SIM_SNAPSHOT_STALE", 409):
        facade.run_simulation(submitted["simulation_id"], actor=ctx["admin"])
    failed = facade.get_simulation(ctx["admin"], submitted["simulation_id"])
    assert failed["status"] == "FAILED" and failed["error_code"] == "SIM_SNAPSHOT_STALE"

    # 新快照下提交与幂等重放/冲突
    fresh = facade.snapshot_meta(ctx["admin"], horizon_min=60)
    created = _submit(ctx, "QUEUE", {"servers": 2, "arrival_rate": 5, "service_time_min": 4},
                      snapshot_digest=fresh["digest"], idem="twin-idem")
    assert created["status"] == "QUEUED"
    replay = _submit(ctx, "QUEUE", {"servers": 2, "arrival_rate": 5, "service_time_min": 4},
                     snapshot_digest=fresh["digest"], idem="twin-idem")
    assert replay["replayed"] is True and replay["simulation_id"] == created["simulation_id"]
    with expect_error("SIM_IDEMPOTENCY_CONFLICT", 409):
        _submit(ctx, "QUEUE", {"servers": 3, "arrival_rate": 5, "service_time_min": 4},
                snapshot_digest=fresh["digest"], idem="twin-idem")

    # 租户隔离 404（不同科室主任不可见/不可取消）
    with expect_error("SIM_SCENARIO_NOT_FOUND", 404):
        facade.get_simulation(ctx["other_director"], created["simulation_id"])
    with expect_error("SIM_SCENARIO_NOT_FOUND", 404):
        facade.cancel_simulation(ctx["other_director"], created["simulation_id"])
    assert facade.list_simulations(ctx["other_director"])["count"] == 0

    # 取消排队仿真幂等；已成功/运行中不可取消
    canceled = facade.cancel_simulation(ctx["admin"], created["simulation_id"])
    assert canceled["status"] == "CANCELED"
    assert facade.cancel_simulation(ctx["admin"], created["simulation_id"])["status"] == "CANCELED"
    after_cancel = facade.run_simulation(created["simulation_id"], actor=ctx["admin"])
    assert after_cancel["status"] == "CANCELED"
    with expect_error("SIM_CANCEL_DENIED", 409):
        facade.cancel_simulation(ctx["admin"], submitted["simulation_id"])

    running = _submit(ctx, "BED", {"beds": 4, "arrival_rate": 3},
                      snapshot_digest=fresh["digest"], idem="twin-running")
    SimulationRun.objects.filter(pk=running["simulation_id"]).update(
        status="RUNNING", started_at=timezone.now(),
    )
    with expect_error("SIM_CANCEL_DENIED", 409):
        facade.cancel_simulation(ctx["admin"], running["simulation_id"])
