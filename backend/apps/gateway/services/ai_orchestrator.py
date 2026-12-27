"""AI 组合根编排：事务外组装护栏上下文并统一经 08 插槽执行。"""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import uuid4

from django.utils import timezone

from apps.ai_twin import facade as ai_twin
from apps.billing import facade as billing
from apps.diagnostics import facade as diagnostics
from apps.emr import facade as emr
from apps.interop_research import facade as research
from apps.patient_resource import facade as pr
from dawn_his.exceptions import DomainError

_REFUND_WORDS = ("REFUND", "REVERS", "REVOK", "VOID_SETTLE")


def _safe_decimal(value: Any) -> Decimal:
    try:
        return Decimal(str(value or "0"))
    except Exception:
        return Decimal("0")


def _money(value: Decimal) -> str:
    return str(value.quantize(Decimal("0.01")))


def _read_document_facts(document_id: Any) -> dict[str, Any]:
    try:
        doc = emr.get_clinical_doc_ref(document_id)
    except Exception:
        doc = None
    if not doc:
        return {"document_signed": False}
    status = str(doc.get("status") or "").upper()
    signed = status in {"SIGNED", "AMENDED", "ARCHIVED"} or bool(doc.get("signed_at"))
    facts: dict[str, Any] = {"document_signed": bool(signed), "document_status": status}
    version = doc.get("document_version") or doc.get("version")
    if version not in (None, ""):
        try:
            facts["document_version"] = int(version)
        except (TypeError, ValueError):
            pass
    return facts


def _read_report_facts(report_id: Any) -> dict[str, Any]:
    dto = None
    for getter in (diagnostics.get_lab_report, diagnostics.get_imaging_report):
        try:
            dto = getter(report_id)
        except Exception:
            dto = None
        if dto:
            break
    if not dto:
        return {"report_published": False}
    status = str(dto.get("status") or "").upper()
    published = (
        status == "RELEASED"
        and bool(dto.get("current", True))
        and not bool(dto.get("late_after_stop"))
    )
    facts: dict[str, Any] = {"report_published": bool(published), "report_status": status}
    version = dto.get("version")
    if version not in (None, ""):
        try:
            facts["report_version"] = int(version)
        except (TypeError, ValueError):
            pass
    return facts


def _read_finance_facts(encounter_id: Any) -> dict[str, Any]:
    try:
        state = billing.get_state(encounter_id, actor=None)
    except Exception:
        state = None
    if not state:
        return {}
    total_charge = _safe_decimal(state.get("total_charge"))
    total_refund = _safe_decimal(state.get("total_refund"))
    remaining = max(total_charge - total_refund, Decimal("0"))
    insurance_status = "UNSETTLED"
    try:
        settlements = billing.list_settlements(
            encounter_id=encounter_id, actor=None, limit=50
        ).get("items", [])
    except Exception:
        settlements = []
    statuses = {str(item.get("status") or "").upper() for item in settlements}
    if "RECONCILED" in statuses:
        insurance_status = "RECONCILED"
    elif "ACCEPTED" in statuses:
        insurance_status = "ACCEPTED"
    elif "SUBMITTED" in statuses:
        insurance_status = "SUBMITTED"
    elif "DRAFT" in statuses:
        insurance_status = "DRAFT"
    used_keys: list[str] = []
    last_key = ""
    try:
        refunds = billing.list_refunds(
            encounter_id=encounter_id, actor=None, limit=200
        ).get("items", [])
    except Exception:
        refunds = []
    for item in refunds:
        key = str(item.get("refund_idempotency_key") or "")
        if key:
            used_keys.append(key)
            last_key = key
    facts: dict[str, Any] = {
        "insurance_status": insurance_status,
        "refund_limit": _money(remaining),
        "refund_approved_limit": _money(remaining),
        "total_charge": _money(total_charge),
        "total_refund": _money(total_refund),
        "allow_refund_after_reconciled": False,
        "used_refund_keys": used_keys,
    }
    if last_key:
        facts["last_refund_idempotency_key"] = last_key
    return facts


