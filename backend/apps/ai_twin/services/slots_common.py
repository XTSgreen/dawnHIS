"""AI 插槽服务公共 DTO、自治模式与任务风险判定。"""

from __future__ import annotations

from ..dto import jsonable
from ..models import AIInvocationLog, AIPluginSlot
from .common import error

ALLOWED_AUTO_TAGS = {
    "FAQ", "NAVIGATION", "APPOINTMENT_GUIDE", "REMINDER", "ADMIN_SUMMARY",
    "NON_CLINICAL", "LOW_RISK", "REVERSIBLE", "EDUCATION", "INTENT_ROUTING",
}
DENIED_AUTO_TOKENS = (
    "CLINICAL", "CLINIC", "DOSE", "DRUG", "ORDER", "PRESCRIB", "DIAGNOS",
    "TRIAGE", "PHARM", "ALLERGY", "SKIN", "REPORT", "INSUR", "BILL",
    "SETTLE", "REFUND", "CHARGE", "FINANC", "MEDIC", "LAB", "IMAGING",
    "EMR", "DOCUMENT", "SURG", "BLOOD",
)
CLINICAL_TASK_TOKENS = DENIED_AUTO_TOKENS + ("NOTE", "SIGN", "TREAT", "ADMINISTER", "DISPENSE")


def slot_dto(slot: AIPluginSlot, *, full: bool = False) -> dict:
    data = {
        "slot_key": slot.slot_key, "slot_version": int(slot.slot_version),
        "mode": slot.mode, "fallback_mode": slot.fallback_mode,
        "enabled": bool(slot.enabled),
        "status": "ENABLED" if slot.enabled else "DISABLED",
        "version": int(slot.version),
        "owner": slot.owner, "timeout_ms": int(slot.timeout_ms),
        "min_confidence": str(slot.min_confidence),
        "cost_budget": str(slot.cost_budget),
        "evidence_required": bool(slot.evidence_required),
        "model_version": slot.model_version, "prompt_version": slot.prompt_version,
        "whitelist_tags": list(slot.whitelist_tags or []),
    }
    if full:
        data.update({
            "input_schema": jsonable(slot.input_schema),
            "output_schema": jsonable(slot.output_schema),
            "data_scope": jsonable(slot.data_scope),
        })
    return data


def is_clinical_or_fund(*texts: str, tags=()) -> bool:
    tag_text = " ".join(str(t).upper() for t in (tags or []))
    if any(token in tag_text for token in DENIED_AUTO_TOKENS):
        return True
    blob = " ".join(str(t or "").upper() for t in texts)
    return any(token in blob for token in CLINICAL_TASK_TOKENS)


def validate_auto_tags(tags: list[str], slot_key: str, purpose: str = "") -> None:
    normalized = [str(t).strip().upper() for t in tags if str(t).strip()]
    if not normalized:
        error("AI_MODE_DENIED", "AI_AUTO 必须声明非临床非资金白名单标签", 403)
    for tag in normalized:
        if tag not in ALLOWED_AUTO_TAGS or any(token in tag for token in DENIED_AUTO_TOKENS):
            error("AI_MODE_DENIED", "AI_AUTO 禁止用于临床或资金任务", 403, {"tag": tag})
    if is_clinical_or_fund(slot_key, purpose, tags=normalized):
        error("AI_MODE_DENIED", "AI_AUTO 禁止用于临床或资金任务", 403)


def result_from_log(log: AIInvocationLog, *, replayed: bool = False) -> dict:
    output = log.output if isinstance(log.output, dict) else {}
    decision = str(output.get("decision") or "")
    return {
        "invocation_id": str(log.pk), "status": log.status,
        "mode_requested": log.mode_requested, "mode_used": log.mode_used,
        "degraded_from": log.degraded_from or None,
        "output": jsonable(log.output or {}),
        "evidence": jsonable(log.evidence or []),
        "confidence": str(log.confidence),
        "rule_codes": list(log.rule_codes or []),
        "decision": decision,
        "awaiting_confirmation": log.status == "AWAITING_HUMAN",
        "command_ref": str(output.get("command_ref") or ""),
        "latency_ms": int(log.latency_ms or 0), "cost": str(log.cost),
        "applied": bool(output.get("applied")), "replayed": bool(replayed),
    }


def rule_fallback_output(slot_key: str, reason: str = "RULE_ONLY") -> dict:
    return {"fallback": True, "rule_engine": "RULE_ONLY", "slot_key": slot_key,
            "reason": reason, "decision": "RULE_ONLY"}


__all__ = [
    "ALLOWED_AUTO_TAGS", "CLINICAL_TASK_TOKENS", "DENIED_AUTO_TOKENS",
    "is_clinical_or_fund", "result_from_log", "rule_fallback_output", "slot_dto",
    "validate_auto_tags",
]
