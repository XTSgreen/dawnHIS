"""温启动 What-If 仿真编排：参数校验、快照摘要、幂等、租约与租户隔离。"""

from __future__ import annotations

import math
import time
from decimal import Decimal
from uuid import UUID, uuid4

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.patient_resource import facade as pr
from dawn_his.exceptions import DomainError

from ..dto import canonical_json, jsonable, sha256_digest
from ..models import (
    SCENARIO_TYPES, SimulationRun, SimulationScenario, SimulationSnapshotRef,
)
from .common import (
    actor_info, audit, error, now_utc, parse_int, require_permission, tenant_id_for,
    text_value,
)
from .simpy_engine import simulate, validate_metrics
from .schema import ID_CARD_RE, PHONE_RE

CAPACITY_KEYS = {
    "beds", "total_beds", "servers", "windows", "counters", "doctors",
    "clinics", "rooms", "capacity", "extra_beds", "extra_servers",
    "extra_clinics", "extra_rooms", "extra_windows", "extra_counters",
    "capacity_delta", "extra_capacity", "max_queue", "queue_capacity",
    "appointment_slots", "base_capacity", "occupied_beds", "initial_occupied",
    "staff", "nurses", "shift_count",
}
POSITIVE_KEYS = {
    "service_time_min", "los_min", "length_of_stay_min", "slot_minutes",
    "service_capacity",
}
NONNEG_NUM_KEYS = {
    "arrival_rate", "arrivals_per_hour", "max_wait_min", "overtime_limit_min",
    "clean_time_min", "turnover_min", "timeout_min",
}
RATIO_KEYS = {
    "demand_multiplier", "service_multiplier", "discharge_probability",
    "no_show_rate", "overbook_ratio", "priority_ratio", "triage_priority_ratio",
    "walk_in_ratio",
}
ALLOWED_PARAM_KEYS = CAPACITY_KEYS | POSITIVE_KEYS | NONNEG_NUM_KEYS | RATIO_KEYS | {
    "include_baseline", "strategy", "notes", "bed_type", "open_hours",
    "shift_minutes", "service_mode", "triage", "priority_rule",
}
BANNED_KEYS = {
    "patient_id", "patient_name", "patient", "name", "id_card", "id_number",
    "national_id", "identity_no", "passport", "passport_no", "phone", "mobile",
    "address", "home_address", "mrn", "ssn", "email", "contact", "encounter_id",
    "birth_date", "sex", "gender", "身份证", "手机号", "住址", "姓名",
}


def _scan_params(value, path: str = "params") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            lowered = str(key).strip().lower()
            if lowered in BANNED_KEYS or "patient" in lowered or "mrn" in lowered:
                error("SIM_PARAM_INVALID", f"参数禁止夹带患者身份字段: {path}.{key}", 422)
            if lowered not in ALLOWED_PARAM_KEYS:
                error("SIM_PARAM_INVALID", f"参数包含未声明字段: {path}.{key}", 422)
            _scan_params(item, f"{path}.{key}")
        return
    if isinstance(value, (list, tuple)):
        if len(value) > 200:
            error("SIM_PARAM_INVALID", "参数数组过长", 422)
        for idx, item in enumerate(value):
            _scan_params(item, f"{path}[{idx}]")
        return
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, float) and not math.isfinite(value):
        error("SIM_PARAM_INVALID", f"参数必须为有限数值: {path}", 422)
    if isinstance(value, str) and (ID_CARD_RE.search(value) or PHONE_RE.search(value)):
        error("SIM_PARAM_INVALID", f"参数禁止夹带患者身份信息: {path}", 422)


