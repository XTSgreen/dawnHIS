"""退款公共服务：DTO、分项校验、原交易归属、父行锁与外部结果解析。"""

from __future__ import annotations

from decimal import Decimal

from django.db.models import Q

from apps.kernel import facade as kernel

from ..models import (
    CashierShift, ChargeItem, DepositLedger, InsuranceSettlement, RefundFreeze,
    RefundTransaction,
)
from .common import (
    MONEY, actor_id, decimal_value, digest, error, uuid_or_none,
)

ZERO = Decimal("0.00")
ACTIVE_REFUND_STATUSES = ("REQUESTED", "SUBMITTED", "UNKNOWN", "RECONCILING")
BLOCKING_STATUSES = ("SUCCESS", "REQUESTED", "SUBMITTED", "UNKNOWN", "RECONCILING")
SUCCESS_WORDS = {"SUCCESS", "SUCCEEDED", "OK", "COMPLETED", "DONE"}
FAIL_WORDS = {"FAILED", "FAIL", "REJECTED", "DECLINED", "ERROR"}
UNKNOWN_WORDS = {
    "", "UNKNOWN", "PENDING", "PROCESSING", "RECONCILING", "TIMEOUT", "NOT_FOUND",
    "404", "5XX", "NETWORK_ERROR", "ETIMEDOUT",
}


def _data(cmd, kwargs):
    if isinstance(cmd, dict):
        merged = dict(cmd)
        merged.update(kwargs)
        return merged
    if isinstance(cmd, str):
        merged = dict(kwargs)
        if "refund_id" not in merged and "id" not in merged and "refund_request_no" not in merged:
            merged["refund_id"] = cmd
        return merged
    return dict(kwargs)


def refund_dto(row: RefundTransaction, **extra) -> dict:
    freeze = RefundFreeze.objects.filter(refund=row).first()
    data = {
        "refund_id": str(row.pk),
        "id": str(row.pk),
        "charge_item_id": str(row.charge_item_id) if row.charge_item_id else None,
        "settlement_id": str(row.settlement_id) if row.settlement_id else None,
        "encounter_id": str(row.encounter_id) if row.encounter_id else None,
        "original_txn_no": row.original_txn_no,
        "original_type": row.original_type,
        "refund_request_no": row.refund_request_no,
        "refund_idempotency_key": row.refund_idempotency_key,
        "amount": str(row.amount),
        "qty": str(row.qty),
        "breakdown": row.breakdown or {},
        "status": row.status,
        "channel": row.channel,
        "channel_refund_no": row.channel_refund_no,
        "channel_voucher_hash": row.channel_voucher_hash,
        "provider_status": row.provider_status,
        "provider_voucher_kind": row.provider_voucher_kind,
        "reason": row.reason,
        "freeze_state": freeze.status if freeze else None,
        "freeze_amount": str(freeze.amount) if freeze else None,
        "shift_id": str(row.shift_id) if row.shift_id else None,
        "version": int(row.version or 0),
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }
    data.update(extra)
    return data


def _parse_breakdown(value, amount: Decimal) -> dict:
    if value is None or value == {}:
        return {"self_pay": str(amount)}
    if not isinstance(value, dict) or not value:
        error("BILL_REFUND_BREAKDOWN_INVALID", "退款分项必须为非空对象", 422)
    total = Decimal("0.00")
    normalized = {}
    for key, raw in value.items():
        try:
            part = decimal_value(raw, "0.01", field=f"退款分项 {key}",
                                 code="BILL_REFUND_BREAKDOWN_INVALID")
        except Exception:
            error("BILL_REFUND_BREAKDOWN_INVALID", "退款分项金额非法", 422)
        if part < ZERO:
            error("BILL_REFUND_BREAKDOWN_INVALID", "退款分项不得为负", 422)
        normalized[str(key)] = str(part)
        total += part
    if total.quantize(MONEY) != amount:
        error("BILL_REFUND_BREAKDOWN_INVALID", "退款分项之和必须等于退款总额", 422)
    return normalized


def _assert_no_local_voucher(data: dict):
    values = [
        data.get("channel_refund_no"), data.get("provider_voucher_kind"),
        data.get("voucher_kind"), data.get("voucher_no"),
    ]
    resp = data.get("channel_response")
    if isinstance(resp, dict):
        values.extend([resp.get("channel_refund_no"), resp.get("provider_voucher_kind"),
                       resp.get("voucher_kind")])
    for value in values:
        if value and "LOCAL-REF" in str(value).upper():
            error("BILL_REFUND_LOCAL_VOUCHER_FORBIDDEN",
                  "禁止生成或使用 LOCAL-REF 本地退款成功凭证", 409)