def build_guardrail_context_snapshot(
    payload: dict[str, Any],
    *,
    encounter_id: Any = None,
    document_id: Any = None,
    report_id: Any = None,
    refund_id: Any = None,
    action: str = "",
    extra_facts: dict[str, Any] | None = None,
):
    """事务外只读调用 04/06/07 门面组装纯数据护栏上下文快照。"""
    facts: dict[str, Any] = {}
    doc_ref = (
        document_id
        or payload.get("document_id")
        or payload.get("clinical_note_id")
        or payload.get("note_id")
    )
    if doc_ref:
        facts.update(_read_document_facts(doc_ref))
    report_ref = (
        report_id
        or payload.get("report_id")
        or payload.get("lab_report_id")
        or payload.get("imaging_report_id")
    )
    if report_ref:
        facts.update(_read_report_facts(report_ref))
    enc_ref = encounter_id or payload.get("encounter_id") or payload.get("visit_id")
    if not enc_ref and payload.get("charge_item_id"):
        try:
            charge = billing.get_charge(payload["charge_item_id"], actor=None)
            enc_ref = charge.get("encounter_id")
        except Exception:
            enc_ref = None
    refund_ref = refund_id or payload.get("refund_id")
    if refund_ref:
        try:
            refund = billing.get_refund(refund_ref, actor=None)
            enc_ref = enc_ref or refund.get("encounter_id")
        except Exception:
            pass
    action_text = str(
        action or payload.get("action") or payload.get("request_action") or ""
    ).upper()
    finance_needed = bool(
        enc_ref
        or refund_ref
        or payload.get("refund_amount") is not None
        or payload.get("refund_requested") is not None
        or payload.get("refund_idempotency_key")
        or payload.get("settlement_id")
        or payload.get("insurance_status")
        or any(word in action_text for word in _REFUND_WORDS)
    )
    if finance_needed and enc_ref:
        facts.update(_read_finance_facts(enc_ref))
    if extra_facts:
        facts.update(extra_facts)
    source_version = "gateway-context:04,06,07:v1"
    return ai_twin.GuardrailContextSnapshot.create(
        facts,
        source_version=source_version,
        captured_at=timezone.now().isoformat(),
    )


def invoke_ai_with_context(
    actor: Any = None,
    slot_key: Any = None,
    payload: dict[str, Any] | None = None,
    *,
    command: dict[str, Any] | None = None,
    purpose: str = "",
    subject_ref: str = "",
    encounter_ref: Any = None,
    encounter_id: Any = None,
    patient_id: Any = None,
    document_id: Any = None,
    report_id: Any = None,
    order_id: Any = None,
    refund_id: Any = None,
    idempotency_key: str = "",
    requested_mode: str | None = None,
    slot_version: int | None = None,
    adapter: Any = None,
    context: Any = None,
    context_facts: dict[str, Any] | None = None,
    action: str = "",
    **extra: Any,
) -> dict[str, Any]:
    """统一 AI 调用编排：事务外组装上下文，再经 08 facade.invoke_slot 执行。"""
    data: dict[str, Any] = dict(command or {})
    if isinstance(actor, dict) and "slot_key" in actor and "role" not in actor:
        data = {**actor, **data}
        actor = extra.pop("actor", None)
    if isinstance(slot_key, dict):
        data = {**slot_key, **data}
        slot_key = None
    elif slot_key is not None:
        data["slot_key"] = slot_key
    if payload is not None:
        data["payload"] = payload
    if purpose:
        data["purpose"] = purpose
    if subject_ref:
        data["subject_ref"] = subject_ref
    if encounter_ref is not None:
        data["encounter_ref"] = encounter_ref
    if idempotency_key:
        data["idempotency_key"] = idempotency_key
    if requested_mode is not None:
        data["requested_mode"] = requested_mode
    if slot_version is not None:
        data["slot_version"] = slot_version
    if adapter is not None:
        data["adapter"] = adapter
    data.update({k: v for k, v in extra.items() if v is not None})

    if context is None and "context" in data:
        context = data.get("context")
    document_id = document_id or data.get("document_id")
    report_id = report_id or data.get("report_id")
    refund_id = refund_id or data.get("refund_id")
    action = action or str(data.get("action") or "")
    final_payload = data.get("payload")
    if final_payload is None:
        final_payload = {}
        data["payload"] = final_payload
    if not isinstance(final_payload, dict):
        raise DomainError("AI_INPUT_INVALID", "payload 必须为 JSON object", 422)
    final_key = str(
        data.get("idempotency_key") or data.get("idempotency") or ""
    ).strip() or f"gw-ai-{uuid4().hex}"
    data["idempotency_key"] = final_key
    data.setdefault("purpose", "")
    data.setdefault("subject_ref", "")
    enc_id = encounter_id or final_payload.get("encounter_id")
    patient_ref = patient_id or final_payload.get("patient_id")
    if not patient_ref and enc_id:
        try:
            encounter_dto = pr.get_encounter_ref(str(enc_id))
            patient_ref = (encounter_dto or {}).get("patient_id")
        except Exception:
            patient_ref = None
    explicit_ref = data.get("encounter_ref") or encounter_ref
    if enc_id:
        # 模块 08 前置护栏将 encounter_ref 用作患者引用；显式传入患者标识避免误判。
        if patient_ref:
            data["encounter_ref"] = str(patient_ref)
        elif explicit_ref is not None and str(explicit_ref) != str(enc_id):
            data["encounter_ref"] = str(explicit_ref)
        else:
            data.pop("encounter_ref", None)
    elif explicit_ref is not None:
        data["encounter_ref"] = str(explicit_ref)
    enc_ref = enc_id or explicit_ref

    if context is not None:
        snapshot = ai_twin.GuardrailContextSnapshot.from_obj(context)
    else:
        snapshot = build_guardrail_context_snapshot(
            final_payload,
            encounter_id=enc_ref or encounter_id,
            document_id=document_id,
            report_id=report_id,
            refund_id=refund_id,
            action=action,
            extra_facts=context_facts,
        )
    data["context"] = snapshot
    return ai_twin.invoke_slot(actor, data)