def validate_sim_params(scenario_type: str, params: object, seed, horizon_min) -> tuple[dict, int, int]:
    stype = str(scenario_type or "").upper()
    if stype not in SCENARIO_TYPES:
        error("SIM_PARAM_INVALID", "scenario_type 必须为 BED/SCHEDULE/QUEUE", 422)
    if not isinstance(params, dict):
        error("SIM_PARAM_INVALID", "params 必须为 JSON object", 422)
    _scan_params(params)
    for key, value in params.items():
        lowered = str(key).lower()
        if lowered in CAPACITY_KEYS:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                error("SIM_PARAM_INVALID", f"容量参数 {key} 必须为数值", 422)
            if not math.isfinite(float(value)) or float(value) < 0 or float(value) != int(value):
                error("SIM_PARAM_INVALID", f"容量参数 {key} 必须为非负整数", 422)
        elif lowered in POSITIVE_KEYS:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                error("SIM_PARAM_INVALID", f"参数 {key} 必须为数值", 422)
            if not math.isfinite(float(value)) or float(value) <= 0:
                error("SIM_PARAM_INVALID", f"参数 {key} 必须为正有限数", 422)
        elif lowered in NONNEG_NUM_KEYS:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                error("SIM_PARAM_INVALID", f"参数 {key} 必须为数值", 422)
            if not math.isfinite(float(value)) or float(value) < 0:
                error("SIM_PARAM_INVALID", f"参数 {key} 必须为非负有限数", 422)
        elif lowered in RATIO_KEYS:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                error("SIM_PARAM_INVALID", f"参数 {key} 必须为数值", 422)
            if lowered in {"demand_multiplier", "service_multiplier"}:
                if not math.isfinite(float(value)) or float(value) <= 0:
                    error("SIM_PARAM_INVALID", f"参数 {key} 必须为正有限数", 422)
            elif not math.isfinite(float(value)) or float(value) < 0 or float(value) > 1:
                error("SIM_PARAM_INVALID", f"比例参数 {key} 必须在 0..1", 422)
    validated_params = jsonable(params)
    seed_value = parse_int(seed, field="seed", code="SIM_PARAM_INVALID", minimum=0,
                           maximum=9223372036854775807)
    horizon = parse_int(horizon_min, field="horizon_min", code="SIM_PARAM_INVALID",
                        minimum=1, maximum=43200)
    return validated_params, seed_value, horizon


def _run_dto(run: SimulationRun, *, replayed: bool = False) -> dict:
    scenario = run.scenario
    return {
        "id": str(run.pk), "simulation_id": str(run.pk), "run_id": str(run.pk),
        "scenario_id": str(scenario.pk), "status": run.status,
        "attempt": int(run.attempt), "version": int(run.version),
        "scenario_type": scenario.scenario_type, "seed": int(scenario.seed),
        "horizon_min": int(scenario.horizon_min), "params": jsonable(scenario.params),
        "snapshot_digest": scenario.snapshot_digest,
        "baseline_snapshot_digest": scenario.baseline_snapshot_digest or scenario.snapshot_digest,
        "label": scenario.label, "purpose": scenario.purpose,
        "metrics": jsonable(run.metrics) if run.metrics is not None else None,
        "baseline_metrics": jsonable(run.baseline_metrics) if run.baseline_metrics is not None else None,
        "delta": jsonable(run.delta) if run.delta is not None else None,
        "result_digest": run.result_digest or None,
        "assumptions": list(run.assumptions or []),
        "warnings": list(run.warnings or []),
        "error_code": run.error_code or None, "error_detail": run.error_detail or None,
        "lease_id": str(run.lease_id) if run.lease_id else None,
        "created_at": run.created_at.isoformat(),
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "decision_reference_only": True, "replayed": bool(replayed),
    }


def _fresh_snapshot(tenant_id: UUID, horizon_min: int) -> dict:
    try:
        snap = pr.snapshot_for_sim(tenant_id=str(tenant_id), horizon_min=horizon_min)
    except DomainError as exc:
        raise DomainError("SIM_DEPENDENCY_UNAVAILABLE", "只读快照来源不可用", 503) from exc
    except Exception as exc:
        raise DomainError("SIM_DEPENDENCY_UNAVAILABLE", "只读快照来源不可用", 503) from exc
    if not isinstance(snap, dict) or not snap.get("digest"):
        raise DomainError("SIM_DEPENDENCY_UNAVAILABLE", "快照缺少摘要", 503)
    return snap


