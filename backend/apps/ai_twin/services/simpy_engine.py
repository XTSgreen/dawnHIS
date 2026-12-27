"""SimPy 温启动 What-If 离散仿真内核（确定性随机流，不写生产表）。"""

from __future__ import annotations

import math
import random
from typing import Any

import simpy

METRIC_KEYS = (
    "avg_wait_min", "p50_wait_min", "p90_wait_min", "p99_wait_min",
    "occupancy_rate", "queue_peak", "completed", "rejected", "overtime_min",
)
MAX_ARRIVALS = 4000


def _round(value: float) -> float:
    return round(float(value) + 0.0, 4)


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return _round(ordered[0])
    pos = (len(ordered) - 1) * pct
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return _round(ordered[lo])
    frac = pos - lo
    return _round(ordered[lo] + (ordered[hi] - ordered[lo]) * frac)


def _first_number(params: dict, keys: tuple[str, ...], default=None):
    for key in keys:
        if key in params and params[key] is not None:
            return params[key]
    return default


def _snapshot_parts(snapshot: dict) -> dict:
    if not isinstance(snapshot, dict):
        snapshot = {}
    beds = snapshot.get("beds") if isinstance(snapshot.get("beds"), dict) else {}
    schedules = snapshot.get("schedules") if isinstance(snapshot.get("schedules"), dict) else {}
    queue = snapshot.get("queue") if isinstance(snapshot.get("queue"), dict) else {}
    return {"beds": beds, "schedules": schedules, "queue": queue}


def _base_capacity(scenario_type: str, params: dict, snap: dict) -> tuple[int, str]:
    if scenario_type == "BED":
        snap_cap = int(snap["beds"].get("total") or 0)
        explicit = _first_number(params, ("beds", "total_beds", "capacity", "beds_total", "service_capacity"), 0)
        base = snap_cap if snap_cap > 0 else int(explicit or 0)
        return max(0, base), "beds"
    if scenario_type == "SCHEDULE":
        snap_cap = int(snap["schedules"].get("open_slots") or 0)
        if snap_cap <= 0:
            snap_cap = int(snap["schedules"].get("published_count") or 0)
        explicit = _first_number(params, ("doctors", "clinics", "rooms", "capacity", "servers", "service_capacity"), 0)
        base = snap_cap if snap_cap > 0 else int(explicit or 0)
        return max(0, base), "rooms"
    snap_cap = int(snap["schedules"].get("open_slots") or 0)
    if snap_cap <= 0:
        snap_cap = int(snap["schedules"].get("published_count") or 0)
    explicit = _first_number(params, ("servers", "windows", "counters", "capacity", "service_capacity"), 0)
    base = snap_cap if snap_cap > 0 else int(explicit or 0)
    return max(0, base), "servers"


def _config(scenario_type: str, params: dict, snap: dict, *, what_if: bool) -> dict:
    base_cap, resource_label = _base_capacity(scenario_type, params, snap)
    explicit = None
    if scenario_type == "BED":
        explicit = _first_number(params, ("beds", "total_beds", "capacity", "beds_total", "service_capacity"))
        default_rate, default_service = 2.0, 180.0
        service_keys = ("los_min", "length_of_stay_min", "service_time_min")
    elif scenario_type == "SCHEDULE":
        explicit = _first_number(params, ("doctors", "clinics", "rooms", "capacity", "servers", "service_capacity"))
        default_rate, default_service = 4.0, 15.0
        service_keys = ("slot_minutes", "service_time_min")
    else:
        explicit = _first_number(params, ("servers", "windows", "counters", "capacity", "service_capacity"))
        default_rate, default_service = 6.0, 5.0
        service_keys = ("service_time_min",)
    cap = base_cap
    if what_if:
        if explicit is not None:
            cap = int(explicit)
        extra = _first_number(params, (
            "extra_beds", "extra_servers", "extra_clinics", "extra_rooms",
            "extra_windows", "extra_counters", "capacity_delta", "extra_capacity",
        ), 0)
        cap = int(cap) + int(extra or 0)
    cap = max(0, int(cap))
    arrival_rate = float(_first_number(params, ("arrival_rate", "arrivals_per_hour"), default_rate) or 0.0)
    service_time = float(_first_number(params, service_keys + ("service_time_min",), default_service) or default_service)
    max_queue = int(_first_number(params, ("max_queue", "queue_capacity"), 100) or 0)
    max_wait = float(_first_number(params, ("max_wait_min",), 0) or 0)
    if what_if:
        arrival_rate *= float(params.get("demand_multiplier", 1.0) or 1.0)
        service_time *= float(params.get("service_multiplier", 1.0) or 1.0)
    arrival_rate = max(0.0, arrival_rate)
    service_time = max(0.01, service_time)
    max_queue = max(0, max_queue)
    if max_wait <= 0:
        max_wait = 10**9
    warnings: list[str] = []
    if cap <= 0:
        warnings.append("NO_CAPACITY")
    if arrival_rate <= 0:
        warnings.append("NO_ARRIVALS")
    if arrival_rate > 500:
        warnings.append("ARRIVAL_RATE_EXTREME")
    return {
        "capacity": cap, "arrival_rate": arrival_rate, "service_time": service_time,
        "max_queue": max_queue, "max_wait": max_wait, "resource": resource_label,
        "warnings": warnings,
    }


