"""预交金公共服务：账户解析、幂等摘要、串行流水追加与事件。"""

from __future__ import annotations

from decimal import Decimal

from django.db import IntegrityError, transaction

from apps.kernel import facade as kernel

from ..models import CashierShift, DepositAccount, DepositLedger
from .common import (
    MONEY, actor_id, assert_encounter_access, assert_patient_access, db_now, digest,
    emit_event, error, uuid_or_none,
)
from .recompute import recalculate_encounter_financial_state

ZERO = Decimal("0.00")


def _data(cmd, kwargs):
    if isinstance(cmd, dict):
        merged = dict(cmd)
        merged.update(kwargs)
        return merged
    if isinstance(cmd, str):
        merged = dict(kwargs)
        if "account_id" not in merged:
            merged["account_id"] = cmd
        return merged
    return dict(kwargs)


def ledger_dto(row: DepositLedger, **extra) -> dict:
    data = {
        "ledger_id": str(row.pk),
        "id": str(row.pk),
        "account_id": str(row.account_id),
        "seq": int(row.seq),
        "direction": row.direction,
        "amount": str(row.amount),
        "balance_after": str(row.balance_after),
        "balance": str(row.balance_after),
        "idempotency_key": row.idempotency_key,
        "channel": row.channel,
        "channel_txn_no": row.channel_txn_no,
        "encounter_id": str(row.encounter_id) if row.encounter_id else None,
        "shift_id": str(row.shift_id) if row.shift_id else None,
        "reversal_of": str(row.reversal_of) if row.reversal_of else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }
    data.update(extra)
    return data


def account_dto(row: DepositAccount, **extra) -> dict:
    data = {
        "account_id": str(row.pk),
        "id": str(row.pk),
        "patient_id": str(row.patient_id),
        "encounter_id": str(row.encounter_id) if row.encounter_id else None,
        "balance": str(row.balance),
        "available_balance": str(row.balance),
        "last_seq": int(row.last_seq or 0),
        "status": row.status,
        "version": int(row.version or 0),
    }
    data.update(extra)
    return data


def active_shift_id(actor, explicit=None):
    if explicit:
        return uuid_or_none(explicit)
    aid = actor_id(actor)
    if aid is None:
        return None
    row = CashierShift.objects.filter(
        cashier_id=aid, status="OPEN"
    ).order_by("-opened_at").first()
    return row.pk if row is not None else None


def check_existing_key(key: str, request_hash: str, amount, direction: str,
                       channel_txn_no: str | None, replayed: bool = True):
    existing = DepositLedger.objects.filter(idempotency_key=key).first()
    if existing is None:
        return None
    same = (
        existing.request_hash == request_hash if existing.request_hash
        else (
            existing.amount == amount and existing.direction == direction
            and (existing.channel_txn_no or None) == (channel_txn_no or None)
        )
    )
    if not same:
        error("BILL_DEPOSIT_DUPLICATE_KEY", "预交金幂等键已被不同载荷占用", 409,
              {"existing_ledger_id": str(existing.pk)})
    return ledger_dto(existing, replayed=replayed, duplicate_key=True)


