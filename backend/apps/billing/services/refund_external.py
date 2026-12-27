"""渠道外部退款结果确认、404/超时/失败守卫与权威成功落账。"""

from __future__ import annotations

from django.db import transaction

from apps.kernel import facade as kernel

from ..models import CashierShift, RefundFreeze, RefundTransaction
from .channel_adapter import (
    parse_amount, require_verified_result, resolve_adapter,
)
from .common import (
    FINANCE_ROLES, db_now, decimal_value, digest, emit_event, error,
    require_roles,
)
from .recompute import recalculate_encounter_financial_state
from .refund_common import (
    _assert_no_local_voucher, _data, _extract_external, _lock_refund_and_parents,
    refund_dto,
)


def _apply_success(row: RefundTransaction, actor, base: dict, raw_status: str):
    _assert_no_local_voucher(base)
    if base.get("signature_verified") is False:
        error("INS_CALLBACK_SIGNATURE_INVALID", "退款成功结果未验签", 401)
    channel_no = str(base.get("channel_refund_no") or "").strip()
    if not channel_no:
        error("BILL_REFUND_LOCAL_VOUCHER_FORBIDDEN", "缺少权威渠道退款单号", 409)
    if "LOCAL-REF" in channel_no.upper():
        error("BILL_REFUND_LOCAL_VOUCHER_FORBIDDEN", "禁止 LOCAL-REF 伪造成果", 409)
    if row.channel_refund_no and row.channel_refund_no != channel_no:
        error("BILL_REFUND_CHANNEL_NO_MISMATCH", "渠道退款单号与原受理单号不一致", 409)
    if base.get("amount") in (None, ""):
        error("BILL_CHANNEL_AMOUNT_REQUIRED", "渠道退款成功结果缺少退款金额", 409)
    reported = decimal_value(base.get("amount"), "0.01", field="渠道退款金额")
    if reported != row.amount:
        error("BILL_REFUND_EXCEEDS_PAYABLE", "渠道退款金额与申请不一致", 409)
    now = db_now()
    row.status = "SUCCESS"
    row.channel_refund_no = channel_no[:160]
    row.provider_status = raw_status or "SUCCESS"
    row.channel_voucher_hash = digest({
        "refund_request_no": row.refund_request_no,
        "channel_refund_no": channel_no,
        "amount": str(row.amount),
        "payload": base,
    }, purpose="billing-refund-voucher")
    row.last_query_at = now
    row.version = int(row.version or 0) + 1
    row.updated_at = now
    row.save(update_fields=[
        "status", "channel_refund_no", "provider_status", "channel_voucher_hash",
        "last_query_at", "version", "updated_at",
    ])
    freeze = RefundFreeze.objects.filter(refund=row).first()
    if freeze is not None and freeze.status == "FROZEN":
        freeze.status = "CAPTURED"
        freeze.version = int(freeze.version or 0) + 1
        freeze.updated_at = now
        freeze.save(update_fields=["status", "version", "updated_at"])
    state = None
    if row.encounter_id:
        state = recalculate_encounter_financial_state(
            row.encounter_id, trigger_event_id=row.pk, actor=None, emit=False,
        )
    late = None
    if row.shift_id:
        shift = CashierShift.objects.filter(pk=row.shift_id).first()
        if shift is not None and shift.status in ("CLOSED", "RECONCILED"):
            from .shift_late import record_late_if_needed
            _created, late = record_late_if_needed(
                txn_type="REFUND", txn_id=str(row.pk), shift_id=shift,
                amount=row.amount, reason_code="FIRST_INFLIGHT_CROSS_CLOSE",
                actor=actor, emit=False,
            )
    emit_event(
        actor, stream_type="encounter", stream_id=str(row.encounter_id or row.pk),
        event_type="RefundSucceeded",
        payload={"refund_id": str(row.pk), "amount": str(row.amount),
                 "status": row.status, "channel_refund_no": row.channel_refund_no,
                 "late_attribution": late},
        action="BILLING_REFUND_SUCCEEDED",
        resource_type="refund_transaction", resource_id=str(row.pk),
        detail={"amount": str(row.amount), "channel_refund_no": row.channel_refund_no,
                "late_attribution": late},
    )
    return refund_dto(row, state=state, late_attribution=late)


