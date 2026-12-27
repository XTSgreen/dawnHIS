"""确定性前置/后置硬安全护栏（fail-closed，仅消费纯数据快照与只读门面）。"""

from __future__ import annotations

import time
from decimal import Decimal
from typing import Any

from django.db import IntegrityError, transaction

from apps.kernel import facade as kernel
from dawn_his.exceptions import DomainError

from ..dto import GuardrailContextSnapshot
from ..models import GuardrailEvent
from .common import actor_info
from .guardrails_business import (
    check_identity_scope, check_orders_and_safety, check_skin_and_approvals,
)
from .guardrails_context import (
    GUARDRAIL_RULE_VERSION, check_context, check_rules, context_digest,
)
from .schema import redact_payload, scan_output_injection, validate_instance


def _decision(ok: bool, rule_codes: list[str], *, severity: str | None = None,
              redacted_payload: dict | None = None, required_approvals: list | None = None,
              extra: dict | None = None) -> dict:
    data = {
        "ok": ok, "rule_codes": list(dict.fromkeys(rule_codes)),
        "severity": severity or ("PASS" if ok else "BLOCK"),
        "redacted_payload": redacted_payload or {},
        "required_approvals": required_approvals or [], "expires_at": None,
    }
    if extra:
        data.update(extra)
    return data


def _record_event(invocation_id, rule_key: str, result: str, rule_codes: list[str],
                  digest: str, latency_us: int, slot_key: str = "") -> None:
    if not invocation_id and not slot_key:
        return
    try:
        with transaction.atomic():
            GuardrailEvent.objects.create(
                invocation_id=invocation_id, slot_key=str(slot_key or "")[:96],
                rule_key=rule_key, rule_version=1,
                result=result, rule_codes=list(dict.fromkeys(rule_codes)),
                context_digest=digest[:64], latency_us=max(0, int(latency_us)),
            )
    except IntegrityError:
        return


def pre_check(slot, actor, payload: Any, context: Any = None, *, purpose: str = "",
              subject_ref: str = "", encounter_ref: str | None = None,
              invocation_id=None, record: bool = True) -> dict:
    started = time.perf_counter()
    codes: list[str] = []
    required_approvals: list[str] = []
    input_invalid = False
    if not isinstance(payload, dict):
        input_invalid = True
        codes.append("GR_SCHEMA_INVALID")
        payload = {}
    try:
        info = actor_info(actor)
    except DomainError:
        info = {"id_str": "", "role": "", "id": None, "name": "", "username": "",
                "department_id": ""}
        codes.append("GR_IDENTITY_DENIED")
    check_identity_scope(slot, info, actor, payload, purpose=purpose,
                         encounter_ref=encounter_ref, codes=codes)
    if slot.input_schema:
        ok, _msg = validate_instance(payload, slot.input_schema)
        if not ok:
            input_invalid = True
            codes.append("GR_SCHEMA_INVALID")
    scope = slot.data_scope if isinstance(slot.data_scope, dict) else {}
    allowed_fields = scope.get("allowed_fields") if isinstance(scope.get("allowed_fields"), list) else None
    denied_fields = scope.get("denied_fields") if isinstance(scope.get("denied_fields"), list) else []
    policy = scope.get("privacy_policy", "BLOCK")
    privacy = redact_payload(payload, allowed_fields=allowed_fields,
                             denied_fields=denied_fields, policy=policy)
    redacted_payload = privacy["payload"] if isinstance(privacy["payload"], dict) else {}
    if privacy["hits"]:
        codes.append("GR_PRIVACY_HIT")
    if privacy["blocked"]:
        codes.append("GR_PRIVACY_HIT")
    check_orders_and_safety(info, actor, redacted_payload, codes)
    check_skin_and_approvals(slot, info, actor, redacted_payload, codes)
    ctx = check_context(slot, redacted_payload, context, codes)
    check_rules(slot, redacted_payload, ctx, codes, required_approvals)
    blocked = bool(codes) or bool(required_approvals)
    if input_invalid:
        severity = "BLOCK"
    elif blocked:
        severity = "BLOCK" if codes else "REQUIRE_HUMAN"
    elif privacy["redacted"]:
        severity = "REDACT"
    else:
        severity = "PASS"
    decision = _decision(
        not blocked, codes, severity=severity, redacted_payload=redacted_payload,
        required_approvals=required_approvals,
        extra={"input_invalid": input_invalid, "actor_info": info, "context": ctx},
    )
    if record:
        if input_invalid:
            decision["rule_codes"] = list(dict.fromkeys(decision["rule_codes"] + ["AI_INPUT_INVALID"]))
        result = "BLOCK" if blocked else ("REDACT" if privacy["redacted"] else
                                          ("REQUIRE_HUMAN" if required_approvals else "PASS"))
        _record_event(invocation_id, "PRE_CHECK", result, decision["rule_codes"],
                      context_digest(ctx, redacted_payload),
                      int((time.perf_counter() - started) * 1e6), slot_key=slot.slot_key)
    return decision


