"""医保严格对账：原 settle_no 绑定、分项冲突拒绝、RECONCILED 永久终态。"""

from __future__ import annotations

from decimal import Decimal

from django.db import transaction

from apps.kernel import facade as kernel

from ..models import InsuranceSettlement, SettlementReconciliation
from .common import (
    FINANCE_ROLES, MONEY, db_now, decimal_value, emit_event, error, require_roles,
)
from .insurance_common import (
    _data, parse_amounts, record_late_for_settlement, settlement_dto,
)
from .channel_adapter import (
    parse_amount, require_verified_result, resolve_adapter,
)
from .recompute import recalculate_encounter_financial_state

ZERO = Decimal("0.00")


def reconcile_settlement(cmd=None, **kwargs) -> dict:
    data = _data(cmd, kwargs)
    actor = data.get("actor")
    require_roles(actor, FINANCE_ROLES)
    settle_no = str(data.get("settle_no") or "").strip()
    if not settle_no:
        error("BILL_SETTLE_NO_MISMATCH", "对账必须提供原 settle_no", 409)
    row = InsuranceSettlement.objects.filter(settle_no=settle_no).first()
    if row is None:
        error("BILL_SETTLE_NO_MISMATCH", "对账 settle_no 与本地记录不一致", 409)
    if row.status == "RECONCILED":
        error("BILL_SETTLE_TERMINAL", "已 RECONCILED 结算不得重对账覆盖", 409)
    if row.status != "ACCEPTED":
        error("INS_ILLEGAL_TRANSITION", "仅 ACCEPTED 结算可对账", 409)
    adapter = resolve_adapter(data)
    verified = require_verified_result(
        data, adapter, "verify_insurance_result", row, purpose="insurance-reconcile",
    )
    if verified is None:
        error(
            "BILL_CHANNEL_CREDENTIAL_REQUIRED",
            "对账必须提供受信渠道适配器结果或有效签名凭据",
            401,
        )
    now = db_now()
    pending_error = None
    result_extra = {}
    with transaction.atomic():
        locked = kernel.lock_one(InsuranceSettlement, row.pk)
        if locked.status == "RECONCILED":
            pending_error = ("BILL_SETTLE_TERMINAL", "已 RECONCILED 结算不得覆盖", 409, None)
        elif locked.status != "ACCEPTED":
            pending_error = ("INS_ILLEGAL_TRANSITION", "仅 ACCEPTED 结算可对账", 409, None)
        else:
            if locked.channel_trade_no and verified.channel_ref and                     verified.channel_ref != locked.channel_trade_no:
                error("BILL_SETTLE_NO_MISMATCH", "对账渠道流水号与原结算不一致", 409)
            if not verified.channel_ref:
                error("INS_CHANNEL_TRADE_NO_REQUIRED", "对账缺少渠道交易流水号", 409)
            parsed = None
            if any(k in data for k in (
                "fund_pay", "fund_amount", "personal_account_pay", "account_amount",
                "self_pay", "cash_amount", "other_pay", "other_amount",
                "breakdown", "total_amount", "amount",
            )):
                total, fund, account, self_pay, other, bd = parse_amounts(
                    data, required_total=False,
                )
                if total != locked.total_amount:
                    error("BILL_SETTLE_NO_MISMATCH", "对账总额或分项与本地结算冲突", 409,
                          {"expected_total": str(locked.total_amount),
                           "actual_total": str(total)})
                if (
                    fund != locked.fund_pay or account != locked.personal_account_pay
                    or self_pay != locked.self_pay or other != locked.other_pay
                ):
                    error("BILL_SETTLE_NO_MISMATCH", "对账分项金额与本地结算冲突", 409)
                parsed = (total, fund, account, self_pay, other, bd)
            actual = verified.amount
            if actual is None:
                actual = parse_amount(data.get("actual_amount", data.get("provider_amount")))
            batch_no = str(data.get("batch_no") or f"BATCH-{now.strftime('%Y%m%d')}")[:128]
            terminal_ok = verified.status in ("SUCCESS", "ACCEPTED")
            if not terminal_ok or actual is None:
                SettlementReconciliation.objects.get_or_create(
                    batch_no=batch_no, settle_no=locked.settle_no,
                    defaults={
                        "expected_amount": locked.total_amount,
                        "actual_amount": actual if actual is not None else ZERO,
                        "variance_amount": ZERO,
                        "result": "UNRESOLVED",
                    },
                )
                pending_error = (
                    "INS_RECONCILE_PENDING_CONFIRM",
                    "缺少渠道终态或明确渠道金额，保持待确认，严禁以本地金额冒充渠道金额",
                    409,
                    {"expected": str(locked.total_amount),
                     "channel_amount": str(actual) if actual is not None else None,
                     "channel_status": verified.status},
                )
            elif actual != locked.total_amount:
                SettlementReconciliation.objects.get_or_create(
                    batch_no=batch_no, settle_no=locked.settle_no,
                    defaults={
                        "expected_amount": locked.total_amount,
                        "actual_amount": actual,
                        "variance_amount": (actual - locked.total_amount).quantize(MONEY),
                        "result": "VARIANCE",
                    },
                )
                pending_error = (
                    "INS_RECONCILE_VARIANCE", "渠道对账金额与本地不一致，转差异调整", 409,
                    {"expected": str(locked.total_amount), "actual": str(actual)},
                )
            else:
                locked.status = "RECONCILED"
                locked.reconciled_at = now
                locked.version = int(locked.version or 0) + 1
                locked.updated_at = now
                locked.save(update_fields=["status", "reconciled_at", "version", "updated_at"])
                SettlementReconciliation.objects.get_or_create(
                    batch_no=batch_no, settle_no=locked.settle_no,
                    defaults={
                        "expected_amount": locked.total_amount,
                        "actual_amount": actual,
                        "variance_amount": ZERO,
                        "result": "MATCH",
                    },
                )
                recalculate_encounter_financial_state(
                    locked.encounter_id, trigger_event_id=locked.pk, actor=None, emit=False,
                )
                emitted, _late = record_late_for_settlement(
                    locked, reason_code="LATE_RECONCILIATION", txn_id=locked.settle_no,
                    amount=locked.total_amount, actor=actor,
                )
                emit_event(
                    actor, stream_type="encounter", stream_id=str(locked.encounter_id),
                    event_type="SettlementChanged",
                    payload={"settlement_id": str(locked.pk), "settle_no": locked.settle_no,
                             "status": locked.status, "batch_no": batch_no,
                             "late_attribution": emitted},
                    action="BILLING_SETTLEMENT_RECONCILED",
                    resource_type="insurance_settlement", resource_id=str(locked.pk),
                    detail={"batch_no": batch_no, "status": locked.status,
                            "late_attribution": emitted},
                )
                result_extra = {
                    "reconciliation": {
                        "batch_no": batch_no, "settle_no": locked.settle_no,
                        "result": "MATCH", "expected_amount": str(locked.total_amount),
                        "actual_amount": str(actual), "variance_amount": "0.00",
                    },
                    "late_attribution": emitted,
                    "breakdown": parsed[5] if parsed else locked.breakdown,
                }
    if pending_error is not None:
        code, message, status, detail = pending_error
        error(code, message, status, detail)
    row.refresh_from_db()
    return settlement_dto(row, **result_extra)
