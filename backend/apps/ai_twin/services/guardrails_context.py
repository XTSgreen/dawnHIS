"""护栏上下文快照 fail-closed 核验与声明式规则评估。"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any

from django.utils import timezone

from apps.kernel import facade as kernel
from dawn_his.exceptions import DomainError

from ..dto import GuardrailContextSnapshot, sha256_digest
from ..models import GuardrailConfig, GuardrailRule

GUARDRAIL_RULE_VERSION = "GUARDRAIL_RULES:v1"
ALLOWED_EXPRESSION_OPS = {"eq", "ne", "in", "not_in", "required", "max", "min", "contains"}


def parse_time(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if timezone.is_naive(value):
            value = timezone.make_aware(value, timezone.get_default_timezone())
        return value
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed, timezone.get_default_timezone())
    return parsed


def context_digest(context: Any, payload: Any) -> str:
    if isinstance(context, GuardrailContextSnapshot) and context.valid:
        return context.digest
    return sha256_digest(payload, purpose="guardrail_event")


def check_context(slot, payload: dict, context: Any, codes: list[str]) -> GuardrailContextSnapshot | None:
    scope = slot.data_scope if isinstance(slot.data_scope, dict) else {}
    keys = {str(k).lower() for k in payload.keys()}
    action = str(payload.get("action") or payload.get("request_action") or "").upper()
    tags = {str(t).upper() for t in (scope.get("checks") or [])}
    checks = {str(c).lower() for c in (scope.get("checks") or [])}
    doc_needed = bool(
        keys & {"document", "document_sign", "clinical_note", "note", "document_id", "sign_document"}
        or "SIGN" in action or "DOCUMENT" in action or "DOCUMENT" in tags
        or "document" in checks or payload.get("document_id")
    )
    report_needed = bool(
        keys & {"report", "report_status", "report_version", "report_published"}
        or "REPORT" in action or "PUBLISH" in action or "REPORT" in tags
        or "report" in checks
    )
    refund_action = any(word in action for word in ("REFUND", "REVERS", "REVOK", "VOID_SETTLE"))
    finance_needed = bool(
        keys & {"insurance_status", "refund_amount", "settlement_id", "insurance_refund",
                "refund_idempotency_key"}
        or refund_action or "INSURANCE" in action or "SETTLEMENT" in action
        or tags & {"FINANCE", "INSURANCE", "REFUND", "FINANCIAL"}
        or checks & {"finance", "insurance", "refund"}
    )
    ctx: GuardrailContextSnapshot | None = None
    if context is not None:
        try:
            ctx = GuardrailContextSnapshot.from_obj(context)
        except Exception:
            codes.append("GR_CONTEXT_DIGEST_MISMATCH")
            return None
        if ctx is None or not ctx.valid:
            codes.append("GR_CONTEXT_DIGEST_MISMATCH")
            return None
    if any((doc_needed, report_needed, finance_needed)) and ctx is None:
        codes.append("GR_CONTEXT_MISSING")
        return None
    if ctx is None:
        return None
    facts = ctx.facts
    if doc_needed:
        if "document_signed" not in facts:
            codes.append("GR_CONTEXT_MISSING")
        elif facts.get("document_signed") is not True:
            codes.append("GR_STATE_INVALID")
        expected_doc = payload.get("document_version") or payload.get("object_version")
        if expected_doc is not None and "document_version" in facts:
            if str(facts.get("document_version")) != str(expected_doc):
                codes.append("GR_STATE_INVALID")
    if report_needed:
        if "report_published" not in facts:
            codes.append("GR_CONTEXT_MISSING")
        elif facts.get("report_published") is not True:
            codes.append("GR_REPORT_GATE")
        expected_report = payload.get("report_version") or payload.get("object_version")
        if expected_report is not None and "report_version" in facts:
            if str(facts.get("report_version")) != str(expected_report):
                codes.append("GR_REPORT_GATE")
    if finance_needed:
        if "insurance_status" not in facts:
            codes.append("GR_CONTEXT_MISSING")
        status = str(facts.get("insurance_status") or "").upper()
        if status == "RECONCILED" and facts.get("allow_refund_after_reconciled") is not True:
            codes.append("GR_INSURANCE_REFUND")
        requested = payload.get("refund_amount")
        if requested is None and "refund_requested" in facts:
            requested = facts.get("refund_requested")
        if requested is not None:
            if "refund_limit" not in facts and "refund_approved_limit" not in facts:
                codes.append("GR_CONTEXT_MISSING")
            else:
                limit = facts.get("refund_limit", facts.get("refund_approved_limit"))
                try:
                    if Decimal(str(requested)) > Decimal(str(limit)):
                        codes.append("GR_INSURANCE_REFUND")
                    if Decimal(str(requested)) <= 0:
                        codes.append("GR_INSURANCE_REFUND")
                except Exception:
                    codes.append("GR_INSURANCE_REFUND")
        refund_key = payload.get("refund_idempotency_key")
        if refund_key:
            used = facts.get("used_refund_keys") or []
            last = facts.get("last_refund_idempotency_key")
            if (refund_key in used or refund_key == last
                    or facts.get("refund_idempotency_seen") is True):
                codes.append("GR_INSURANCE_REFUND")
    return ctx


def check_rules(slot, payload: dict, context: GuardrailContextSnapshot | None,
                codes: list[str], required_approvals: list[str]) -> None:
    if not GuardrailRule.objects.exists():
        return
    now = timezone.now()
    config = GuardrailConfig.objects.filter(scope__in=(slot.slot_key, "default")).order_by("-config_version").first()
    if config and isinstance(config.thresholds, dict):
        required_version = config.thresholds.get("rule_package_version")
        if required_version and str(required_version) != GUARDRAIL_RULE_VERSION:
            codes.append("GR_RULE_VERSION_MISMATCH")
    rows = GuardrailRule.objects.filter(
        enabled=True, effective_from__lte=now, scope__in=(slot.slot_key, "default")
    )
    for rule in rows:
        expr = rule.expression if isinstance(rule.expression, dict) else {}
        op = str(expr.get("op") or "")
        if op not in ALLOWED_EXPRESSION_OPS:
            codes.append("GR_RULE_VERSION_MISMATCH")
            continue
        field = str(expr.get("field") or "")
        expected = expr.get("value")
        source = payload if field in payload else (context.facts if context else {})
        actual = source.get(field) if isinstance(source, dict) else None
        hit = False
        try:
            if op == "required":
                hit = actual is None or actual == ""
            elif op == "eq":
                hit = actual == expected
            elif op == "ne":
                hit = actual != expected
            elif op == "in":
                hit = actual in (expected or [])
            elif op == "not_in":
                hit = actual not in (expected or [])
            elif op == "contains":
                hit = str(expected or "") in str(actual or "")
            elif op == "max":
                hit = actual is not None and float(actual) > float(expected)
            elif op == "min":
                hit = actual is not None and float(actual) < float(expected)
        except (TypeError, ValueError):
            hit = True
        if hit:
            if rule.severity == "BLOCK":
                codes.append(f"GR_RULE:{rule.rule_key}")
            elif rule.severity == "REQUIRE_HUMAN":
                required_approvals.append(rule.rule_key)
            elif rule.severity == "REDACT":
                codes.append("GR_PRIVACY_HIT")


def validate_expression(expression: Any) -> bool:
    return isinstance(expression, dict) and str(expression.get("op") or "") in ALLOWED_EXPRESSION_OPS


__all__ = [
    "ALLOWED_EXPRESSION_OPS", "GUARDRAIL_RULE_VERSION", "check_context",
    "check_rules", "context_digest", "parse_time", "validate_expression",
]