def _run_model(scenario_type: str, params: dict, snapshot: dict, seed: int,
               horizon_min: int, config: dict) -> tuple[dict, list[str]]:
    env = simpy.Environment()
    rng = random.Random(int(seed))
    horizon = float(horizon_min)
    snap = _snapshot_parts(snapshot)
    capacity = int(config["capacity"])
    service_time = float(config["service_time"])
    arrival_rate = float(config["arrival_rate"])
    max_queue = int(config["max_queue"])
    max_wait = float(config["max_wait"])
    resource = simpy.Resource(env, capacity=max(1, capacity)) if capacity > 0 else None
    waits: list[float] = []
    state = {"completed": 0, "rejected": 0, "queue_peak": 0, "busy_time": 0.0}
    warnings = list(config["warnings"])

    # 温启动初始状态：先按快照构造匿名初始占用/排队
    initial_occupied = 0
    initial_waiting = 0
    initial_ages: list[float] = []
    if scenario_type == "BED":
        initial_occupied = int(snap["beds"].get("occupied") or 0) + int(snap["beds"].get("reserved") or 0)
        initial_occupied = min(initial_occupied, capacity)
    else:
        initial_waiting = max(0, int(snap["queue"].get("waiting") or 0))
        oldest = max(0.0, float(snap["queue"].get("oldest_wait_minutes") or 0))
        if initial_waiting > 0:
            initial_ages = [oldest * (initial_waiting - idx) / initial_waiting
                            for idx in range(initial_waiting)]
            initial_ages = [min(a, max_wait) for a in initial_ages]

    # 预生成随机流，保证同种子同输入可复现且基线/What-If 公平对比
    warm_durations = [service_time * rng.uniform(0.5, 1.0) for _ in range(initial_occupied)]
    max_arrivals = MAX_ARRIVALS
    if arrival_rate > 0:
        expected = arrival_rate * horizon / 60.0
        max_arrivals = max(1, min(MAX_ARRIVALS, int(expected * 3 + 50)))
    arrival_offsets: list[float] = []
    if arrival_rate > 0:
        t = 0.0
        for _ in range(max_arrivals):
            t += rng.expovariate(arrival_rate / 60.0)
            if t > horizon:
                break
            arrival_offsets.append(t)
    service_durations = [service_time * rng.uniform(0.75, 1.25)
                         for _ in range(len(arrival_offsets) + initial_waiting)]
    if arrival_rate > 0 and len(arrival_offsets) >= max_arrivals:
        warnings.append("ARRIVAL_CAP_APPLIED")

    if capacity <= 0:
        state["rejected"] = initial_waiting + len(arrival_offsets)
        state["queue_peak"] = 1 if state["rejected"] else 0
        return _metrics(state, waits, capacity, horizon, scenario_type, config), warnings

    def occupy_initial(duration: float):
        req = resource.request()
        yield req
        yield env.timeout(duration)
        state["busy_time"] += duration
        resource.release(req)

    def serve(wait_start: float, duration: float, age: float = 0.0):
        req = resource.request()
        if len(resource.queue) > state["queue_peak"]:
            state["queue_peak"] = len(resource.queue)
        result = yield req | env.timeout(max_wait)
        if req in result:
            waited = max(0.0, env.now - wait_start) + age
            waits.append(waited)
            yield env.timeout(duration)
            state["busy_time"] += duration
            state["completed"] += 1
            resource.release(req)
        else:
            req.cancel()
            state["rejected"] += 1

    for duration in warm_durations:
        env.process(occupy_initial(duration))
    for idx, age in enumerate(initial_ages):
        env.process(serve(0.0, service_durations[len(arrival_offsets) + idx], age))
    for idx, offset in enumerate(arrival_offsets):
        def arrival(at: float = offset, order: int = idx):
            yield env.timeout(at - env.now)
            if resource.count >= capacity and len(resource.queue) >= max_queue:
                state["rejected"] += 1
                return
            yield env.process(serve(env.now, service_durations[order]))
        env.process(arrival())
    env.run(until=horizon)
    waiting_end = len(resource.queue) + (1 if resource.count > 0 else 0)
    state["waiting_end"] = waiting_end
    metrics = _metrics(state, waits, capacity, horizon, scenario_type, config)
    return metrics, warnings