def submit_simulation(actor=None, command: dict | None = None, **kwargs) -> dict:
    if isinstance(actor, dict) and "scenario_type" in actor and "role" not in actor:
        command = dict(actor)
        actor = kwargs.pop("actor", None)
    data = dict(command or {})
    data.update(kwargs)
    info = require_permission(actor, "twin.simulate")
    scenario_type = str(data.get("scenario_type") or "").upper()
    params, seed, horizon = validate_sim_params(
        scenario_type, data.get("params"), data.get("seed"), data.get("horizon_min"),
    )
    snapshot_digest = text_value(data.get("snapshot_digest"), field="snapshot_digest",
                                  max_length=64, code="SIM_PARAM_INVALID")
    if len(snapshot_digest) != 64:
        error("SIM_PARAM_INVALID", "snapshot_digest 必须为 64 位 SHA-256", 422)
    baseline_digest = str(data.get("baseline_snapshot_digest") or snapshot_digest)
    if len(baseline_digest) != 64:
        error("SIM_PARAM_INVALID", "baseline_snapshot_digest 非法", 422)
    idem = text_value(data.get("idempotency_key") or data.get("idempotency"),
                      field="idempotency_key", max_length=160, code="SIM_PARAM_INVALID")
    purpose = str(data.get("purpose") or "")[:64]
    label = str(data.get("label") or "")[:128]
    tenant = tenant_id_for(info)
    snap = _fresh_snapshot(tenant, horizon)
    if snapshot_digest != snap["digest"] or baseline_digest != snap["digest"]:
        error("SIM_SNAPSHOT_STALE", "快照摘要与当前只读快照不一致", 409,
              {"current_digest": snap["digest"]})
    digest = sha256_digest({
        "tenant_id": str(tenant), "scenario_type": scenario_type, "params": params,
        "seed": seed, "horizon_min": horizon, "snapshot_digest": snapshot_digest,
        "baseline_snapshot_digest": baseline_digest, "purpose": purpose, "label": label,
    }, purpose="sim_request")
    existing = SimulationScenario.objects.filter(tenant_id=tenant, idempotency_key=idem).first()
    if existing is not None:
        if existing.request_digest != digest:
            error("SIM_IDEMPOTENCY_CONFLICT", "同幂等键仿真请求摘要冲突", 409)
        run = existing.runs.order_by("-attempt", "-created_at").first()
        if run is not None:
            return _run_dto(run, replayed=True)
    try:
        with transaction.atomic():
            scenario = SimulationScenario.objects.create(
                scenario_type=scenario_type, params=params, schema_version=1, seed=seed,
                horizon_min=horizon, snapshot_digest=snapshot_digest,
                baseline_snapshot_digest=baseline_digest, label=label, purpose=purpose,
                created_by=info["id"], tenant_id=tenant, idempotency_key=idem,
                request_digest=digest, version=1,
            )
            run = SimulationRun.objects.create(
                scenario=scenario, status="QUEUED", attempt=1, version=1,
            )
            SimulationSnapshotRef.objects.create(
                run=run, source="resource", schema_version=int(snap.get("schema_version") or 1),
                digest=snap["digest"], source_version=int(snap.get("source_version") or 0),
                captured_at=now_utc(),
            )
            audit(info, "SubmitSimulation", resource_type="simulation_run", resource_id=run.pk,
                  detail={"scenario_id": str(scenario.pk), "scenario_type": scenario_type,
                          "seed": seed, "horizon_min": horizon,
                          "snapshot_digest": snapshot_digest})
    except IntegrityError:
        existing = SimulationScenario.objects.filter(tenant_id=tenant, idempotency_key=idem).first()
        if existing is None:
            raise
        if existing.request_digest != digest:
            error("SIM_IDEMPOTENCY_CONFLICT", "同幂等键仿真请求摘要冲突", 409)
        run = existing.runs.order_by("-attempt", "-created_at").first()
        return _run_dto(run, replayed=True)
    out = _run_dto(run)
    out["status"] = "QUEUED"
    return out