def _evidence_ok(evidence: Any) -> bool:
    if isinstance(evidence, str):
        return bool(evidence.strip())
    if isinstance(evidence, dict):
        return bool(evidence)
    if isinstance(evidence, list):
        if not evidence:
            return False
        for item in evidence:
            if isinstance(item, str) and item.strip():
                continue
            if isinstance(item, dict) and any(
                str(item.get(key) or "").strip() for key in ("ref", "source", "id", "type", "uri", "hash")
            ):
                continue
            return False
        return True
    return False


def post_check(slot, structured: Any, payload: dict, context: Any = None, *,
               invocation_id=None, record: bool = True) -> dict:
    started = time.perf_counter()
    codes: list[str] = []
    if not isinstance(structured, dict):
        structured = {}
    output = structured.get("output")
    evidence = structured.get("evidence") or []
    confidence = structured.get("confidence")
    if slot.output_schema:
        ok, _msg = validate_instance(output, slot.output_schema)
        if not ok:
            codes.append("GR_OUTPUT_SCHEMA_INVALID")
    if slot.evidence_required and not _evidence_ok(evidence):
        codes.append("GR_EVIDENCE_MISSING")
    try:
        conf = Decimal(str(confidence if confidence is not None else -1))
        if not conf.is_finite() or conf < Decimal(str(slot.min_confidence)):
            codes.append("GR_CONFIDENCE_TOO_LOW")
    except Exception:
        codes.append("GR_CONFIDENCE_TOO_LOW")
    scope = slot.data_scope if isinstance(slot.data_scope, dict) else {}
    privacy_out = redact_payload(
        {"output": output, "evidence": evidence}, policy="BLOCK",
        denied_fields=scope.get("denied_fields") if isinstance(scope.get("denied_fields"), list) else [],
    )
    if privacy_out["blocked"]:
        codes.append("GR_PRIVACY_HIT")
    allowed_tools = scope.get("allowed_tools") if isinstance(scope.get("allowed_tools"), list) else []
    injection = scan_output_injection({"output": output, "evidence": evidence},
                                      allowed_tools=allowed_tools)
    if injection:
        codes.extend(injection)
    if isinstance(output, dict):
        cand = output.get("candidate_command")
        if isinstance(cand, dict):
            for key in ("patient_id", "encounter_id"):
                if payload.get(key) and cand.get(key) and str(payload.get(key)) != str(cand.get(key)):
                    codes.append("GR_IDENTITY_DENIED")
    ok = not codes
    decision = _decision(
        ok, codes, severity="PASS" if ok else "BLOCK",
        extra={"requires_human": slot.mode == "AI_HITL", "candidate_command": None},
    )
    if ok and isinstance(output, dict) and isinstance(output.get("candidate_command"), dict):
        decision["candidate_command"] = output["candidate_command"]
    if record:
        _record_event(invocation_id, "POST_CHECK", "PASS" if ok else "BLOCK",
                      decision["rule_codes"], context_digest(context, payload),
                      int((time.perf_counter() - started) * 1e6), slot_key=slot.slot_key)
    return decision


__all__ = ["GUARDRAIL_RULE_VERSION", "post_check", "pre_check"]