def _resolve_original(data: dict) -> dict:
    charge = None
    settlement = None
    ledger = None
    charge_id = uuid_or_none(data.get("charge_item_id") or data.get("charge_id"))
    settlement_id = uuid_or_none(data.get("settlement_id"))
    original_txn_no = str(
        data.get("original_txn_no") or data.get("original_transaction_no") or ""
    ).strip()
    if charge_id is not None:
        charge = ChargeItem.objects.filter(pk=charge_id).first()
        if charge is None:
            error("BILL_REFUND_ORIGINAL_NOT_FOUND", "原费用交易不存在", 404)
    if settlement_id is not None:
        settlement = InsuranceSettlement.objects.filter(pk=settlement_id).first()
        if settlement is None:
            error("BILL_REFUND_ORIGINAL_NOT_FOUND", "原结算交易不存在", 404)
    if charge is None and settlement is None and original_txn_no:
        candidate = uuid_or_none(original_txn_no)
        if candidate is not None:
            charge = ChargeItem.objects.filter(pk=candidate).first()
        if charge is None:
            settlement = InsuranceSettlement.objects.filter(settle_no=original_txn_no).first()
        if charge is None and settlement is None:
            query = Q(channel_txn_no=original_txn_no)
            if candidate is not None:
                query = Q(pk=candidate) | query
            ledger = DepositLedger.objects.filter(query).first()
            if ledger is not None:
                return {
                    "charge": None, "settlement": None, "ledger": ledger,
                    "encounter_id": ledger.encounter_id,
                    "original_txn_no": original_txn_no,
                    "original_type": "DEPOSIT",
                }
        if charge is None and settlement is None:
            error("BILL_REFUND_ORIGINAL_NOT_FOUND", "原交易不存在或不在授权范围", 404)
    if charge is None and settlement is None:
        error("BILL_REFUND_ORIGINAL_NOT_FOUND", "缺少原交易标识", 404)
    encounter_id = charge.encounter_id if charge is not None else settlement.encounter_id
    if charge is not None and settlement is not None and charge.encounter_id != settlement.encounter_id:
        error("BILL_REFUND_SCOPE_DENIED", "原费用与原结算归属不一致", 403)
    if not original_txn_no:
        original_txn_no = str(charge.pk) if charge is not None else settlement.settle_no
    original_type = str(data.get("original_type") or (
        "CHARGE" if charge is not None else "INSURANCE_SETTLEMENT"
    )).upper()
    return {
        "charge": charge, "settlement": settlement, "ledger": None,
        "encounter_id": encounter_id, "original_txn_no": original_txn_no[:160],
        "original_type": original_type[:32],
    }


def _active_shift_id(actor, explicit=None):
    if explicit:
        return uuid_or_none(explicit)
    aid = actor_id(actor)
    if aid is None:
        return None
    row = CashierShift.objects.filter(
        cashier_id=aid, status="OPEN"
    ).order_by("-opened_at").first()
    return row.pk if row is not None else None


def _same_request(existing: RefundTransaction, request_hash: str, amount: Decimal,
                  original_txn_no: str) -> bool:
    if existing.request_hash:
        return existing.request_hash == request_hash
    return existing.amount == amount and existing.original_txn_no == original_txn_no


def _lock_refund_and_parents(refund_id):
    key = uuid_or_none(refund_id)
    row = None
    if key is not None:
        row = RefundTransaction.objects.filter(pk=key).first()
    if row is None:
        row = RefundTransaction.objects.filter(refund_request_no=str(refund_id)).first()
    if row is None:
        error("BILL_REFUND_ORIGINAL_NOT_FOUND", "退款交易不存在", 404)
    if row.charge_item_id and ChargeItem.objects.filter(pk=row.charge_item_id).exists():
        kernel.lock_one(ChargeItem, row.charge_item_id)
    if row.settlement_id and InsuranceSettlement.objects.filter(pk=row.settlement_id).exists():
        kernel.lock_one(InsuranceSettlement, row.settlement_id)
    return kernel.lock_one(RefundTransaction, row.pk)


def _extract_external(data: dict):
    base = {}
    for container in ("channel_response", "external_result", "provider_result", "callback"):
        if isinstance(data.get(container), dict):
            base.update(data[container])
    for container in ("channel_result", "external_status", "channel_status",
                      "provider_status", "status", "result"):
        raw_container = data.get(container)
        if isinstance(raw_container, dict):
            base.update(raw_container)
        elif raw_container is not None and not isinstance(raw_container, dict):
            base[container] = raw_container
    for name in (
        "provider_status", "channel_status", "external_status", "status", "result",
        "http_status", "status_code", "channel_code", "provider_code", "code",
        "timeout", "timed_out", "network_error", "error", "error_code",
        "channel_refund_no", "provider_voucher_kind", "voucher_kind",
        "signature_verified", "amount",
    ):
        if name in data:
            base[name] = data[name]
    has_result = any(name in base for name in (
        "provider_status", "channel_status", "external_status", "status", "result",
        "http_status", "status_code", "channel_code", "provider_code", "code",
        "timeout", "timed_out", "network_error", "error", "error_code",
    ))
    raw = str(
        base.get("provider_status") or base.get("channel_status")
        or base.get("external_status") or base.get("status") or base.get("result")
        or base.get("channel_code") or base.get("provider_code") or base.get("code")
        or base.get("error_code") or base.get("error") or ""
    ).strip().upper()
    if raw in ("NONE", "NULL"):
        raw = ""
    http_status = base.get("http_status", base.get("status_code"))
    try:
        http_int = int(http_status) if http_status not in (None, "") else None
    except (TypeError, ValueError):
        http_int = None
    timeout = bool(base.get("timeout")) or bool(base.get("timed_out")) or bool(base.get("network_error"))
    if http_int == 404 or raw in ("404", "NOT_FOUND"):
        return has_result, "UNKNOWN", "HTTP_404", base
    if timeout or raw in ("TIMEOUT", "ETIMEDOUT"):
        return has_result, "UNKNOWN", "TIMEOUT", base
    if http_int is not None and (http_int >= 500 or http_int == 408):
        return has_result, "UNKNOWN", f"HTTP_{http_int}", base
    if raw in SUCCESS_WORDS:
        return has_result, "SUCCESS", raw or "SUCCESS", base
    if raw in FAIL_WORDS:
        return has_result, "FAILED", raw, base
    if not has_result:
        return False, None, "", base
    return True, "UNKNOWN", raw or "UNKNOWN", base
