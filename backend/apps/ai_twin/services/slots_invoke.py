"""AI 插槽四档路由执行、幂等占位、事务外模型调用与熔断联动。"""

from __future__ import annotations

import time
from decimal import Decimal
from uuid import UUID

from django.db import IntegrityError, transaction

from dawn_his.exceptions import DomainError

from ..dto import GuardrailContextSnapshot, jsonable, sha256_digest
from ..models import (
    AIInvocationLog, AIPluginSlot, MODE_ORDINAL, SLOT_MODES, TERMINAL_STATUSES,
)
from . import circuit
from .common import (
    error, ms_elapsed, now_utc, require_permission, text_value,
)
from .guardrails import post_check, pre_check
from .model_adapter import ModelCallError, call_model
from .slots_common import (
    is_clinical_or_fund, result_from_log, rule_fallback_output, validate_auto_tags,
)


def _finalize(log_id: UUID, **fields) -> AIInvocationLog:
    with transaction.atomic():
        log = AIInvocationLog.objects.select_for_update().filter(pk=log_id).first()
        if log is None:
            error("AI_INVOCATION_NOT_FOUND", "调用日志不存在", 404)
        if log.status in TERMINAL_STATUSES:
            return log
        for key, value in fields.items():
            setattr(log, key, value)
        if log.status in TERMINAL_STATUSES and log.finished_at is None:
            log.finished_at = now_utc()
        log.version = int(log.version) + 1
        log.save()
        return log


def _degraded_result(slot_key: str, reason: str, slot_mode: str) -> dict:
    return {
        "status": "DEGRADED", "mode_used": "RULE_ONLY",
        "degraded_from": slot_mode if slot_mode != "RULE_ONLY" else "",
        "rule_codes": [reason] if reason != "CIRCUIT_OPEN" else ["CIRCUIT_OPEN"],
        "output": rule_fallback_output(slot_key, reason), "evidence": [],
        "confidence": Decimal("0"), "cost": Decimal("0"),
    }


def _replay_check(slot_key: str, slot_version: int, requested: str, purpose: str,
                  subject_ref: str, encounter_ref, payload: dict) -> str:
    return sha256_digest({
        "slot_key": slot_key, "slot_version": int(slot_version),
        "purpose": purpose, "subject_ref": subject_ref,
        "encounter_ref": str(encounter_ref or ""), "payload": payload,
        "requested_mode": requested,
    }, purpose="ai_request")