def _find_run(tenant_id: UUID, simulation_id) -> SimulationRun:
    try:
        sid = simulation_id if isinstance(simulation_id, UUID) else UUID(str(simulation_id))
    except (TypeError, ValueError) as exc:
        error("SIM_SCENARIO_NOT_FOUND", "仿真不存在或不可见", 404)
        raise exc
    run = SimulationRun.objects.filter(pk=sid, scenario__tenant_id=tenant_id).first()
    if run is None:
        scenario = SimulationScenario.objects.filter(pk=sid, tenant_id=tenant_id).first()
        if scenario is not None:
            run = scenario.runs.order_by("-attempt", "-created_at").first()
    if run is None:
        error("SIM_SCENARIO_NOT_FOUND", "仿真不存在或不可见", 404)
    return run


def run_simulation(run_id, *, actor=None, worker_id: str = "worker-simpy",
                   lease_id=None, timeout_seconds: float | None = None) -> dict:
    if actor is not None:
        info = require_permission(actor, "twin.simulate")
    else:
        info = None
    tenant = tenant_id_for(info) if info is not None else None
    try:
        rid = run_id if isinstance(run_id, UUID) else UUID(str(run_id))
    except (TypeError, ValueError) as exc:
        error("SIM_SCENARIO_NOT_FOUND", "仿真运行不存在", 404)
        raise exc
    lease = lease_id if isinstance(lease_id, UUID) else (UUID(str(lease_id)) if lease_id else uuid4())
    now = now_utc()
    with transaction.atomic():
        query = SimulationRun.objects.select_for_update().filter(pk=rid)
        if tenant is not None:
            query = query.filter(scenario__tenant_id=tenant)
        run = query.first()
        if run is None:
            error("SIM_SCENARIO_NOT_FOUND", "仿真运行不存在", 404)
        if run.status in {"SUCCEEDED", "FAILED", "CANCELED"}:
            return _run_dto(run)
        if run.status != "QUEUED":
            error("SIM_LEASE_LOST", "运行已被其他作业领取", 409)
        updated = SimulationRun.objects.filter(
            pk=rid, status="QUEUED", version=run.version
        ).update(
            status="RUNNING", lease_id=lease, worker_id=str(worker_id or "worker")[:96],
            started_at=now, heartbeat_at=now, error_code="", error_detail="",
            version=run.version + 1,
        )
        if updated != 1:
            error("SIM_LEASE_LOST", "运行租约领取失败", 409)
        run.refresh_from_db()
    scenario = run.scenario
    started_wall = time.perf_counter()
    try:
        snap = _fresh_snapshot(scenario.tenant_id, int(scenario.horizon_min))
        if snap["digest"] != scenario.snapshot_digest or (
            scenario.baseline_snapshot_digest and snap["digest"] != scenario.baseline_snapshot_digest
        ):
            raise DomainError("SIM_SNAPSHOT_STALE", "仿真快照已过期", 409)
        if timeout_seconds is not None and float(timeout_seconds) <= 0:
            raise DomainError("SIM_TIMEOUT", "仿真超过硬时限", 504)
        outcome = simulate(
            scenario.scenario_type, scenario.params or {}, snap,
            seed=int(scenario.seed), horizon_min=int(scenario.horizon_min),
        )
        if timeout_seconds is not None and (time.perf_counter() - started_wall) > float(timeout_seconds):
            raise DomainError("SIM_TIMEOUT", "仿真超过硬时限", 504)
        metrics, baseline_metrics, delta = outcome["metrics"], outcome["baseline_metrics"], outcome["delta"]
        validate_metrics(metrics)
        validate_metrics(baseline_metrics)
        result_digest = sha256_digest({
            "scenario_id": str(scenario.pk), "scenario_type": scenario.scenario_type,
            "params": scenario.params, "seed": int(scenario.seed),
            "horizon_min": int(scenario.horizon_min),
            "snapshot_digest": scenario.snapshot_digest,
            "metrics": metrics, "baseline_metrics": baseline_metrics, "delta": delta,
        }, purpose="sim_result")
    except DomainError as exc:
        with transaction.atomic():
            current = SimulationRun.objects.select_for_update().filter(pk=rid).first()
            if current and current.lease_id == lease and current.status == "RUNNING":
                current.status = "FAILED"
                current.error_code = exc.code
                current.error_detail = exc.message[:500]
                current.finished_at = now_utc()
                current.heartbeat_at = current.finished_at
                current.version = int(current.version) + 1
                current.save()
        raise
    except Exception as exc:
        with transaction.atomic():
            current = SimulationRun.objects.select_for_update().filter(pk=rid).first()
            if current and current.lease_id == lease and current.status == "RUNNING":
                current.status = "FAILED"
                current.error_code = "SIM_RESULT_INVALID"
                current.error_detail = str(exc)[:500]
                current.finished_at = now_utc()
                current.heartbeat_at = current.finished_at
                current.version = int(current.version) + 1
                current.save()
        error("SIM_RESULT_INVALID", "仿真指标非法或运行失败", 500)
    finished = now_utc()
    with transaction.atomic():
        current = SimulationRun.objects.select_for_update().filter(pk=rid).first()
        if current is None or current.status != "RUNNING" or current.lease_id != lease:
            error("SIM_LEASE_LOST", "租约已丢失，拒绝写回结果", 409)
        updated = SimulationRun.objects.filter(
            pk=rid, status="RUNNING", lease_id=lease, version=current.version,
        ).update(
            status="SUCCEEDED", metrics=jsonable(metrics),
            baseline_metrics=jsonable(baseline_metrics), delta=jsonable(delta),
            result_digest=result_digest, assumptions=list(outcome.get("assumptions") or []),
            warnings=list(outcome.get("warnings") or []), finished_at=finished,
            heartbeat_at=finished, version=current.version + 1,
        )
        if updated != 1:
            error("SIM_LEASE_LOST", "租约已丢失，拒绝写回结果", 409)
        if info is not None:
            audit(info, "RunSimulation", resource_type="simulation_run", resource_id=rid,
                  detail={"scenario_id": str(scenario.pk), "status": "SUCCEEDED",
                          "result_digest": result_digest})
    return get_simulation(actor, rid) if actor is not None else _run_dto(
        SimulationRun.objects.get(pk=rid)
    )


