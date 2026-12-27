"""就诊财务状态统一全量重算（唯一公式，禁止增量改数）。"""

from __future__ import annotations

from decimal import Decimal

from django.db import transaction
from django.db.models import Q

from apps.patient_resource import facade as pr
from dawn_his.exceptions import DomainError

from ..models import (
    ChargeItem, DepositAccount, DepositLedger, EncounterFinancialState,
    EncounterFinancialStateHistory, InsuranceSettlement, RefundTransaction,
)
from .common import (
    MONEY, assert_encounter_access, db_now, emit_event, error, uuid_or_none, uuid_value,
)

ZERO = Decimal("0.00")
VALID_CHARGE_STATUSES = ("POSTED", "INVOICED", "SETTLED")


def state_dto(row: EncounterFinancialState | None, encounter_id=None) -> dict:
    if row is None:
        return {
            "encounter_id": str(encounter_id or ""),
            "total_charge": "0.00",
            "total_refund": "0.00",
            "total_settled_insurance": "0.00",
            "deposit_balance": "0.00",
            "patient_payable": "0.00",
            "outstanding": "0.00",
            "has_refunded_drug_items": False,
            "status": "UNSETTLED",
            "calc_version": 0,
            "version": 0,
            "source_watermark": 0,
            "last_trigger_event_id": "",
            "updated_at": None,
        }
    return {
        "encounter_id": str(row.encounter_id),
        "total_charge": str(row.total_charge.quantize(MONEY)),
        "total_refund": str(row.total_refund.quantize(MONEY)),
        "total_settled_insurance": str(row.total_settled_insurance.quantize(MONEY)),
        "deposit_balance": str(row.deposit_balance.quantize(MONEY)),
        "patient_payable": str(row.patient_payable.quantize(MONEY)),
        "outstanding": str(row.outstanding.quantize(MONEY)),
        "has_refunded_drug_items": bool(row.has_refunded_drug_items),
        "status": row.status,
        "calc_version": int(row.calc_version or 0),
        "version": int(row.version or 0),
        "source_watermark": int(row.source_watermark or 0),
        "last_trigger_event_id": str(row.last_trigger_event_id or ""),
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _sum_amounts(rows, attr="amount") -> Decimal:
    total = ZERO
    for row in rows:
        total += Decimal(str(getattr(row, attr) or 0))
    return total.quantize(MONEY)


def compute_financial_snapshot(encounter_id) -> dict:
    """纯确定性全量聚合：仅从已提交事实源推导投影。"""
    enc = uuid_value(encounter_id, code="BILL_RECOMPUTE_ENCOUNTER_NOT_FOUND", status=404)
    charges = list(
        ChargeItem.objects.filter(encounter_id=enc)
        .only("id", "amount", "status", "charge_kind")
    )
    valid = [row for row in charges if row.status in VALID_CHARGE_STATUSES]
    total_charge = _sum_amounts(valid)
    settled_charge_total = _sum_amounts(
        [row for row in valid if row.status == "SETTLED"]
    )
    charge_ids = [row.id for row in charges]
    refund_qs = RefundTransaction.objects.filter(
        Q(encounter_id=enc) | Q(charge_item_id__in=charge_ids)
    )
    successful_refunds = list(refund_qs.filter(status="SUCCESS"))
    total_refund = _sum_amounts(successful_refunds)
    settlements = list(
        InsuranceSettlement.objects.filter(
            encounter_id=enc, status__in=("ACCEPTED", "RECONCILED")
        ).only("total_amount")
    )
    total_settled = _sum_amounts(settlements, "total_amount")
    refunded_charge_ids = set()
    for row in successful_refunds:
        if row.charge_item_id is not None:
            refunded_charge_ids.add(row.charge_item_id)
        linked = uuid_or_none(row.original_txn_no)
        if linked is not None:
            refunded_charge_ids.add(linked)
    deposit_balance = ZERO
    account_ids = set(
        DepositAccount.objects.filter(encounter_id=enc).values_list("id", flat=True)
    )
    account_ids.update(
        DepositLedger.objects.filter(encounter_id=enc).values_list("account_id", flat=True)
    )
    for account in DepositAccount.objects.filter(pk__in=account_ids).only("id", "balance"):
        deposit_balance += Decimal(str(account.balance or 0))
        latest = (
            DepositLedger.objects.filter(account_id=account.id)
            .order_by("-seq").only("balance_after").first()
        )
        latest_balance = Decimal(str(latest.balance_after)) if latest else ZERO
        if latest_balance != Decimal(str(account.balance or 0)):
            error("BILL_DEPOSIT_LEDGER_TAMPER", "预交金账本汇总与账户余额不一致", 409)
    deposit_balance = deposit_balance.quantize(MONEY)
    net_charge = max(total_charge - total_refund, ZERO)
    paid_by_charge = min(
        settled_charge_total, max(net_charge - total_settled, ZERO),
    ).quantize(MONEY)
    patient_payable = max(
        net_charge - total_settled - paid_by_charge, ZERO,
    ).quantize(MONEY)
    outstanding = max(patient_payable - deposit_balance, ZERO).quantize(MONEY)
    coverage = (
        total_settled + paid_by_charge + deposit_balance + total_refund
    ).quantize(MONEY)
    if total_charge == ZERO and total_refund == ZERO:
        status = "UNSETTLED"
    elif coverage >= total_charge:
        if total_charge > ZERO and (total_settled + paid_by_charge + deposit_balance) > net_charge:
            status = "OVERPAID"
        else:
            status = "SETTLED"
    elif coverage > ZERO:
        status = "PARTIAL"
    else:
        status = "UNSETTLED"
    drug_ids = {
        row.id for row in charges
        if row.charge_kind == "DRUG" and row.status != "VOID"
    }
    has_refunded_drug = bool(refunded_charge_ids & drug_ids)
    return {
        "total_charge": total_charge,
        "total_refund": total_refund,
        "total_settled_insurance": total_settled,
        "deposit_balance": deposit_balance,
        "patient_payable": patient_payable,
        "outstanding": outstanding,
        "has_refunded_drug_items": has_refunded_drug,
        "status": status,
    }


def recalculate_encounter_financial_state(
    encounter_id,
    trigger_event_id=None,
    *,
    actor=None,
    source_watermark=None,
    force: bool = False,
    emit: bool = True,
) -> dict:
    enc = uuid_value(encounter_id, code="BILL_RECOMPUTE_ENCOUNTER_NOT_FOUND", status=404)
    try:
        if actor is None:
            pr.get_encounter_billing_ref(str(enc))
        else:
            pr.get_encounter_billing_ref(str(enc), actor=actor)
    except DomainError as exc:
        if exc.status_code == 403 or "FORBIDDEN" in str(exc.code):
            error("BILL_SCOPE_DENIED", "无权触发/查看该就诊财务重算", 403)
        error("BILL_RECOMPUTE_ENCOUNTER_NOT_FOUND", "就诊不存在", 404)
    trigger_text = str(trigger_event_id or "")
    with transaction.atomic():
        row = (
            EncounterFinancialState.objects.select_for_update()
            .filter(encounter_id=enc).first()
        )
        incoming_wm = None if source_watermark is None else int(source_watermark)
        if (
            row is not None and not force and incoming_wm is not None
            and incoming_wm <= int(row.source_watermark or 0)
        ):
            data = state_dto(row)
            data["stale"] = True
            return data
        snapshot = compute_financial_snapshot(enc)
        now = db_now()
        if row is None:
            next_calc = 1
            next_wm = incoming_wm if incoming_wm is not None else next_calc
            row = EncounterFinancialState.objects.create(
                encounter_id=enc,
                calc_version=next_calc,
                version=next_calc,
                source_watermark=max(next_wm, next_calc),
                last_trigger_event_id=trigger_text,
                **snapshot,
            )
        else:
            next_calc = int(row.calc_version or 0) + 1
            next_wm = max(
                int(row.source_watermark or 0) + 1,
                incoming_wm if incoming_wm is not None else 0,
                next_calc,
            )
            for name, value in snapshot.items():
                setattr(row, name, value)
            row.calc_version = next_calc
            row.version = next_calc
            row.source_watermark = next_wm
            row.last_trigger_event_id = trigger_text
            row.updated_at = now
            row.save()
        EncounterFinancialStateHistory.objects.create(
            encounter_id=enc,
            calc_version=next_calc,
            result_snapshot=state_dto(row),
            source_watermark=int(row.source_watermark or 0),
            trigger_event_id=trigger_text,
            calculated_at=now,
        )
        data = state_dto(row)
        data["stale"] = False
        if emit:
            emit_event(
                actor,
                stream_type="billing_financial_state",
                stream_id=str(enc),
                event_type="EncounterFinancialStateChanged",
                payload=data,
                action="BILLING_RECOMPUTE",
                resource_type="encounter_financial_state",
                resource_id=str(enc),
                detail={"calc_version": next_calc, "trigger_event_id": trigger_text},
            )
        return data


def recompute_encounter(encounter_id, trigger_event_id=None, **kwargs) -> dict:
    return recalculate_encounter_financial_state(
        encounter_id, trigger_event_id, **kwargs
    )


def get_state(encounter_id, *, actor=None) -> dict:
    enc = uuid_value(encounter_id, code="BILL_RECOMPUTE_ENCOUNTER_NOT_FOUND", status=404)
    if actor is not None:
        assert_encounter_access(enc, actor)
    else:
        assert_encounter_access(enc)
    row = EncounterFinancialState.objects.filter(encounter_id=enc).first()
    return state_dto(row, enc)


def list_needs_recompute(*, limit: int = 100) -> list[dict]:
    rows = EncounterFinancialState.objects.order_by("updated_at")[: max(1, min(int(limit), 500))]
    return [state_dto(row) for row in rows]