def _extract_candidate_criteria(result: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(result, dict):
        return None
    output = result.get("output")
    if not isinstance(output, dict):
        return None
    candidates = [
        output.get("criteria_dsl"),
        output.get("criteria"),
        output.get("dsl"),
        output,
    ]
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        conditions = candidate.get("conditions")
        if isinstance(conditions, list) and conditions:
            return {
                "logic": candidate.get("logic") or "AND",
                "conditions": conditions,
                **({"note": candidate["note"]} if candidate.get("note") else {}),
            }
        if candidate.get("field") and candidate.get("value") is not None:
            return {"conditions": [candidate]}
    conditions = output.get("conditions")
    if isinstance(conditions, list) and conditions:
        return {"logic": output.get("logic") or "AND", "conditions": conditions}
    return None


def build_research_cohort_nl(
    actor: Any = None,
    text: Any = None,
    *,
    command: dict[str, Any] | None = None,
    name: str | None = None,
    purpose: str = "",
    natural_language: str | None = None,
    query_text: str | None = None,
    tenant_id: str = "default",
    data_scope: dict[str, Any] | None = None,
    criteria: dict[str, Any] | None = None,
    confirmed: bool = False,
    activate: bool = False,
    slot_key: str = "research.nl_cohort",
    idempotency_key: str | None = None,
    adapter: Any = None,
    context: Any = None,
    **extra: Any,
) -> dict[str, Any]:
    """自然语言科研建队：先尝试 08 插槽，失败回退 09 确定性解析器后建队。"""
    data: dict[str, Any] = dict(command or {})
    if isinstance(text, dict):
        data = {**text, **data}
        text = None
    if isinstance(actor, dict) and "role" not in actor and any(
        k in actor for k in ("natural_language", "query_text", "text", "name")
    ):
        data = {**actor, **data}
        actor = extra.pop("actor", None)
    raw_text = (
        natural_language
        or query_text
        or (text if isinstance(text, str) else None)
        or data.get("natural_language")
        or data.get("query_text")
        or data.get("text")
        or data.get("description")
        or ""
    )
    raw_text = str(raw_text or "").strip()
    cohort_name = name or data.get("name") or "科研队列"
    tenant = str(data.get("tenant_id") or tenant_id or "default")
    scope = data_scope if data_scope is not None else (data.get("data_scope") or {})
    final_criteria = criteria if criteria is not None else data.get("criteria")
    if final_criteria is None and not raw_text:
        raise DomainError("RES_NL_SCHEMA_INVALID", "自然语言描述或结构化条件不能为空", 422)

    source = "rules"
    fallback_used = False
    ai_invocation_id = ""
    if final_criteria is None:
        try:
            ai_result = invoke_ai_with_context(
                actor,
                slot_key=slot_key,
                payload={
                    "task": "research.nl_cohort",
                    "text": raw_text,
                    "natural_language": raw_text,
                },
                purpose=str(data.get("ai_purpose") or "research.nl_cohort"),
                subject_ref=str(data.get("subject_ref") or ""),
                idempotency_key=idempotency_key
                or f"gw-nl-cohort-{uuid4().hex}",
                adapter=adapter if adapter is not None else data.get("adapter"),
                context=context if context is not None else data.get("context"),
            )
            ai_invocation_id = str(ai_result.get("invocation_id") or "")
            candidate = _extract_candidate_criteria(ai_result)
            if candidate is None:
                raise DomainError("AI_OUTPUT_INVALID", "AI 插槽未返回可用队列条件", 422)
            final_criteria = research.validate_criteria(candidate)
            source = "ai_slot"
        except Exception:
            fallback_used = True
            final_criteria = research.parse_natural_language(raw_text)
            source = "rules"
    else:
        final_criteria = research.validate_criteria(final_criteria)

    build_cmd = dict(data)
    build_cmd.pop("ai_purpose", None)
    build_cmd.pop("subject_ref", None)
    build_cmd["name"] = cohort_name
    build_cmd["purpose"] = purpose or data.get("purpose") or ""
    build_cmd["tenant_id"] = tenant
    build_cmd["data_scope"] = scope if isinstance(scope, dict) else {}
    build_cmd["criteria"] = final_criteria
    build_cmd["natural_language"] = raw_text
    build_cmd["confirmed"] = bool(
        confirmed or activate or data.get("confirmed") or data.get("activate")
    )
    if idempotency_key:
        build_cmd["idempotency_key"] = idempotency_key
    result = research.build_cohort(build_cmd, actor=actor)
    if isinstance(result, dict):
        result = dict(result)
        result["parse_source"] = source
        result["fallback_used"] = bool(fallback_used)
        if ai_invocation_id:
            result["ai_invocation_id"] = ai_invocation_id
    return result


__all__ = [
    "build_guardrail_context_snapshot",
    "build_research_cohort_nl",
    "invoke_ai_with_context",
]
