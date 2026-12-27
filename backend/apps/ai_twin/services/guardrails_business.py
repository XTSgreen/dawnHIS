"""临床与药事硬护栏：皮试最新记录、过敏、剂量、独立审批令牌（经只读门面）。"""

from __future__ import annotations

from django.utils import timezone

from apps.kernel import facade as kernel
from apps.orders_med import facade as om
from apps.patient_resource import facade as pr
from dawn_his.exceptions import DomainError

from .guardrails_context import parse_time

TERMINAL_ORDER_STATUSES = {"DISCONTINUED", "COMPLETED", "CANCELLED"}


def check_identity_scope(slot, info: dict, actor, payload: dict, *,
                         purpose: str, encounter_ref, codes: list[str]) -> None:
    auth = kernel.authorize(actor, "ai.invoke", {})
    if not auth.allowed:
        codes.append("GR_IDENTITY_DENIED")
    scope = slot.data_scope if isinstance(slot.data_scope, dict) else {}
    allowed_roles = scope.get("allowed_roles")
    if isinstance(allowed_roles, list) and info["role"] not in {str(x) for x in allowed_roles}:
        codes.append("GR_IDENTITY_DENIED")
    if scope.get("required_guardrail_version"):
        from .guardrails_context import GUARDRAIL_RULE_VERSION
        if str(scope["required_guardrail_version"]) != GUARDRAIL_RULE_VERSION:
            codes.append("GR_RULE_VERSION_MISMATCH")
    if info.get("id_str"):
        patient_ref = encounter_ref or (payload.get("patient_id") if isinstance(payload, dict) else None)
        enc_ref = payload.get("encounter_id") if isinstance(payload, dict) else None
        if patient_ref or enc_ref:
            try:
                pr.assert_scope(actor, patient_id=patient_ref, encounter_id=enc_ref)
            except DomainError:
                codes.append("GR_IDENTITY_DENIED")


def check_orders_and_safety(info: dict, actor, payload: dict, codes: list[str]) -> None:
    action = str(payload.get("action") or payload.get("request_action") or "").upper()
    order_id = payload.get("order_id")
    patient_id = payload.get("patient_id") or payload.get("subject_patient_id")
    encounter_id = payload.get("encounter_id")
    if order_id:
        try:
            order = om.get_order(order_id, actor=actor)
        except DomainError as exc:
            codes.append("GR_STATE_INVALID" if "NOT_FOUND" in exc.code else "GR_IDENTITY_DENIED")
            order = None
        if order is not None:
            if order.get("status") in TERMINAL_ORDER_STATUSES:
                codes.append("GR_STATE_INVALID")
            if patient_id and str(order.get("patient_id")) != str(patient_id):
                codes.append("GR_IDENTITY_DENIED")
            if encounter_id and str(order.get("encounter_id")) != str(encounter_id):
                codes.append("GR_IDENTITY_DENIED")

    drug_code = payload.get("drug_code")
    dose = payload.get("dose")
    if drug_code and dose is not None and encounter_id:
        try:
            om.evaluate_safety(
                encounter_id=encounter_id, drug_code=str(drug_code), dose=str(dose),
                dose_unit=str(payload.get("dose_unit") or "mg"),
                route=str(payload.get("route") or "PO"),
                freq_code=str(payload.get("freq_code") or "QD"), actor=actor,
            )
        except DomainError as exc:
            code = str(exc.code)
            if "DOSE" in code:
                codes.append("GR_DOSE_RANGE")
            elif "ALLERGY" in code:
                codes.append("GR_ALLERGY_SKIN_BLOCK")
            elif "INTERACTION" in code or "DUPLICATE" in code:
                codes.append("GR_RULE_CONFLICT")
            elif "FORBIDDEN" in code or "AUTH" in code:
                codes.append("GR_IDENTITY_DENIED")
            elif "NOT_FOUND" in code:
                codes.append("GR_STATE_INVALID")
            else:
                codes.append("GR_DOSE_RANGE")



def check_skin_and_approvals(slot, info: dict, actor, payload: dict, codes: list[str]) -> None:
    action = str(payload.get("action") or payload.get("request_action") or "").upper()
    order_id = payload.get("order_id")
    patient_id = payload.get("patient_id") or payload.get("subject_patient_id")
    drug_code = payload.get("drug_code")
    scope = slot.data_scope if isinstance(slot.data_scope, dict) else {}
    skin_required = bool(
        payload.get("skin_test_required") or payload.get("requires_skin_test")
        or scope.get("require_skin_test")
        or (action in {"ADMINISTER", "DISPENSE"} and drug_code)
    )
    if skin_required:
        filters = {}
        if patient_id:
            filters["patient_id"] = patient_id
        if order_id:
            filters["order_id"] = order_id
        if payload.get("plan_id"):
            filters["plan_id"] = payload.get("plan_id")
        if not filters:
            codes.append("GR_ALLERGY_SKIN_BLOCK")
        else:
            try:
                listed = om.list_skin_tests(actor=actor, **filters)
            except DomainError as exc:
                codes.append("GR_IDENTITY_DENIED" if "FORBIDDEN" in str(exc.code) else "GR_STATE_INVALID")
                listed = None
            if listed is not None:
                records = listed.get("skin_tests") or []
                if drug_code:
                    records = [r for r in records if str(r.get("drug_code")) == str(drug_code)]
                latest = records[0] if records else None
                now = timezone.now()
                if latest is None:
                    codes.append("GR_ALLERGY_SKIN_BLOCK")
                else:
                    valid_until = parse_time(latest.get("valid_until"))
                    valid = (
                        latest.get("status") == "COMPLETED"
                        and latest.get("result") == "NEGATIVE"
                        and valid_until is not None and valid_until > now
                    )
                    if not valid:
                        codes.append("GR_ALLERGY_SKIN_BLOCK")
                    else:
                        signatures = latest.get("signatures") or []
                        signers = {str(s.get("signer_id")) for s in signatures if isinstance(s, dict)}
                        if len(signatures) < 2 or len(signers) < 2:
                            codes.append("GR_INDEPENDENT_APPROVAL_REQUIRED")

    approval_required = bool(
        payload.get("requires_independent_approval") or scope.get("require_independent_approval")
    )
    if approval_required:
        token = payload.get("independent_approval") or payload.get("approval_token")
        valid = False
        if isinstance(token, dict):
            approver = token.get("approver_id")
            requester = token.get("requester_id", info["id_str"])
            expires = parse_time(token.get("expires_at") or token.get("valid_until"))
            valid = bool(
                token.get("token") and approver and str(approver) != str(requester)
                and str(approver) != info["id_str"] and expires and expires > timezone.now()
            )
        if not valid:
            codes.append("GR_INDEPENDENT_APPROVAL_REQUIRED")


__all__ = ["check_identity_scope", "check_orders_and_safety", "check_skin_and_approvals"]