def _metrics(state: dict, waits: list[float], capacity: int, horizon: float,
             scenario_type: str, config: dict) -> dict:
    avg = sum(waits) / len(waits) if waits else 0.0
    occupancy = (state["busy_time"] / (capacity * horizon)) if capacity > 0 and horizon > 0 else 0.0
    occupancy = max(0.0, min(1.0, occupancy))
    waiting_end = int(state.get("waiting_end", 0))
    overtime = 0.0
    if capacity > 0 and waiting_end > 0:
        overtime = min(horizon, waiting_end * float(config["service_time"]) / capacity)
    resource_label = str(config.get("resource") or scenario_type.lower())
    main = {
        "resource": resource_label,
        "utilization": _round(occupancy),
        "queue_peak": int(state["queue_peak"]),
    }
    queue_bottleneck = {
        "resource": "queue",
        "utilization": _round(min(1.0, waiting_end / max(1, int(config["max_queue"]) or 1))),
        "queue_peak": int(state["queue_peak"]),
    }
    bottlenecks = sorted([main, queue_bottleneck], key=lambda x: (-x["utilization"], x["resource"]))[:3]
    metrics = {
        "avg_wait_min": _round(avg),
        "p50_wait_min": _percentile(waits, 0.50),
        "p90_wait_min": _percentile(waits, 0.90),
        "p99_wait_min": _percentile(waits, 0.99),
        "occupancy_rate": _round(occupancy),
        "queue_peak": int(state["queue_peak"]),
        "completed": int(state["completed"]),
        "rejected": int(state["rejected"]),
        "overtime_min": _round(overtime),
        "bottlenecks": bottlenecks,
    }
    if scenario_type == "BED":
        metrics["bed_occupancy_rate"] = _round(occupancy)
    else:
        metrics["room_occupancy_rate"] = _round(occupancy)
    return metrics


def _validate_metrics(metrics: dict) -> None:
    if not isinstance(metrics, dict):
        raise ValueError("metrics_not_object")
    for key, value in metrics.items():
        if key == "bottlenecks":
            if not isinstance(value, list):
                raise ValueError("bottlenecks_not_list")
            for item in value:
                if not isinstance(item, dict):
                    raise ValueError("bottleneck_invalid")
                for sub, val in item.items():
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        if not math.isfinite(float(val)) or float(val) < 0:
                            raise ValueError("metric_invalid")
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"metric_not_numeric:{key}")
        if not math.isfinite(float(value)) or float(value) < 0:
            raise ValueError(f"metric_invalid:{key}")


def validate_metrics(metrics: dict) -> None:
    _validate_metrics(metrics)


def simulate(scenario_type: str, params: dict, snapshot: dict, *, seed: int,
             horizon_min: int) -> dict:
    """运行基线 + What-If 两次确定性温启动仿真并输出 delta。"""
    snap = _snapshot_parts(snapshot)
    assumptions = [
        f"scenario_type={scenario_type}", f"seed={int(seed)}",
        f"horizon_min={int(horizon_min)}", "warm_start=true", "decision_reference_only=true",
    ]
    warnings: list[str] = []
    baseline_cfg = _config(scenario_type, params, snap, what_if=False)
    whatif_cfg = _config(scenario_type, params, snap, what_if=True)
    baseline, base_warn = _run_model(scenario_type, params, snapshot, int(seed), int(horizon_min), baseline_cfg)
    whatif, what_warn = _run_model(scenario_type, params, snapshot, int(seed), int(horizon_min), whatif_cfg)
    warnings.extend(sorted(set(base_warn + what_warn)))
    for key in ("capacity", "arrival_rate", "service_time", "max_queue"):
        assumptions.append(f"baseline.{key}={baseline_cfg[key]}")
        assumptions.append(f"whatif.{key}={whatif_cfg[key]}")
    if scenario_type == "SCHEDULE" and params.get("overtime_limit_min") is not None:
        limit = float(params.get("overtime_limit_min") or 0)
        if whatif["overtime_min"] > limit:
            warnings.append("OVERTIME_LIMIT_EXCEEDED")
    _validate_metrics(baseline)
    _validate_metrics(whatif)
    delta = {}
    for key in baseline:
        if key == "bottlenecks":
            continue
        delta[key] = _round(float(whatif[key]) - float(baseline[key]))
    delta["bottleneck_shift"] = (whatif.get("bottlenecks") or [{}])[0].get("resource", "")
    return {
        "metrics": whatif, "baseline_metrics": baseline, "delta": delta,
        "assumptions": assumptions, "warnings": sorted(set(warnings)),
        "baseline_config": baseline_cfg, "whatif_config": whatif_cfg,
    }


__all__ = ["METRIC_KEYS", "simulate", "validate_metrics"]
