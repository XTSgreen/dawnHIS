"""仿真 service_capacity、插槽状态字段与显式运行租户隔离回归测试。"""

from __future__ import annotations

import pytest

from apps.ai_twin import facade
from .helpers import key, register, setup_ai


@pytest.mark.django_db(transaction=True)
def test_service_capacity_param_drives_scenario_capacity_and_slot_status():
    ctx = setup_ai("b2sim")
    snap = facade.snapshot_meta(ctx["admin"], horizon_min=60)
    submitted = facade.submit_simulation(ctx["admin"], {
        "scenario_type": "QUEUE",
        "params": {"service_capacity": 5, "arrival_rate": 6, "service_time_min": 4},
        "seed": 42, "horizon_min": 60, "snapshot_digest": snap["digest"],
        "idempotency_key": key("b2-capacity"),
    })
    run = facade.run_simulation(submitted["simulation_id"], actor=ctx["admin"])
    assert run["status"] == "SUCCEEDED"
    assert "whatif.capacity=5" in run["assumptions"]
    assert "baseline.capacity=5" in run["assumptions"]
    assert run["metrics"]["completed"] > 0

    slot = register(ctx, "B2_VISIBLE_SLOT", "AI_SHADOW")
    assert slot["status"] == "ENABLED" and slot["enabled"] is True
    disabled = facade.set_slot_enabled(ctx["admin"], "B2_VISIBLE_SLOT", False)
    assert disabled["status"] == "DISABLED" and disabled["enabled"] is False


@pytest.mark.django_db(transaction=True)
def test_explicit_run_simulation_enforces_same_tenant_scope_as_list():
    ctx = setup_ai("b2ten")
    snap = facade.snapshot_meta(ctx["admin"], horizon_min=60)
    submitted = facade.submit_simulation(ctx["admin"], {
        "scenario_type": "QUEUE",
        "params": {"service_capacity": 3, "arrival_rate": 6, "service_time_min": 4},
        "seed": 7, "horizon_min": 30, "snapshot_digest": snap["digest"],
        "idempotency_key": key("b2-tenant"),
    })
    with pytest.raises(facade.DomainError) as exc:
        facade.run_simulation(submitted["simulation_id"], actor=ctx["other_director"])
    assert exc.value.code == "SIM_SCENARIO_NOT_FOUND" and exc.value.status_code == 404
    assert facade.get_simulation(ctx["admin"], submitted["simulation_id"])["status"] == "QUEUED"
    run = facade.run_simulation(submitted["simulation_id"], actor=ctx["admin"])
    assert run["status"] == "SUCCEEDED"
    assert facade.list_simulations(ctx["other_director"])["count"] == 0