def get_simulation(actor, simulation_id) -> dict:
    info = require_permission(actor, "twin.read")
    run = _find_run(tenant_id_for(info), simulation_id)
    return _run_dto(run)


def list_simulations(actor, limit: int = 50) -> dict:
    info = require_permission(actor, "twin.read")
    tenant = tenant_id_for(info)
    runs = SimulationRun.objects.filter(scenario__tenant_id=tenant).order_by("-created_at")[:max(1, min(int(limit or 50), 200))]
    rows = [_run_dto(run) for run in runs]
    return {"count": len(rows), "simulations": rows}


def cancel_simulation(actor, simulation_id) -> dict:
    info = require_permission(actor, "twin.manage")
    tenant = tenant_id_for(info)
    run = _find_run(tenant, simulation_id)
    with transaction.atomic():
        current = SimulationRun.objects.select_for_update().filter(pk=run.pk).first()
        if current.status == "QUEUED":
            updated = SimulationRun.objects.filter(
                pk=current.pk, status="QUEUED", version=current.version
            ).update(status="CANCELED", version=current.version + 1)
            if updated != 1:
                error("SIM_CANCEL_DENIED", "仿真状态已变化", 409)
        elif current.status == "CANCELED":
            pass
        else:
            error("SIM_CANCEL_DENIED", "仅排队中仿真可取消", 409,
                  {"status": current.status})
        audit(info, "CancelSimulation", resource_type="simulation_run", resource_id=current.pk,
              detail={"scenario_id": str(current.scenario_id), "status": "CANCELED"})
    return get_simulation(actor, run.pk)


def snapshot_meta(actor, horizon_min: int = 60) -> dict:
    info = require_permission(actor, "twin.read")
    return _fresh_snapshot(tenant_id_for(info), max(1, int(horizon_min or 60)))


__all__ = [
    "cancel_simulation", "get_simulation", "list_simulations", "run_simulation",
    "snapshot_meta", "submit_simulation", "validate_sim_params",
]