def _apply_non_success(row: RefundTransaction, kind: str, provider_status: str,
                       actor, raw: dict, *, emit=True) -> dict:
    now = db_now()
    freeze = RefundFreeze.objects.filter(refund=row).first()
    if kind == "FAILED":
        row.status = "FAILED"
        if freeze is not None and freeze.status == "FROZEN":
            freeze.status = "RELEASED"
            freeze.version = int(freeze.version or 0) + 1
            freeze.updated_at = now
            freeze.save(update_fields=["status", "version", "updated_at"])
    elif kind == "PENDING":
        row.status = "RECONCILING"
    else:
        row.status = "RECONCILING" if row.status == "RECONCILING" else "UNKNOWN"
    row.provider_status = provider_status[:64]
    row.last_query_at = now
    row.version = int(row.version or 0) + 1
    row.updated_at = now
    row.save(update_fields=["status", "provider_status", "last_query_at", "version", "updated_at"])
    state = None
    if row.encounter_id:
        state = recalculate_encounter_financial_state(
            row.encounter_id, trigger_event_id=row.pk, actor=None, emit=False,
        )
    if emit:
        emit_event(
            actor, stream_type="encounter", stream_id=str(row.encounter_id or row.pk),
            event_type="RefundUnknown" if kind == "UNKNOWN" else "RefundFailed",
            payload={"refund_id": str(row.pk), "status": row.status,
                     "provider_status": row.provider_status},
            action="BILLING_REFUND_UNKNOWN" if kind == "UNKNOWN" else "BILLING_REFUND_FAILED",
            resource_type="refund_transaction", resource_id=str(row.pk),
            detail={"provider_status": row.provider_status},
        )
    return refund_dto(row, state=state, code="BILL_EXTERNAL_UNKNOWN")


def _bind_refund_result(row: RefundTransaction, result, data: dict) -> None:
    raw = result.raw or {}
    claimed = str(
        raw.get("original_txn_no") or raw.get("refund_request_no")
        or data.get("original_txn_no") or data.get("refund_request_no") or ""
    ).strip()
    if claimed and claimed not in {row.refund_request_no, row.original_txn_no, str(row.pk)}:
        error("BILL_REFUND_ORIGINAL_MISMATCH", "渠道结果未绑定原退款交易", 409)
    if result.amount is not None and result.amount != row.amount:
        error("BILL_REFUND_EXCEEDS_PAYABLE", "渠道退款金额与申请不一致", 409)


def _result_base(result) -> dict:
    raw = dict(result.raw or {})
    base = {
        **raw,
        "signature_verified": True,
        "channel_refund_no": result.channel_ref,
        "provider_status": result.status,
    }
    if result.amount is not None:
        base["amount"] = str(result.amount)
    return base


def _apply_verified_result(row, actor, result, *, data: dict):
    _bind_refund_result(row, result, data)
    status = result.status
    if status == "SUCCESS":
        if not result.channel_ref:
            error("BILL_REFUND_LOCAL_VOUCHER_FORBIDDEN", "缺少权威渠道退款单号", 409)
        return _apply_success(row, actor, _result_base(result), "SUCCESS"), None
    if status == "FAILED":
        return _apply_non_success(
            row, "FAILED", "FAILED", actor, _result_base(result),
        ), "FAILED"
    if status in ("ACCEPTED", "PENDING"):
        if status == "ACCEPTED" and not result.channel_ref:
            error("BILL_REFUND_CHANNEL_REF_REQUIRED", "渠道受理结果缺少受理单号", 409)
        now = db_now()
        row.status = "SUBMITTED" if status == "ACCEPTED" else "RECONCILING"
        if result.channel_ref:
            row.channel_refund_no = result.channel_ref[:160]
        row.provider_status = status[:64]
        if data.get("channel"):
            row.channel = str(data.get("channel"))[:64]
        row.last_query_at = now
        row.version = int(row.version or 0) + 1
        row.updated_at = now
        row.save(update_fields=[
            "status", "channel_refund_no", "provider_status", "channel",
            "last_query_at", "version", "updated_at",
        ])
        emit_event(
            actor, stream_type="encounter", stream_id=str(row.encounter_id or row.pk),
            event_type="RefundSubmitted" if status == "ACCEPTED" else "RefundUnknown",
            payload={"refund_id": str(row.pk), "amount": str(row.amount),
                     "status": row.status, "channel_refund_no": row.channel_refund_no},
            action="BILLING_REFUND_SUBMITTED" if status == "ACCEPTED" else "BILLING_REFUND_UNKNOWN",
            resource_type="refund_transaction", resource_id=str(row.pk),
            detail={"amount": str(row.amount), "channel_refund_no": row.channel_refund_no,
                    "provider_status": row.provider_status},
        )
        return refund_dto(row), None if status == "ACCEPTED" else "UNKNOWN"
    return _apply_non_success(
        row, "UNKNOWN", status or "UNKNOWN", actor, _result_base(result),
    ), "UNKNOWN"


