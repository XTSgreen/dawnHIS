"""AI_HITL 人工确认、二次前置复核、评估与调用查询。"""

from __future__ import annotations

from uuid import UUID

from django.db import IntegrityError, transaction

from apps.kernel import facade as kernel

from ..dto import GuardrailContextSnapshot, jsonable
from ..models import AIHumanDecision, AIInvocationLog, HUMAN_DECISIONS
from .common import (
    ADMIN_ROLES, CLINICAL_CONFIRM_ROLES, actor_info, audit, error, now_utc,
    require_permission,
)
from .guardrails import pre_check
from .slots_common import is_clinical_or_fund, result_from_log
from .slots_invoke import _finalize


def _uuid_or_404(value, code: str, message: str) -> UUID:
    try:
        return value if isinstance(value, UUID) else UUID(str(value))
    except (TypeError, ValueError) as exc:
        error(code, message, 404)
        raise exc


def confirm_human(actor, invocation_id, decision: str = "ACCEPT", reason: str = "") -> dict:
    info = require_permission(actor, "ai.hitl.confirm")
    value = str(decision or "").upper()
    if value not in HUMAN_DECISIONS:
        error("AI_HITL_UNAUTHORIZED", "人工决定类型非法", 422)
    iid = _uuid_or_404(invocation_id, "AI_INVOCATION_NOT_FOUND", "调用不存在")
    log = AIInvocationLog.objects.filter(pk=iid).first()
    if log is None:
        error("AI_INVOCATION_NOT_FOUND", "调用不存在", 404)
    if str(info["id"]) == str(log.requester_id):
        error("AI_HITL_UNAUTHORIZED", "确认人不得为申请人本人", 403)
    slot = log.slot
    clinical = is_clinical_or_fund(log.slot_key, log.purpose, tags=slot.whitelist_tags or [])
    allowed = set(CLINICAL_CONFIRM_ROLES) if clinical else set(CLINICAL_CONFIRM_ROLES) | ADMIN_ROLES
    if info["role"] not in allowed:
        error("AI_HITL_UNAUTHORIZED", "确认人不具备临床/业务资格", 403)
    if log.status != "AWAITING_HUMAN":
        error("AI_HITL_NOT_AWAITING", "调用不在待人工确认状态", 409)
    snap = kernel.get_staff_identity_snapshot(log.requester_id, include_department_code=True)
    if not snap or not snap.get("is_active"):
        error("AI_HITL_UNAUTHORIZED", "申请人身份已失效", 403)
    requester_actor = {
        "id": str(snap["id"]), "role": snap["role"], "is_active": True,
        "license_no": "LIC-REVALIDATED", "department_id": snap.get("department_id"),
        "username": f"requester-{snap['id']}", "display_name": "requester",
    }
    context_obj = (GuardrailContextSnapshot.from_obj(log.guardrail_context)
                   if log.guardrail_context else None)
    pre = pre_check(slot, requester_actor, log.request_payload_redacted or {}, context_obj,
                    purpose=log.purpose, subject_ref=log.subject_ref,
                    invocation_id=None, record=False)
    if not pre["ok"]:
        error("AI_GUARDRAIL_BLOCKED", "二次复核前置护栏未通过", 409,
              {"rule_codes": pre["rule_codes"]})
    try:
        with transaction.atomic():
            human = AIHumanDecision.objects.create(
                invocation=log, decider_id=info["id"], requester_id=log.requester_id,
                decision=value, reason=str(reason or "")[:2000], decided_at=now_utc(),
                version=1,
            )
            new_status = "REJECTED" if value == "REJECT" else "SUCCEEDED"
            output = dict(log.output or {})
            output.update({"decision": value,
                           "applied": new_status == "SUCCEEDED" and value == "ACCEPT"})
            _finalize(log.pk, status=new_status,
                      rule_codes=list(log.rule_codes or []) + [f"HITL_{value}"],
                      output=jsonable(output), finished_at=now_utc())
            audit(info, "AIHumanDecision", resource_type="ai_invocation", resource_id=log.pk,
                  detail={"invocation_id": str(log.pk), "decision": value,
                          "slot_key": log.slot_key})
    except IntegrityError as exc:
        error("AI_HUMAN_DECISION_EXISTS", "该调用已完成人工确认", 409)
        raise exc
    return {
        "decision_id": str(human.pk), "invocation_id": str(log.pk),
        "decider_id": str(info["id"]), "decision": value,
        "reason": human.reason, "status": new_status,
        "decided_at": human.decided_at.isoformat(), "version": int(human.version),
    }


def evaluate(actor, slot_key: str, invocation_id, human_decision: str | None = None,
             final_outcome: str | None = None) -> dict:
    info = require_permission(actor, "ai.evaluate")
    iid = _uuid_or_404(invocation_id, "AI_INVOCATION_NOT_FOUND", "调用不存在")
    log = AIInvocationLog.objects.filter(pk=iid, slot_key=slot_key).first()
    if log is None:
        error("AI_INVOCATION_NOT_FOUND", "调用不存在", 404)
    decision_row = AIHumanDecision.objects.filter(invocation=log).first()
    expected = decision_row.decision if decision_row else str(human_decision or "").upper()
    outcome = str(final_outcome or log.status).upper()
    agreement = bool(expected) and (
        (expected in {"ACCEPT", "OVERRIDE"}) == (outcome in {"SUCCEEDED", "ACCEPTED", "ACCEPT"})
    )
    quality = 1.0 if agreement else (
        0.5 if log.confidence is not None and float(log.confidence) >= 0.5 else 0.0
    )
    audit(info, "AIEvaluate", resource_type="ai_invocation", resource_id=log.pk,
          detail={"slot_key": slot_key, "invocation_id": str(log.pk),
                  "agreement": agreement, "quality_score": quality})
    return {
        "invocation_id": str(log.pk), "slot_key": slot_key,
        "agreement": agreement,
        "override_reason": decision_row.reason if decision_row else "",
        "quality_score": quality, "human_decision": expected or None,
        "final_outcome": outcome, "confidence": str(log.confidence),
        "evidence_complete": bool(log.evidence),
    }


def get_invocation(actor, invocation_id) -> dict:
    require_permission(actor, "ai.slot.read")
    iid = _uuid_or_404(invocation_id, "AI_INVOCATION_NOT_FOUND", "调用不存在")
    log = AIInvocationLog.objects.filter(pk=iid).first()
    if log is None:
        error("AI_INVOCATION_NOT_FOUND", "调用不存在", 404)
    result = result_from_log(log)
    result.update({
        "slot_key": log.slot_key, "subject_ref": log.subject_ref,
        "purpose": log.purpose, "request_digest": log.request_digest,
        "created_at": log.created_at.isoformat(),
        "finished_at": log.finished_at.isoformat() if log.finished_at else None,
    })
    return result


def list_invocations(actor, slot_key: str | None = None, status: str | None = None) -> dict:
    require_permission(actor, "ai.slot.read")
    qs = AIInvocationLog.objects.all().order_by("-created_at")
    if slot_key:
        qs = qs.filter(slot_key=slot_key)
    if status:
        qs = qs.filter(status=str(status).upper())
    rows = list(qs[:200])
    return {"count": len(rows), "invocations": [
        {"invocation_id": str(r.id), "slot_key": r.slot_key, "status": r.status,
         "mode_used": r.mode_used, "idempotency_key": r.idempotency_key,
         "rule_codes": list(r.rule_codes or []), "created_at": r.created_at.isoformat()}
        for r in rows
    ]}


__all__ = ["confirm_human", "evaluate", "get_invocation", "list_invocations"]