def invoke_slot(actor=None, command: dict | None = None, **kwargs) -> dict:
    if isinstance(actor, dict) and "slot_key" in actor and "role" not in actor:
        command = dict(actor)
        actor = kwargs.pop("actor", None)
    data = dict(command or {})
    data.update(kwargs)
    purpose = str(data.get("purpose") or "")
    info = require_permission(actor, "ai.invoke", {"purpose": purpose})
    slot_key = text_value(data.get("slot_key"), field="slot_key", max_length=96)
    payload = data.get("payload")
    if not isinstance(payload, dict):
        error("AI_INPUT_INVALID", "payload 必须为 JSON object", 422)
    idempotency_key = text_value(
        data.get("idempotency_key") or data.get("idempotency"),
        field="idempotency_key", max_length=160,
    )
    subject_ref = str(data.get("subject_ref") or "")
    encounter_ref = data.get("encounter_ref") or payload.get("encounter_id")
    requested_raw = data.get("requested_mode")
    requested_mode = str(requested_raw).upper() if requested_raw else None
    if requested_mode is not None and requested_mode not in SLOT_MODES:
        error("AI_MODE_DENIED", "请求模式非法", 403)
    slot_version = data.get("slot_version")
    adapter = data.get("adapter")
    context = data.get("context")
    qs = AIPluginSlot.objects.filter(slot_key=slot_key, enabled=True)
    if slot_version is not None:
        qs = qs.filter(slot_version=int(slot_version))
    slot = qs.order_by("-slot_version").first()
    if slot is None:
        error("AI_SLOT_NOT_FOUND", "AI 插槽未启用或不存在", 404)
    requested = requested_mode or slot.mode
    if MODE_ORDINAL[requested] > MODE_ORDINAL[slot.mode]:
        error("AI_MODE_DENIED", "请求模式高于插槽批准模式", 403,
              {"requested_mode": requested, "slot_mode": slot.mode})
    task_text = " ".join(str(x) for x in (
        slot_key, purpose, payload.get("task") or "", payload.get("action") or "",
        payload.get("order_action") or "",
    ))
    if requested == "AI_AUTO" or slot.mode == "AI_AUTO":
        validate_auto_tags(slot.whitelist_tags or [], slot_key, purpose)
        if is_clinical_or_fund(task_text, tags=slot.whitelist_tags or []):
            error("AI_MODE_DENIED", "AI_AUTO 禁止用于临床或资金任务", 403)
    digest = _replay_check(slot_key, slot.slot_version, requested, purpose,
                           subject_ref, encounter_ref, payload)
    existing = AIInvocationLog.objects.filter(idempotency_key=idempotency_key).first()
    if existing is not None:
        if existing.request_digest != digest:
            error("AI_IDEMPOTENCY_CONFLICT", "同幂等键请求摘要冲突", 409)
        return result_from_log(existing, replayed=True)
    try:
        with transaction.atomic():
            log = AIInvocationLog.objects.create(
                slot=slot, slot_key=slot.slot_key, slot_version=int(slot.slot_version),
                requester_id=info["id"], subject_ref=subject_ref[:128], purpose=purpose[:64],
                idempotency_key=idempotency_key, request_digest=digest,
                request_payload_redacted={}, guardrail_context={},
                mode_requested=requested, mode_used=requested, degraded_from="",
                status="PENDING", version=1,
            )
    except IntegrityError:
        existing = AIInvocationLog.objects.filter(idempotency_key=idempotency_key).first()
        if existing is None:
            raise
        if existing.request_digest != digest:
            error("AI_IDEMPOTENCY_CONFLICT", "同幂等键请求摘要冲突", 409)
        return result_from_log(existing, replayed=True)
    context_obj = GuardrailContextSnapshot.from_obj(context) if context is not None else None
    context_store = context_obj.to_dict() if isinstance(context_obj, GuardrailContextSnapshot) else {}
    pre = pre_check(slot, actor, payload, context_obj, purpose=purpose, subject_ref=subject_ref,
                    encounter_ref=encounter_ref, invocation_id=log.pk, record=True)
    redacted = pre.get("redacted_payload") or {}
    if pre.get("input_invalid"):
        _finalize(log.pk, status="REJECTED", mode_used="RULE_ONLY", rule_codes=pre["rule_codes"],
                  request_payload_redacted={}, guardrail_context=context_store,
                  finished_at=now_utc())
        circuit.record_signal(slot_key, "SCHEMA", reason="input_schema_invalid")
        error("AI_INPUT_INVALID", "输入不满足插槽 Schema", 422,
              {"rule_codes": pre["rule_codes"]})
    if not pre["ok"]:
        codes = pre["rule_codes"]
        _finalize(log.pk, status="REJECTED", mode_used="RULE_ONLY", rule_codes=codes,
                  request_payload_redacted=redacted, guardrail_context=context_store,
                  output={}, evidence=[], confidence=Decimal("0"), finished_at=now_utc())
        signal = "PRIVACY" if "GR_PRIVACY_HIT" in codes else "RULE_CONFLICT"
        circuit.record_signal(slot_key, signal, reason="pre_guardrail_blocked",
                              immediate=signal == "PRIVACY")
        if set(codes) <= {"GR_IDENTITY_DENIED", "GR_SCOPE_DENIED"}:
            error("AI_SCOPE_DENIED", "身份或数据范围越权", 403, {"rule_codes": codes})
        error("AI_GUARDRAIL_BLOCKED", "前置硬护栏阻断", 409, {"rule_codes": codes})

    state = circuit.circuit_state(slot_key)
    effective = min((slot.mode, requested, circuit.effective_mode(slot, state)),
                    key=lambda m: MODE_ORDINAL[m])
    is_probe = False
    if state.state in {"OPEN", "HALF_OPEN"}:
        if (state.state == "OPEN" and
                (state.next_probe_at is None or now_utc() < state.next_probe_at)):
            payload_result = _degraded_result(slot_key, "CIRCUIT_OPEN", slot.mode)
            _finalize(log.pk, status="DEGRADED", mode_used="RULE_ONLY",
                      degraded_from=payload_result["degraded_from"],
                      rule_codes=payload_result["rule_codes"],
                      request_payload_redacted=redacted, guardrail_context=context_store,
                      output=payload_result["output"], evidence=[], confidence=Decimal("0"),
                      finished_at=now_utc())
            return result_from_log(AIInvocationLog.objects.get(pk=log.pk))
        try:
            probe = circuit.attempt_probe(slot_key, actor=actor)
            is_probe = bool(probe.get("probe"))
        except DomainError as exc:
            if exc.code == "CIRCUIT_PROBE_BUSY":
                _finalize(log.pk, status="FAILED", mode_used="RULE_ONLY",
                          rule_codes=["CIRCUIT_PROBE_BUSY"], request_payload_redacted=redacted,
                          guardrail_context=context_store, finished_at=now_utc())
                raise
            payload_result = _degraded_result(slot_key, "CIRCUIT_OPEN", slot.mode)
            _finalize(log.pk, status="DEGRADED", mode_used="RULE_ONLY",
                      degraded_from=payload_result["degraded_from"],
                      rule_codes=payload_result["rule_codes"],
                      request_payload_redacted=redacted, guardrail_context=context_store,
                      output=payload_result["output"], evidence=[], confidence=Decimal("0"),
                      finished_at=now_utc())
            return result_from_log(AIInvocationLog.objects.get(pk=log.pk))
        state = circuit.circuit_state(slot_key)
        effective = min((slot.mode, requested, circuit.effective_mode(slot, state)),
                        key=lambda m: MODE_ORDINAL[m])
    can_call = is_probe or (slot.mode != "RULE_ONLY" and effective != "RULE_ONLY")
    if not can_call:
        _finalize(log.pk, status="SUCCEEDED", mode_used="RULE_ONLY", degraded_from="",
                  rule_codes=["RULE_ONLY"], request_payload_redacted=redacted,
                  guardrail_context=context_store, output=rule_fallback_output(slot_key),
                  evidence=[], confidence=Decimal("0"), finished_at=now_utc())
        return result_from_log(AIInvocationLog.objects.get(pk=log.pk))
    with transaction.atomic():
        AIInvocationLog.objects.filter(pk=log.pk, status="PENDING", version=1).update(
            status="RUNNING", mode_used=effective, request_payload_redacted=redacted,
            guardrail_context=context_store, version=2,
        )
    started = time.perf_counter()
    try:
        structured = call_model(slot, redacted, adapter=adapter, timeout_ms=slot.timeout_ms)
    except ModelCallError as exc:
        latency = ms_elapsed(started)
        if is_probe:
            circuit.complete_probe(slot_key, False, reason=exc.code)
        else:
            circuit.record_signal(slot_key, exc.signal, reason=exc.code)
        degraded = _degraded_result(slot_key, exc.code, slot.mode)
        _finalize(log.pk, status="DEGRADED", mode_used="RULE_ONLY",
                  degraded_from=degraded["degraded_from"],
                  rule_codes=[exc.code, "DEGRADED_RULE_ONLY"],
                  request_payload_redacted=redacted, guardrail_context=context_store,
                  output=degraded["output"], evidence=[], confidence=Decimal("0"),
                  latency_ms=latency, cost=Decimal("0"), finished_at=now_utc())
        return result_from_log(AIInvocationLog.objects.get(pk=log.pk))
    latency = int(structured.get("latency_ms") or ms_elapsed(started))
    post = post_check(slot, structured, redacted, context_obj, invocation_id=log.pk, record=True)
    if not post["ok"]:
        codes = post["rule_codes"]
        signal = "NO_EVIDENCE" if "GR_EVIDENCE_MISSING" in codes else (
            "PRIVACY" if "GR_PRIVACY_HIT" in codes else (
                "SCHEMA" if any(c.startswith(("GR_OUTPUT_SCHEMA", "GR_INJECTION", "GR_PROMPT",
                                              "GR_TOOL", "GR_CONFIDENCE")) for c in codes)
                else "RULE_CONFLICT"))
        if is_probe:
            circuit.complete_probe(slot_key, False, reason="post_check_failed")
        else:
            circuit.record_signal(slot_key, signal, reason="post_guardrail_blocked",
                                  immediate=signal == "PRIVACY")
        _finalize(log.pk, status="REJECTED", mode_used=effective, rule_codes=codes,
                  request_payload_redacted=redacted, guardrail_context=context_store,
                  output={}, evidence=[], confidence=Decimal("0"),
                  latency_ms=latency, cost=Decimal("0"), finished_at=now_utc())
        if "GR_EVIDENCE_MISSING" in codes:
            error("AI_EVIDENCE_MISSING", "后置护栏证据缺失或不可溯源", 422,
                  {"rule_codes": codes})
        if set(codes) <= {"GR_OUTPUT_SCHEMA_INVALID", "GR_CONFIDENCE_TOO_LOW"}:
            error("AI_OUTPUT_INVALID", "模型输出不满足 Schema 或置信度不足", 422,
                  {"rule_codes": codes})
        error("AI_GUARDRAIL_BLOCKED", "后置硬护栏阻断", 409, {"rule_codes": codes})
    if is_probe:
        circuit.complete_probe(slot_key, True, reason="probe_ok")
        status, decision = "DEGRADED", "PROBE_HEALTHY"
        output = dict(structured.get("output") or {})
        output.update({"applied": False, "decision": decision, "probe": True,
                       "mode_used": effective})
    elif effective == "AI_SHADOW":
        status, decision = "SUCCEEDED", "OBSERVATION_ONLY"
        output = dict(structured.get("output") or {})
        output.update({"applied": False, "decision": decision})
    elif effective == "AI_HITL":
        status, decision = "AWAITING_HUMAN", "AWAITING_HUMAN"
        output = dict(structured.get("output") or {})
        output.update({"applied": False, "decision": decision})
    else:
        status = "SUCCEEDED"
        decision = "AUTO_ACCEPTED" if effective == "AI_AUTO" else "ADVISORY_ONLY"
        output = dict(structured.get("output") or {})
        command = post.get("candidate_command")
        if effective == "AI_AUTO" and isinstance(command, dict):
            output["command_ref"] = sha256_digest(command, purpose="ai_command")
        output.update({"applied": effective == "AI_AUTO", "decision": decision})
    log = _finalize(
        log.pk, status=status, mode_used=effective,
        degraded_from=slot.mode if MODE_ORDINAL[effective] < MODE_ORDINAL[slot.mode] else "",
        rule_codes=post["rule_codes"], output=jsonable(output),
        evidence=jsonable(structured.get("evidence") or []),
        confidence=structured.get("confidence", Decimal("0")),
        latency_ms=latency, cost=structured.get("cost", Decimal("0")),
        finished_at=now_utc() if status != "AWAITING_HUMAN" else None,
    )
    return result_from_log(log)


__all__ = ["invoke_slot"]