def submit_refund(cmd=None, **kwargs) -> dict:
    data = _data(cmd, kwargs)
    actor = data.get("actor")
    require_roles(actor, FINANCE_ROLES)
    _assert_no_local_voucher(data)
    refund_id = data.get("refund_id") or data.get("id") or data.get("refund_request_no")
    if not refund_id:
        error("BILL_REFUND_ORIGINAL_NOT_FOUND", "缺少退款交易标识", 404)
    adapter = resolve_adapter(data)
    pending_unknown = False
    pending_failed = False
    result_holder = None
    with transaction.atomic():
        row = _lock_refund_and_parents(refund_id)
        if row.status == "SUCCESS":
            return refund_dto(row, replayed=True, terminal=True)
        if row.status == "FAILED":
            error("BILL_REFUND_FAILED_NO_RETRY", "FAILED 退款不可原地改成功，需新流程新键", 409)
        verified = require_verified_result(
            data, adapter, "submit_refund", row, purpose="refund-submit",
        )
        if verified is None:
            # 未配置外部网关/受信适配器时保持待确认（PENDING），绝不伪造成功。
            return refund_dto(row, pending=True, provider_status="PENDING")
        if data.get("channel"):
            row.channel = str(data.get("channel"))[:64]
        result_holder, outcome = _apply_verified_result(row, actor, verified, data=data)
        pending_unknown = outcome in ("UNKNOWN",)
        pending_failed = outcome == "FAILED"
    if pending_unknown or pending_failed:
        error("BILL_EXTERNAL_UNKNOWN",
              "外部退款渠道结果未知/失败，保持非成功态等待权威确认", 202,
              {"refund": result_holder})
    return result_holder


def query_refund(cmd=None, **kwargs) -> dict:
    data = _data(cmd, kwargs)
    actor = data.get("actor")
    require_roles(actor, FINANCE_ROLES)
    _assert_no_local_voucher(data)
    refund_id = data.get("refund_id") or data.get("id") or data.get("refund_request_no")
    if not refund_id:
        error("BILL_REFUND_ORIGINAL_NOT_FOUND", "缺少退款交易标识", 404)
    adapter = resolve_adapter(data)
    pending_unknown = False
    pending_failed = False
    result_holder = None
    with transaction.atomic():
        row = _lock_refund_and_parents(refund_id)
        if row.status == "SUCCESS":
            return refund_dto(row, terminal=True, replayed=True)
        if row.status == "FAILED":
            verified_pre = require_verified_result(
                data, adapter, "query_refund", row, purpose="refund-query",
            )
            if verified_pre is not None and verified_pre.status == "SUCCESS":
                error("BILL_REFUND_FAILED_NO_RETRY", "FAILED 退款不可原地改成功", 409)
            return refund_dto(row, replayed=True)
        verified = require_verified_result(
            data, adapter, "query_refund", row, purpose="refund-query",
        )
        if verified is None:
            return refund_dto(row, replayed=True)
        result_holder, outcome = _apply_verified_result(row, actor, verified, data=data)
        pending_unknown = outcome == "UNKNOWN"
        pending_failed = outcome == "FAILED"
    if pending_unknown or pending_failed:
        error("BILL_EXTERNAL_UNKNOWN",
              "渠道查询未返回终态或返回失败，严禁降级为本地成功凭证", 202,
              {"refund": result_holder})
    return result_holder


reconcile_refund = query_refund
