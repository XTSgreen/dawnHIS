"""预交金充值、扣减、调整、余额校验与渠道通知服务。"""

from __future__ import annotations

from decimal import Decimal

from django.db import IntegrityError, transaction

from apps.kernel import facade as kernel

from ..models import (
    CashierShift, DepositAccount, DepositChannelNotify, DepositLedger,
)
from .common import (
    FINANCE_ROLES, assert_encounter_access, assert_patient_access, db_now,
    decimal_value, digest, error, require_roles, uuid_or_none, uuid_value,
)
from .deposit_common import (
    _data, account_dto, active_shift_id, check_existing_key, ledger_dto,
    post_ledger, resolve_account,
)

ZERO = Decimal("0.00")


def credit(cmd=None, **kwargs) -> dict:
    data = _data(cmd, kwargs)
    actor = data.get("actor")
    require_roles(actor, FINANCE_ROLES)
    amount = decimal_value(data.get("amount"), "0.01", field="预交金金额", positive=True,
                           code="BILL_DEPOSIT_AMOUNT_INVALID")
    channel = str(data.get("channel") or "").strip()[:64]
    channel_txn_no = str(data.get("channel_txn_no") or data.get("channel_txn") or "").strip()
    channel_txn_no = channel_txn_no[:160] if channel_txn_no else None
    key = str(data.get("idempotency_key") or "").strip()
    if not key and channel_txn_no:
        key = f"channel:{channel}:{channel_txn_no}"
    if not key:
        key = f"credit:{db_now().timestamp()}"
    key = key[:160]
    encounter_id = uuid_or_none(data.get("encounter_id"))
    shift_id = active_shift_id(actor, data.get("shift_id"))
    request_hash = digest({
        "direction": "CREDIT", "amount": str(amount), "channel": channel,
        "channel_txn_no": channel_txn_no or "",
        "account_id": str(data.get("account_id") or ""),
        "patient_id": str(data.get("patient_id") or ""),
        "encounter_id": str(encounter_id or ""),
    }, purpose="billing-deposit")
    pre = check_existing_key(key, request_hash, amount, "CREDIT", channel_txn_no)
    if pre is not None:
        return pre
    try:
        with transaction.atomic():
            if shift_id is not None and CashierShift.objects.filter(pk=shift_id).exists():
                kernel.lock_one(CashierShift, shift_id)
            account = resolve_account(actor, data, create=True, lock=True)
            again = check_existing_key(key, request_hash, amount, "CREDIT", channel_txn_no)
            if again is not None:
                return again
            if account.status == "FROZEN":
                error("BILL_DEPOSIT_ACCOUNT_FROZEN", "冻结账户禁止入账", 409)
            row, _state = post_ledger(
                account, direction="CREDIT", amount=amount, balance_delta=amount,
                key=key, request_hash=request_hash, channel=channel,
                channel_txn_no=channel_txn_no,
                encounter_id=encounter_id or account.encounter_id,
                shift_id=shift_id, reversal_of=uuid_or_none(data.get("reversal_of")),
                note=str(data.get("note") or data.get("reason") or ""), actor=actor,
            )
            return row
    except IntegrityError:
        existing = DepositLedger.objects.filter(idempotency_key=key).first()
        if existing is not None:
            return ledger_dto(existing, replayed=True)
        if channel_txn_no:
            existing = DepositLedger.objects.filter(
                channel=channel, channel_txn_no=channel_txn_no
            ).first()
            if existing is not None:
                return ledger_dto(existing, replayed=True)
        raise


