"""故障熔断：信号评估、单调降级、半开单探测与受控恢复。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from uuid import UUID

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from apps.kernel import facade as kernel
from dawn_his.exceptions import DomainError

from ..dto import jsonable
from ..models import (
    AICircuitState, AIInvocationLog, AIPluginSlot, CIRCUIT_STATES, CircuitTransition,
    GuardrailEvent, GuardrailRule, MODE_ORDINAL, SIGNAL_TYPES, SLOT_MODES,
)
from . import model_adapter
from .common import actor_info, audit, error, now_utc, require_permission

DEFAULT_THRESHOLDS = {
    "failure_threshold": 3, "window_seconds": 300, "cooldown_seconds": 60,
    "max_cooldown_seconds": 3600, "recovery_probes": 2,
}
SYSTEM_ACTOR = {
    "id": UUID(int=0), "id_str": "00000000-0000-0000-0000-000000000000",
    "role": "system", "name": "system", "username": "system", "department_id": "",
}


def lower_mode(mode: str) -> str:
    idx = MODE_ORDINAL.get(str(mode), 0)
    values = list(SLOT_MODES)
    return values[max(0, idx - 1)]


def min_mode(*modes: str) -> str:
    valid = [str(m) for m in modes if str(m) in MODE_ORDINAL]
    if not valid:
        return "RULE_ONLY"
    return min(valid, key=lambda item: MODE_ORDINAL[item])


def _thresholds(slot_key: str) -> dict:
    from ..models import GuardrailConfig
    config = GuardrailConfig.objects.filter(scope__in=(slot_key, "default")).order_by("-config_version").first()
    values = dict(DEFAULT_THRESHOLDS)
    if config and isinstance(config.thresholds, dict):
        for key in values:
            if key in config.thresholds:
                try:
                    values[key] = int(config.thresholds[key])
                except (TypeError, ValueError):
                    pass
    return values


def _slot(slot_key: str) -> AIPluginSlot:
    slot = AIPluginSlot.objects.filter(slot_key=slot_key, enabled=True).order_by("-slot_version").first()
    if slot is None:
        slot = AIPluginSlot.objects.filter(slot_key=slot_key).order_by("-slot_version").first()
    if slot is None:
        error("AI_SLOT_NOT_FOUND", "AI 插槽不存在", 404)
    return slot


def _state_for(slot: AIPluginSlot) -> AICircuitState:
    state = AICircuitState.objects.filter(pk=slot.slot_key).first()
    if state is not None:
        return state
    try:
        with transaction.atomic():
            state, _created = AICircuitState.objects.get_or_create(
                slot_key=slot.slot_key,
                defaults={"degraded_mode": slot.mode, "state": "CLOSED", "version": 0},
            )
            return state
    except IntegrityError:
        return AICircuitState.objects.get(pk=slot.slot_key)


def _next_transition_seq(slot_key: str) -> int:
    last = CircuitTransition.objects.filter(slot_key=slot_key).order_by("-transition_seq").first()
    return int(last.transition_seq) + 1 if last else 1


def _append_transition(slot_key: str, from_state: str, to_state: str, from_mode: str,
                       to_mode: str, signal_type: str, reason: str, actor_id=None) -> CircuitTransition:
    for attempt in range(3):
        seq = _next_transition_seq(slot_key)
        try:
            return CircuitTransition.objects.create(
                slot_key=slot_key, transition_seq=seq, from_state=from_state,
                to_state=to_state, from_mode=from_mode, to_mode=to_mode,
                signal_type=signal_type[:24], reason=reason, actor_id=actor_id,
            )
        except IntegrityError:
            if attempt == 2:
                raise
    raise RuntimeError("unreachable")


def _safe_actor(actor: Any) -> dict:
    if actor is None:
        return dict(SYSTEM_ACTOR)
    try:
        return actor_info(actor)
    except DomainError:
        return dict(SYSTEM_ACTOR)


def snapshot(slot_key: str) -> dict:
    slot = _slot(slot_key)
    state = _state_for(slot)
    return {
        "slot_key": slot_key, "state": state.state,
        "degraded_mode": state.degraded_mode,
        "failure_count": int(state.failure_count),
        "success_count": int(state.success_count),
        "opened_at": state.opened_at.isoformat() if state.opened_at else None,
        "next_probe_at": state.next_probe_at.isoformat() if state.next_probe_at else None,
        "probe_inflight": bool(state.probe_inflight),
        "version": int(state.version),
    }


def circuit_state(slot_key: str) -> AICircuitState:
    return _state_for(_slot(slot_key))


def record_signal(slot_key: str, signal_type: str, *, actor=None, reason: str = "",
                  immediate: bool = False, value: Any = None) -> dict:
    signal = str(signal_type or "").upper()
    if signal not in SIGNAL_TYPES:
        error("INVALID_SIGNAL_422", "未知熔断信号", 422)
    slot = _slot(slot_key)
    thresholds = _thresholds(slot_key)
    now = now_utc()
    immediate = bool(immediate or signal == "PRIVACY")
    with transaction.atomic():
        state = AICircuitState.objects.select_for_update().filter(pk=slot_key).first()
        if state is None:
            state = _state_for(slot)
            state = AICircuitState.objects.select_for_update().get(pk=slot_key)
        from_mode = slot.mode if state.state == "CLOSED" else state.degraded_mode
        window = timedelta(seconds=max(1, thresholds["window_seconds"]))
        cooldown = timedelta(seconds=max(1, thresholds["cooldown_seconds"]))
        max_cd = timedelta(seconds=max(1, thresholds["max_cooldown_seconds"]))
        transitioned = False
        if state.state == "CLOSED":
            if state.window_started_at is None or now - state.window_started_at > window:
                state.window_started_at = now
                state.failure_count = 0
            state.failure_count = int(state.failure_count) + 1
            if immediate or state.failure_count >= max(1, thresholds["failure_threshold"]):
                to_mode = lower_mode(slot.mode) if from_mode == slot.mode else lower_mode(from_mode)
                state.state = "OPEN"
                state.degraded_mode = to_mode
                state.opened_at = now
                state.next_probe_at = now + cooldown
                state.probe_inflight = False
                state.half_open_probe_at = None
                state.success_count = 0
                transitioned = True
        elif state.state == "OPEN":
            state.failure_count = int(state.failure_count) + 1
            to_mode = lower_mode(state.degraded_mode)
            if to_mode != state.degraded_mode:
                state.degraded_mode = to_mode
                transitioned = True
            if immediate:
                state.opened_at = now
                state.next_probe_at = now + min(cooldown * 2, max_cd)
        else:  # HALF_OPEN
            state.failure_count = int(state.failure_count) + 1
            state.state = "OPEN"
            state.probe_inflight = False
            state.opened_at = now
            state.next_probe_at = now + min(cooldown * 2, max_cd)
            state.success_count = 0
            transitioned = True
        state.version = int(state.version) + 1
        state.updated_at = now
        state.save()
        if transitioned:
            _append_transition(
                slot_key, "CLOSED" if from_mode == slot.mode and state.failure_count == 1
                and immediate and state.state == "OPEN" and from_mode == slot.mode else
                ("HALF_OPEN" if from_mode != slot.mode and state.success_count == 0
                 and state.state == "OPEN" and state.opened_at == now and
                 state.failure_count > max(1, thresholds["failure_threshold"]) else
                 "CLOSED" if state.failure_count == 1 else
                 "HALF_OPEN" if state.failure_count > 0 and state.opened_at is not None and
                 state.failure_count > 1 else "CLOSED"),
                state.state, from_mode, state.degraded_mode, signal,
                reason or f"SIGNAL:{signal}", actor_info(actor)["id"] if actor else None,
            )
    return snapshot(slot_key)


def evaluate_signal(slot_key: str, signal_type: str, **kwargs: Any) -> dict:
    return record_signal(slot_key, signal_type, **kwargs)


def _transition_open(slot_key: str, slot: AIPluginSlot, state: AICircuitState, *,
                     from_state: str, from_mode: str, to_mode: str, signal_type: str,
                     reason: str, actor_id=None) -> None:
    state.state = "OPEN"
    state.degraded_mode = to_mode
    _append_transition(slot_key, from_state, "OPEN", from_mode, to_mode, signal_type,
                       reason, actor_id)


def attempt_probe(slot_key: str, *, actor=None) -> dict:
    slot = _slot(slot_key)
    now = now_utc()
    with transaction.atomic():
        state = AICircuitState.objects.select_for_update().filter(pk=slot_key).first()
        if state is None:
            state = _state_for(slot)
            state = AICircuitState.objects.select_for_update().get(pk=slot_key)
        if state.state == "CLOSED":
            return {"probe": False, "state": "CLOSED", "degraded_mode": state.degraded_mode,
                    "version": int(state.version)}
        if state.state == "OPEN":
            if state.next_probe_at is not None and now < state.next_probe_at:
                error("CIRCUIT_OPEN", "熔断打开且处于冷却窗口", 503,
                      {"state": "OPEN", "degraded_mode": state.degraded_mode,
                       "next_probe_at": state.next_probe_at.isoformat()})
            from_mode = state.degraded_mode
            updated = AICircuitState.objects.filter(
                pk=slot_key, state="OPEN", version=state.version
            ).update(
                state="HALF_OPEN", probe_inflight=True, half_open_probe_at=now,
                version=state.version + 1, updated_at=now,
            )
            if updated != 1:
                error("CIRCUIT_PROBE_BUSY", "半开探测已被其他请求占用", 429)
            _append_transition(slot_key, "OPEN", "HALF_OPEN", from_mode, from_mode,
                               "PROBE", "cooldown_elapsed_single_probe",
                               actor_info(actor)["id"] if actor else None)
            return {"probe": True, "state": "HALF_OPEN", "degraded_mode": from_mode,
                    "version": int(state.version) + 1}
        if state.probe_inflight:
            error("CIRCUIT_PROBE_BUSY", "半开已有探测在途", 429)
        from_mode = state.degraded_mode
        updated = AICircuitState.objects.filter(
            pk=slot_key, state="HALF_OPEN", probe_inflight=False, version=state.version
        ).update(
            probe_inflight=True, half_open_probe_at=now, version=state.version + 1,
            updated_at=now,
        )
        if updated != 1:
            error("CIRCUIT_PROBE_BUSY", "半开已有探测在途", 429)
        return {"probe": True, "state": "HALF_OPEN", "degraded_mode": from_mode,
                "version": int(state.version) + 1}


def complete_probe(slot_key: str, ok: bool, *, reason: str = "", actor=None) -> dict:
    slot = _slot(slot_key)
    now = now_utc()
    thresholds = _thresholds(slot_key)
    with transaction.atomic():
        state = AICircuitState.objects.select_for_update().filter(pk=slot_key).first()
        if state is None or state.state != "HALF_OPEN" or not state.probe_inflight:
            error("CIRCUIT_PROBE_BUSY", "无在途探测可完成", 409)
        from_mode = state.degraded_mode
        if ok:
            state.success_count = int(state.success_count) + 1
            state.probe_inflight = False
            state.half_open_probe_at = now
            state.version = int(state.version) + 1
            state.updated_at = now
            state.save()
        else:
            state.state = "OPEN"
            state.probe_inflight = False
            state.success_count = 0
            state.failure_count = int(state.failure_count) + 1
            state.opened_at = now
            cooldown = min(
                timedelta(seconds=thresholds["cooldown_seconds"])
                * (2 ** min(int(state.failure_count), 6)),
                timedelta(seconds=thresholds["max_cooldown_seconds"]),
            )
            state.next_probe_at = now + cooldown
            state.version = int(state.version) + 1
            state.updated_at = now
            state.save()
            _append_transition(slot_key, "HALF_OPEN", "OPEN", from_mode, from_mode,
                               "PROBE_FAILED", reason or "probe_failed",
                               actor_info(actor)["id"] if actor else None)
    return snapshot(slot_key)


def run_probe(slot_key: str, *, actor=None, payload: dict | None = None,
              adapter=None) -> dict:
    probe = attempt_probe(slot_key, actor=actor)
    if not probe.get("probe"):
        return {**probe, "ok": True, "rule_codes": []}
    slot = _slot(slot_key)
    probe_payload = dict(payload) if isinstance(payload, dict) else {"task": "health_probe"}
    from .guardrails import post_check, pre_check
    pre = pre_check(slot, actor, probe_payload, None, purpose="HEALTH_PROBE", record=True)
    codes = list(pre.get("rule_codes") or [])
    if not pre.get("ok"):
        snapshot = complete_probe(slot_key, False, reason="probe_pre_check_failed", actor=actor)
        return {**snapshot, "probe": True, "ok": False, "rule_codes": codes}
    redacted = pre.get("redacted_payload")
    if not isinstance(redacted, dict):
        redacted = probe_payload
    try:
        structured = model_adapter.call_model(
            slot, redacted, adapter=adapter, timeout_ms=slot.timeout_ms,
        )
    except model_adapter.ModelCallError as exc:
        snapshot = complete_probe(slot_key, False, reason=exc.code, actor=actor)
        return {**snapshot, "probe": True, "ok": False, "rule_codes": codes + [exc.code]}
    post = post_check(slot, structured, redacted, None, record=True)
    codes.extend(post.get("rule_codes") or [])
    ok = bool(post.get("ok"))
    snapshot = complete_probe(
        slot_key, ok, reason="probe_ok" if ok else "probe_post_check_failed", actor=actor,
    )
    return {**snapshot, "probe": True, "ok": ok, "rule_codes": list(dict.fromkeys(codes))}


def recover(slot_key: str, actor, *, approved: bool = False, expected_version: int | None = None,
            approval_token: str = "") -> dict:
    info = require_permission(actor, "ai.circuit.recover")
    slot = _slot(slot_key)
    thresholds = _thresholds(slot_key)
    now = now_utc()
    with transaction.atomic():
        state = AICircuitState.objects.select_for_update().filter(pk=slot_key).first()
        if state is None or state.state != "HALF_OPEN":
            error("CIRCUIT_RECOVERY_DENIED", "仅半开状态可申请恢复", 409)
        if expected_version is not None and int(expected_version) != int(state.version):
            error("CIRCUIT_RECOVERY_DENIED", "熔断状态版本已变化", 409)
        if state.probe_inflight:
            error("CIRCUIT_PROBE_BUSY", "半开探测仍在途", 429)
        if int(state.success_count) < max(1, thresholds["recovery_probes"]):
            error("CIRCUIT_RECOVERY_DENIED", "连续健康探测窗口未满足", 409,
                  {"success_count": int(state.success_count),
                   "required": thresholds["recovery_probes"]})
        if not approved and not str(approval_token or "").strip():
            error("CIRCUIT_RECOVERY_DENIED", "缺少恢复审批", 409)
        since = state.opened_at or state.window_started_at
        if since:
            events = GuardrailEvent.objects.filter(created_at__gte=since).filter(
                Q(slot_key=slot_key)
                | Q(slot_key__isnull=True, invocation_id__in=AIInvocationLog.objects.filter(
                    slot_key=slot_key).values("id"))
            )
        else:
            events = GuardrailEvent.objects.none()
        for event in events:
            if "GR_PRIVACY_HIT" in (event.rule_codes or []) or event.result == "ERROR":
                error("CIRCUIT_RECOVERY_DENIED", "存在硬红线事件，禁止恢复", 409,
                      {"rule_key": event.rule_key})
        from_mode = state.degraded_mode
        updated = AICircuitState.objects.filter(
            pk=slot_key, state="HALF_OPEN", version=state.version
        ).update(
            state="CLOSED", degraded_mode=slot.mode, failure_count=0, success_count=0,
            opened_at=None, next_probe_at=None, half_open_probe_at=None,
            probe_inflight=False, version=state.version + 1, updated_at=now,
        )
        if updated != 1:
            error("CIRCUIT_RECOVERY_DENIED", "并发恢复冲突，以数据库版本为准", 409)
        _append_transition(slot_key, "HALF_OPEN", "CLOSED", from_mode, slot.mode,
                           "RECOVERY", "approved_recovery", info["id"])
        audit(info, "AICircuitRecovered", resource_type="ai_circuit",
              resource_id=slot_key,
              detail={"slot_key": slot_key, "from_mode": from_mode, "to_mode": slot.mode,
                      "version": int(state.version) + 1})
    return snapshot(slot_key)


def effective_mode(slot: AIPluginSlot, state: AICircuitState | None) -> str:
    if state is None or state.state == "CLOSED":
        return slot.mode
    return min_mode(slot.mode, state.degraded_mode)


__all__ = [
    "DEFAULT_THRESHOLDS", "attempt_probe", "circuit_state", "complete_probe",
    "effective_mode", "evaluate_signal", "lower_mode", "min_mode", "recover",
    "record_signal", "run_probe", "snapshot",
]
