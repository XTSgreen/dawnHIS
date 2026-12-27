"""退款申请、独立幂等键、累计防超退与冻结释放服务。"""

from __future__ import annotations

from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Q

from apps.kernel import facade as kernel

from ..models import ChargeItem, InsuranceSettlement, RefundFreeze, RefundTransaction
from .common import (
    FINANCE_ROLES, assert_encounter_access, actor_id, db_now, decimal_value, digest,
    emit_event, error, require_roles, uuid_or_none,
)
from .recompute import recalculate_encounter_financial_state
from .refund_common import (
    BLOCKING_STATUSES, ZERO, _active_shift_id, _assert_no_local_voucher, _data,
    _lock_refund_and_parents, _parse_breakdown, _resolve_original, _same_request,
    refund_dto,
)


def request_refund(cmd=None, **kwargs) -> dict:
    data = _data(cmd, kwargs)
    actor = data.get("actor")
    require_roles(actor, FINANCE_ROLES)
    _assert_no_local_voucher(data)
    key = str(
        data.get("refund_idempotency_key") or data.get("idempotency_key") or ""
    ).strip()
    if not key:
        error("BILL_REFUND_KEY_REQUIRED", "退款必须携带独立 refund_idempotency_key", 422)
    key = key[:160]
    amount = decimal_value(data.get("amount", data.get("refund_amount")), "0.01",
                           field="退款金额", positive=True,
                           code="BILL_REFUND_EXCEEDS_PAYABLE")
    breakdown = _parse_breakdown(data.get("breakdown", data.get("amount_breakdown")), amount)
    qty = decimal_value(data.get("qty", 0), "0.0001", field="退款数量") if data.get("qty") not in (None, "") else Decimal("0.0000")
    if qty < Decimal("0.0000"):
        error("INVALID_REQUEST_422", "退款数量不得为负", 422)
    origin = _resolve_original(data)
    encounter_id = origin["encounter_id"]
    if encounter_id is not None:
        try:
            assert_encounter_access(encounter_id, actor)
        except Exception as exc:
            if hasattr(exc, "code") and exc.code == "BILL_SCOPE_DENIED":
                error("BILL_REFUND_SCOPE_DENIED", "跨患者/跨就诊退款被拒绝", 403)
            raise
    request_hash = digest({
        "original_txn_no": origin["original_txn_no"],
        "charge_item_id": str(origin["charge"].pk) if origin["charge"] else "",
        "settlement_id": str(origin["settlement"].pk) if origin["settlement"] else "",
        "amount": str(amount),
        "breakdown": breakdown,
        "qty": str(qty),
    }, purpose="billing-refund")
    existing = RefundTransaction.objects.filter(refund_idempotency_key=key).first()
    if existing is not None:
        if not _same_request(existing, request_hash, amount, origin["original_txn_no"]):
            error("BILL_REFUND_KEY_REUSED", "退款幂等键已用于不同请求", 409)
        return refund_dto(existing, replayed=True)
    request_no = str(data.get("refund_request_no") or "").strip() or (
        f"RF-{db_now().strftime('%Y%m%d%H%M%S%f')}"
    )
    request_no = request_no[:160]
    now = db_now()
    try:
        with transaction.atomic():
            charge = origin["charge"]
            settlement = origin["settlement"]
            if charge is not None:
                charge = kernel.lock_one(ChargeItem, charge.pk)
            if settlement is not None:
                settlement = kernel.lock_one(InsuranceSettlement, settlement.pk)
            again = RefundTransaction.objects.filter(refund_idempotency_key=key).first()
            if again is not None:
                if not _same_request(again, request_hash, amount, origin["original_txn_no"]):
                    error("BILL_REFUND_KEY_REUSED", "退款幂等键已用于不同请求", 409)
                return refund_dto(again, replayed=True)
            query = Q(original_txn_no=origin["original_txn_no"])
            if charge is not None:
                query = Q(charge_item_id=charge.pk) | query
            if settlement is not None:
                query = Q(settlement_id=settlement.pk) | query
            blocking = list(
                RefundTransaction.objects.filter(query, status__in=BLOCKING_STATUSES)
                .exclude(refund_idempotency_key=key)
            )
            if charge is not None:
                if charge.status == "VOID":
                    error("BILL_REFUND_EXCEEDS_PAYABLE", "已作废费用不可退款", 409)
                cap = charge.amount
            elif settlement is not None:
                cap = settlement.total_amount
            else:
                cap = origin["ledger"].amount
            occupied = sum((row.amount for row in blocking), ZERO)
            if occupied + amount > cap:
                error("BILL_REFUND_EXCEEDS_PAYABLE", "累计退款与在途冻结超过可退余额", 409,
                      {"payable": str(cap), "occupied": str(occupied),
                       "requested": str(amount)})
            row = RefundTransaction.objects.create(
                charge_item_id=charge.pk if charge is not None else None,
                settlement_id=settlement.pk if settlement is not None else None,
                encounter_id=encounter_id,
                original_txn_no=origin["original_txn_no"],
                original_type=origin["original_type"],
                refund_request_no=request_no,
                refund_idempotency_key=key,
                amount=amount,
                qty=qty,
                breakdown=breakdown,
                reason=str(data.get("reason") or ""),
                status="REQUESTED",
                channel=str(data.get("channel") or ""),
                provider_voucher_kind=str(data.get("provider_voucher_kind") or ""),
                request_hash=request_hash,
                shift_id=_active_shift_id(actor, data.get("shift_id")),
                requested_by=actor_id(actor),
                version=1,
                created_at=now,
                updated_at=now,
            )
            RefundFreeze.objects.create(
                original_txn_no=origin["original_txn_no"],
                charge_item_id=row.charge_item_id,
                settlement_id=row.settlement_id,
                refund=row,
                amount=amount,
                status="FROZEN",
                version=1,
            )
            state = None
            if encounter_id is not None:
                state = recalculate_encounter_financial_state(
                    encounter_id, trigger_event_id=row.pk, actor=None, emit=False,
                )
            emit_event(
                actor, stream_type="encounter", stream_id=str(encounter_id or row.pk),
                event_type="RefundRequested",
                payload={"refund_id": str(row.pk), "amount": str(row.amount),
                         "status": row.status, "original_txn_no": row.original_txn_no},
                action="BILLING_REFUND_REQUESTED",
                resource_type="refund_transaction", resource_id=str(row.pk),
                detail={"amount": str(row.amount), "freeze": "FROZEN"},
            )
            return refund_dto(row, state=state)
    except IntegrityError:
        again = RefundTransaction.objects.filter(refund_idempotency_key=key).first()
        if again is not None:
            if not _same_request(again, request_hash, amount, origin["original_txn_no"]):
                error("BILL_REFUND_KEY_REUSED", "退款幂等键已用于不同请求", 409)
            return refund_dto(again, replayed=True)
        raise