def debit(cmd=None, **kwargs) -> dict:
    data = _data(cmd, kwargs)
    actor = data.get("actor")
    require_roles(actor, FINANCE_ROLES)
    amount = decimal_value(data.get("amount"), "0.01", field="预交金金额", positive=True,
                           code="BILL_DEPOSIT_AMOUNT_INVALID")
    encounter_id = uuid_or_none(data.get("encounter_id"))
    channel = str(data.get("channel") or "DEPOSIT").strip()[:64]
    channel_txn_no = str(data.get("channel_txn_no") or "").strip() or None
    key = str(data.get("idempotency_key") or "").strip() or (
        f"debit:{encounter_id or 'none'}:{db_now().timestamp()}"
    )[:160]
    shift_id = active_shift_id(actor, data.get("shift_id"))
    request_hash = digest({
        "direction": "DEBIT", "amount": str(amount),
        "account_id": str(data.get("account_id") or ""),
        "patient_id": str(data.get("patient_id") or ""),
        "encounter_id": str(encounter_id or ""),
    }, purpose="billing-deposit")
    pre = check_existing_key(key, request_hash, amount, "DEBIT", channel_txn_no)
    if pre is not None:
        return pre
    try:
        with transaction.atomic():
            if shift_id is not None and CashierShift.objects.filter(pk=shift_id).exists():
                kernel.lock_one(CashierShift, shift_id)
            account = resolve_account(actor, data, create=False, lock=True)
            if encounter_id is not None:
                encounter = assert_encounter_access(
                    encounter_id, actor, code="BILL_DEPOSIT_SCOPE_DENIED",
                )
                if str(encounter.get("patient_id")) != str(account.patient_id):
                    error("BILL_DEPOSIT_SOURCE_MISMATCH", "扣减就诊与账户患者不一致", 409)
                if account.encounter_id is not None and account.encounter_id != encounter_id:
                    error("BILL_DEPOSIT_SOURCE_MISMATCH", "扣减就诊与账户归属不一致", 409)
            elif account.encounter_id is not None:
                encounter_id = account.encounter_id
            if data.get("patient_id") and str(data.get("patient_id")) != str(account.patient_id):
                error("BILL_DEPOSIT_SOURCE_MISMATCH", "扣减患者与账户归属不一致", 409)
            again = check_existing_key(key, request_hash, amount, "DEBIT", channel_txn_no)
            if again is not None:
                return again
            if account.status == "FROZEN":
                error("BILL_DEPOSIT_ACCOUNT_FROZEN", "冻结账户禁止扣减", 409)
            if account.status == "CLOSED":
                error("BILL_DEPOSIT_ACCOUNT_CLOSED", "已销户账户不可扣减", 409)
            if account.balance < amount:
                error("BILL_DEPOSIT_OVERDRAFT", "预交金余额不足，禁止透支", 409,
                      {"balance": str(account.balance), "requested": str(amount)})
            row, _state = post_ledger(
                account, direction="DEBIT", amount=amount, balance_delta=-amount,
                key=key, request_hash=request_hash, channel=channel,
                channel_txn_no=channel_txn_no,
                encounter_id=encounter_id or account.encounter_id,
                shift_id=shift_id, reversal_of=uuid_or_none(data.get("reversal_of")),
                note=str(data.get("note") or data.get("reason") or ""), actor=actor,
            )
            return row
    except IntegrityError:
        existing = DepositLedger.objects.filter(idempotency_key=key).first()
        if existing is not None:
            return ledger_dto(existing, replayed=True)
        raise


def adjust(cmd=None, **kwargs) -> dict:
    data = _data(cmd, kwargs)
    actor = data.get("actor")
    require_roles(actor, FINANCE_ROLES)
    amount = decimal_value(data.get("amount"), "0.01", field="调整金额", nonzero=True,
                           code="BILL_DEPOSIT_AMOUNT_INVALID")
    key = str(data.get("idempotency_key") or "").strip() or (
        f"adjust:{db_now().timestamp()}"
    )[:160]
    encounter_id = uuid_or_none(data.get("encounter_id"))
    shift_id = active_shift_id(actor, data.get("shift_id"))
    request_hash = digest({
        "direction": "ADJUST", "amount": str(amount),
        "account_id": str(data.get("account_id") or ""),
        "reversal_of": str(data.get("reversal_of") or ""),
    }, purpose="billing-deposit")
    pre = check_existing_key(key, request_hash, abs(amount), "ADJUST", None)
    if pre is not None:
        return pre
    with transaction.atomic():
        if shift_id is not None and CashierShift.objects.filter(pk=shift_id).exists():
            kernel.lock_one(CashierShift, shift_id)
        account = resolve_account(actor, data, create=False, lock=True)
        again = check_existing_key(key, request_hash, abs(amount), "ADJUST", None)
        if again is not None:
            return again
        row, _state = post_ledger(
            account, direction="ADJUST", amount=amount, balance_delta=amount,
            key=key, request_hash=request_hash, channel=str(data.get("channel") or ""),
            channel_txn_no=None, encounter_id=encounter_id or account.encounter_id,
            shift_id=shift_id, reversal_of=uuid_or_none(data.get("reversal_of")),
            note=str(data.get("reason") or data.get("note") or "调整冲正"), actor=actor,
        )
        return row