def resolve_account(actor, data: dict, *, create: bool, lock: bool):
    account_id = uuid_or_none(data.get("account_id"))
    if account_id is not None:
        row = DepositAccount.objects.filter(pk=account_id).first()
        if row is None:
            error("BILL_DEPOSIT_ACCOUNT_NOT_FOUND", "预交金账户不存在", 404)
        if actor is not None:
            assert_patient_access(row.patient_id, actor, code="BILL_DEPOSIT_SCOPE_DENIED")
        if lock:
            row = DepositAccount.objects.select_for_update().get(pk=row.pk)
        return row
    patient_id = uuid_or_none(data.get("patient_id"))
    if patient_id is None:
        error("BILL_DEPOSIT_ACCOUNT_NOT_FOUND", "缺少预交金账户或患者标识", 404)
    encounter_id = uuid_or_none(data.get("encounter_id"))
    if actor is not None:
        assert_patient_access(patient_id, actor, code="BILL_DEPOSIT_SCOPE_DENIED")
    if encounter_id is not None:
        encounter = assert_encounter_access(encounter_id, actor,
                                            code="BILL_DEPOSIT_SCOPE_DENIED")
        if str(encounter.get("patient_id")) != str(patient_id):
            error("BILL_DEPOSIT_SOURCE_MISMATCH", "扣减/入账就诊与患者归属不一致", 409)
    row = DepositAccount.objects.filter(
        patient_id=patient_id, encounter_id=encounter_id
    ).first()
    if row is None and create:
        try:
            with transaction.atomic():
                row = DepositAccount.objects.create(
                    patient_id=patient_id, encounter_id=encounter_id, balance=ZERO,
                    last_seq=0, status="ACTIVE", version=1,
                )
        except IntegrityError:
            row = DepositAccount.objects.filter(
                patient_id=patient_id, encounter_id=encounter_id
            ).first()
    if row is None:
        error("BILL_DEPOSIT_ACCOUNT_NOT_FOUND", "预交金账户不存在", 404)
    if lock:
        row = DepositAccount.objects.select_for_update().get(pk=row.pk)
    return row


def post_ledger(account: DepositAccount, *, direction: str, amount: Decimal,
                balance_delta: Decimal, key: str, request_hash: str,
                channel: str, channel_txn_no: str | None, encounter_id,
                shift_id, reversal_of, note: str, actor):
    if account.status == "CLOSED":
        error("BILL_DEPOSIT_ACCOUNT_CLOSED", "已销户账户不可交易", 409)
    if channel_txn_no:
        dup = DepositLedger.objects.filter(
            channel=channel, channel_txn_no=channel_txn_no
        ).first()
        if dup is not None:
            if dup.amount == amount and dup.direction == direction:
                return ledger_dto(dup, replayed=True, duplicate_key=True), None
            error("BILL_DEPOSIT_DUPLICATE_KEY", "渠道流水号重复且金额不一致", 409)
    new_balance = (account.balance + balance_delta).quantize(MONEY)
    if new_balance < ZERO:
        error("BILL_DEPOSIT_OVERDRAFT", "预交金余额不足，禁止透支", 409,
              {"balance": str(account.balance), "requested": str(amount)})
    seq = int(account.last_seq or 0) + 1
    old_version = int(account.version or 0)
    now = db_now()
    updated = DepositAccount.objects.filter(pk=account.pk, version=old_version).update(
        balance=new_balance, last_seq=seq, version=old_version + 1, updated_at=now,
    )
    if updated != 1:
        error("BILL_DEPOSIT_LEDGER_TAMPER", "账户并发版本冲突", 409)
    account.balance = new_balance
    account.last_seq = seq
    account.version = old_version + 1
    row = DepositLedger.objects.create(
        account=account, seq=seq, direction=direction, amount=amount,
        balance_after=new_balance, idempotency_key=key, request_hash=request_hash,
        channel=channel, channel_txn_no=channel_txn_no or None,
        encounter_id=encounter_id, shift_id=shift_id, reversal_of=reversal_of,
        note=note, created_by=actor_id(actor), created_at=now,
    )
    state = None
    enc = encounter_id or account.encounter_id
    if enc is not None:
        state = recalculate_encounter_financial_state(
            enc, trigger_event_id=row.pk, actor=None, emit=False,
        )
    emit_event(
        actor, stream_type="deposit_account", stream_id=str(account.pk),
        event_type="DepositChanged",
        payload={"ledger_id": str(row.pk), "account_id": str(account.pk),
                 "direction": direction, "amount": str(amount),
                 "balance_after": str(new_balance), "seq": seq,
                 "state_version": state.get("calc_version") if state else None},
        action=f"BILLING_DEPOSIT_{direction}",
        resource_type="deposit_ledger", resource_id=str(row.pk),
        detail={"direction": direction, "amount": str(amount),
                "balance_after": str(new_balance), "seq": seq},
    )
    return ledger_dto(row, state=state), state