def freeze_release(cmd=None, **kwargs) -> dict:
    if isinstance(cmd, str) and "refund_id" not in kwargs and "id" not in kwargs:
        kwargs = {**kwargs, "refund_id": cmd}
        cmd = None
    data = _data(cmd, kwargs)
    actor = data.get("actor")
    require_roles(actor, FINANCE_ROLES)
    refund_id = data.get("refund_id") or data.get("id")
    if not refund_id:
        error("BILL_REFUND_ORIGINAL_NOT_FOUND", "缺少退款交易标识", 404)
    result_holder = None
    with transaction.atomic():
        row = _lock_refund_and_parents(refund_id)
        if row.status == "SUCCESS":
            error("BILL_REFUND_TERMINAL_SUCCESS", "已成功退款不可释放冻结或回退", 409)
        freeze = RefundFreeze.objects.filter(refund=row).first()
        if freeze is None or freeze.status != "FROZEN":
            return refund_dto(row, replayed=True)
        now = db_now()
        freeze.status = "RELEASED"
        freeze.version = int(freeze.version or 0) + 1
        freeze.updated_at = now
        freeze.save(update_fields=["status", "version", "updated_at"])
        if row.status in ("REQUESTED", "SUBMITTED", "UNKNOWN", "RECONCILING"):
            row.status = "FAILED"
            row.version = int(row.version or 0) + 1
            row.updated_at = now
            row.save(update_fields=["status", "version", "updated_at"])
        if row.encounter_id:
            recalculate_encounter_financial_state(
                row.encounter_id, trigger_event_id=row.pk, actor=None, emit=False,
            )
        emit_event(
            actor, stream_type="encounter", stream_id=str(row.encounter_id or row.pk),
            event_type="RefundFreezeReleased",
            payload={"refund_id": str(row.pk), "freeze_state": "RELEASED",
                     "status": row.status},
            action="BILLING_REFUND_FREEZE_RELEASED",
            resource_type="refund_transaction", resource_id=str(row.pk),
            detail={"reason": str(data.get("reason") or "")},
        )
        result_holder = refund_dto(row, freeze_state="RELEASED")
    return result_holder


def get_refund(refund_id, *, actor=None) -> dict:
    row = None
    key = uuid_or_none(refund_id)
    if key is not None:
        row = RefundTransaction.objects.filter(pk=key).first()
    if row is None:
        row = RefundTransaction.objects.filter(refund_request_no=str(refund_id)).first()
    if row is None:
        error("BILL_REFUND_ORIGINAL_NOT_FOUND", "退款交易不存在", 404)
    if actor is not None and row.encounter_id:
        assert_encounter_access(row.encounter_id, actor, code="BILL_REFUND_SCOPE_DENIED")
    return refund_dto(row)


def list_refunds(*, charge_item_id=None, encounter_id=None, actor=None, limit=100) -> dict:
    from .common import uuid_value

    qs = RefundTransaction.objects.all()
    if charge_item_id:
        qs = qs.filter(charge_item_id=uuid_value(charge_item_id))
    if encounter_id:
        enc = uuid_value(encounter_id)
        if actor is not None:
            assert_encounter_access(enc, actor, code="BILL_REFUND_SCOPE_DENIED")
        qs = qs.filter(encounter_id=enc)
    rows = list(qs.order_by("-created_at")[: max(1, min(int(limit), 500))])
    return {"count": len(rows), "items": [refund_dto(row) for row in rows]}


from .refund_external import query_refund, reconcile_refund, submit_refund  # noqa: E402

request = request_refund
submit = submit_refund
query = query_refund
reconcile = query_refund