def balance(account_id=None, *, patient_id=None, encounter_id=None, actor=None, **kwargs) -> dict:
    if isinstance(account_id, dict):
        data = dict(account_id)
        account_id = data.get("account_id")
        patient_id = data.get("patient_id", patient_id)
        encounter_id = data.get("encounter_id", encounter_id)
        actor = data.get("actor", actor)
    if account_id:
        row = DepositAccount.objects.filter(pk=uuid_value(account_id)).first()
    elif patient_id:
        qs = DepositAccount.objects.filter(patient_id=uuid_value(patient_id))
        if encounter_id:
            qs = qs.filter(encounter_id=uuid_value(encounter_id))
        row = qs.order_by("created_at").first()
    else:
        error("BILL_DEPOSIT_ACCOUNT_NOT_FOUND", "缺少预交金账户标识", 404)
    if row is None:
        error("BILL_DEPOSIT_ACCOUNT_NOT_FOUND", "预交金账户不存在", 404)
    if actor is not None:
        assert_patient_access(row.patient_id, actor, code="BILL_DEPOSIT_SCOPE_DENIED")
    latest = DepositLedger.objects.filter(account=row).order_by("-seq").first()
    if latest is not None:
        if int(latest.seq) != int(row.last_seq or 0) or latest.balance_after != row.balance:
            error("BILL_DEPOSIT_LEDGER_TAMPER", "账本汇总与账户余额不一致", 409)
    elif row.balance != ZERO or int(row.last_seq or 0) != 0:
        error("BILL_DEPOSIT_LEDGER_TAMPER", "账户无流水但余额非零", 409)
    return account_dto(row, available_balance=str(row.balance))


def handle_channel_notify(cmd=None, **kwargs) -> dict:
    data = _data(cmd, kwargs)
    if data.get("signature_verified") is False:
        error("BILL_DEPOSIT_NOTIFY_INVALID", "渠道通知验签失败", 401)
    channel = str(data.get("channel") or "").strip()
    txn_no = str(data.get("channel_txn_no") or "").strip()
    if not channel or not txn_no:
        error("BILL_DEPOSIT_NOTIFY_INVALID", "渠道通知缺少渠道或流水号", 401)
    raw_status = str(
        data.get("status") or data.get("provider_status") or "SUCCESS"
    ).strip().upper()
    if raw_status in ("PENDING", "UNKNOWN", "TIMEOUT", "404", "NOT_FOUND", "FAILED", "FAIL"):
        error("BILL_DEPOSIT_CHANNEL_UNKNOWN", "渠道结果未知，保持待确认不落账", 202,
              {"channel_status": raw_status})
    existing_notify = DepositChannelNotify.objects.filter(
        channel=channel, channel_txn_no=txn_no
    ).first()
    if existing_notify is not None and existing_notify.processed:
        result = dict(existing_notify.result_json or {})
        result["replayed"] = True
        return result
    payload = {
        "account_id": data.get("account_id"), "patient_id": data.get("patient_id"),
        "encounter_id": data.get("encounter_id"), "amount": data.get("amount"),
        "channel": channel, "channel_txn_no": txn_no,
        "idempotency_key": f"channel:{channel}:{txn_no}"[:160],
        "actor": data.get("actor"), "reason": "渠道充值通知",
    }
    result = credit(payload)
    now = db_now()
    amount = Decimal(str(result["amount"])) if result.get("amount") else ZERO
    if existing_notify is None:
        try:
            DepositChannelNotify.objects.create(
                channel=channel, channel_txn_no=txn_no,
                payload_hash=str(data.get("payload_hash") or ""),
                signature_verified=True, processed=True, amount=amount,
                result_json=result, received_at=now,
            )
        except IntegrityError:
            pass
    else:
        existing_notify.processed = True
        existing_notify.result_json = result
        existing_notify.save(update_fields=["processed", "result_json"])
    return result


# 兼容入口命名
credit_deposit = credit
debit_deposit = debit
adjust_deposit = adjust
deposit_balance = balance
