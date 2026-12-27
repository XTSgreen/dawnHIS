"""医保结算公共 DTO、分项严格校验、资格核验、草稿与迟到归属辅助。"""

from __future__ import annotations

from decimal import Decimal

from django.db import transaction

from apps.kernel import facade as kernel

from ..models import CashierShift, InsuranceSettlement
from .common import (
    FINANCE_ROLES, MONEY, actor_id, assert_encounter_access, assert_patient_access,
    db_now, decimal_value, digest, emit_event, error, require_roles, uuid_or_none,
    uuid_value,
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
        if "settle_no" not in merged:
            merged["settle_no"] = cmd
        return merged
    return dict(kwargs)


def settlement_dto(row: InsuranceSettlement, **extra) -> dict:
    data = {
        "settlement_id": str(row.pk),
        "id": str(row.pk),
        "encounter_id": str(row.encounter_id),
        "patient_id": str(row.patient_id) if row.patient_id else None,
        "settle_no": row.settle_no,
        "external_request_no": row.external_request_no,
        "status": row.status,
        "total_amount": str(row.total_amount),
        "amount": str(row.total_amount),
        "fund_pay": str(row.fund_pay),
        "fund_amount": str(row.fund_pay),
        "personal_account_pay": str(row.personal_account_pay),
        "account_amount": str(row.personal_account_pay),
        "self_pay": str(row.self_pay),
        "cash_amount": str(row.self_pay),
        "other_pay": str(row.other_pay),
        "other_amount": str(row.other_pay),
        "breakdown": row.breakdown or {},
        "channel_version": int(row.channel_version or 0),
        "channel_trade_no": row.channel_trade_no,
        "version": int(row.version or 0),
        "submitted_at": row.submitted_at.isoformat() if row.submitted_at else None,
        "accepted_at": row.accepted_at.isoformat() if row.accepted_at else None,
        "reconciled_at": row.reconciled_at.isoformat() if row.reconciled_at else None,
    }
    data.update(extra)
    return data


def parse_amounts(data: dict, *, required_total: bool = False):
    breakdown_in = data.get("breakdown")
    bd = breakdown_in if isinstance(breakdown_in, dict) else {}
    fund_raw = data.get("fund_pay", data.get("fund_amount", bd.get("fund_pay")))
    acct_raw = data.get(
        "personal_account_pay",
        data.get("account_amount", bd.get("personal_account_pay")),
    )
    self_raw = data.get("self_pay", data.get("cash_amount", bd.get("self_pay")))
    other_raw = data.get("other_pay", data.get("other_amount", bd.get("other_pay", 0)))
    fund = decimal_value(fund_raw if fund_raw is not None else 0, "0.01",
                         field="统筹支付", code="INS_BREAKDOWN_SUM_MISMATCH")
    account = decimal_value(acct_raw if acct_raw is not None else 0, "0.01",
                            field="个人账户支付", code="INS_BREAKDOWN_SUM_MISMATCH")
    self_pay = decimal_value(self_raw if self_raw is not None else 0, "0.01",
                             field="个人现金支付", code="INS_BREAKDOWN_SUM_MISMATCH")
    other = decimal_value(other_raw if other_raw is not None else 0, "0.01",
                          field="其他支付", code="INS_BREAKDOWN_SUM_MISMATCH")
    if min(fund, account, self_pay, other) < ZERO:
        error("INS_BREAKDOWN_SUM_MISMATCH", "分项金额不得为负", 422)
    component_sum = (fund + account + self_pay + other).quantize(MONEY)
    total_raw = data.get("total_amount", data.get("amount"))
    if total_raw is None:
        if required_total and component_sum <= ZERO:
            error("INS_BREAKDOWN_SUM_MISMATCH", "结算总额必须大于 0", 422)
        total = component_sum
    else:
        total = decimal_value(total_raw, "0.01", field="结算总额",
                              code="INS_BREAKDOWN_SUM_MISMATCH")
    if component_sum != total:
        error(
            "INS_BREAKDOWN_SUM_MISMATCH", "分项金额之和必须严格等于结算总额", 422,
            {"component_sum": str(component_sum), "total_amount": str(total)},
        )
    if total <= ZERO:
        error("INS_BREAKDOWN_SUM_MISMATCH", "结算总额必须大于 0", 422)
    breakdown = {
        "fund_pay": str(fund), "personal_account_pay": str(account),
        "self_pay": str(self_pay), "other_pay": str(other), "total_amount": str(total),
    }
    return total, fund, account, self_pay, other, breakdown


def validate_eligibility(cmd=None, **kwargs) -> dict:
    data = _data(cmd, kwargs)
    actor = data.get("actor")
    patient_id = data.get("patient_id")
    encounter_id = data.get("encounter_id")
    if encounter_id:
        encounter = assert_encounter_access(encounter_id, actor,
                                            code="INS_ELIGIBILITY_INVALID")
        patient_id = patient_id or encounter.get("patient_id")
    if not patient_id:
        error("INS_ELIGIBILITY_INVALID", "缺少医保资格核验患者标识", 422)
    patient = assert_patient_access(patient_id, actor, code="INS_ELIGIBILITY_INVALID")
    identifier = data.get("insurance_no") or data.get("identifier") or data.get("id_no")
    id_type = data.get("id_type") or "INSURANCE"
    valid_until = data.get("valid_until")
    if valid_until:
        from django.utils import timezone
        from django.utils.dateparse import parse_datetime

        moment = parse_datetime(str(valid_until))
        if moment is not None and timezone.now() > moment:
            error("INS_ELIGIBILITY_INVALID", "医保资格已过期", 422)
    if data.get("eligible") is False:
        error("INS_ELIGIBILITY_INVALID", "医保资格不可结算", 422)
    return {
        "eligible": True,
        "valid": True,
        "patient_id": str(patient.get("patient_id") or patient_id),
        "encounter_id": str(encounter_id) if encounter_id else None,
        "insurance_no": str(identifier or f"{id_type}:{patient.get('patient_id')}"),
        "id_type": str(id_type),
        "validated_at": db_now().isoformat(),
    }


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


def create_draft(cmd=None, **kwargs) -> dict:
    data = _data(cmd, kwargs)
    actor = data.get("actor")
    require_roles(actor, FINANCE_ROLES)
    encounter_id = uuid_value(data.get("encounter_id"))
    assert_encounter_access(encounter_id, actor)
    total, fund, account, self_pay, other, breakdown = parse_amounts(data)
    settle_no = str(data.get("settle_no") or "").strip() or (
        f"ST-{encounter_id.hex[:12]}-{db_now().timestamp()}"
    )
    external_no = str(data.get("external_request_no") or "").strip() or f"EXT-{settle_no}"
    request_hash = digest({
        "encounter_id": str(encounter_id), "total_amount": str(total),
        "fund_pay": str(fund), "personal_account_pay": str(account),
        "self_pay": str(self_pay), "other_pay": str(other),
    }, purpose="billing-settlement")
    if InsuranceSettlement.objects.filter(settle_no=settle_no).exists() or \
            InsuranceSettlement.objects.filter(external_request_no=external_no).exists():
        error("BILL_SETTLE_NO_MISMATCH", "结算号或外部请求号已存在", 409)
    with transaction.atomic():
        row = InsuranceSettlement.objects.create(
            encounter_id=encounter_id,
            patient_id=uuid_or_none(data.get("patient_id")),
            settle_no=settle_no[:128],
            external_request_no=external_no[:128],
            status="DRAFT",
            total_amount=total,
            fund_pay=fund,
            personal_account_pay=account,
            self_pay=self_pay,
            other_pay=other,
            breakdown=breakdown,
            request_hash=request_hash,
            shift_id=active_shift_id(actor, data.get("shift_id")),
            version=1,
            created_at=db_now(),
            updated_at=db_now(),
        )
        recalculate_encounter_financial_state(
            encounter_id, trigger_event_id=row.pk, actor=None, emit=False,
        )
        emit_event(
            actor, stream_type="encounter", stream_id=str(encounter_id),
            event_type="SettlementChanged",
            payload={"settlement_id": str(row.pk), "settle_no": row.settle_no,
                     "status": row.status, "total_amount": str(row.total_amount)},
            action="BILLING_SETTLEMENT_DRAFT",
            resource_type="insurance_settlement", resource_id=str(row.pk),
            detail={"settle_no": row.settle_no},
        )
        return settlement_dto(row)


def validate_callback_amounts(row: InsuranceSettlement, data: dict):
    if not any(k in data for k in (
        "fund_pay", "fund_amount", "personal_account_pay", "account_amount",
        "self_pay", "cash_amount", "other_pay", "other_amount", "breakdown",
    )):
        return
    total, fund, account, self_pay, other, _bd = parse_amounts(data, required_total=False)
    if (
        total != row.total_amount or fund != row.fund_pay
        or account != row.personal_account_pay or self_pay != row.self_pay
        or other != row.other_pay
    ):
        error("BILL_SETTLE_NO_MISMATCH", "回调分项金额与本地结算冲突", 409)


def record_late_for_settlement(row: InsuranceSettlement, *, reason_code: str,
                               txn_id: str, amount: Decimal, actor=None):
    if row.shift_id is None:
        return False, None
    shift = CashierShift.objects.filter(pk=row.shift_id).first()
    if shift is None or shift.status not in ("CLOSED", "RECONCILED"):
        return False, None
    from .shift_late import record_late_if_needed
    return record_late_if_needed(
        txn_type="INSURANCE_SETTLEMENT", txn_id=txn_id, shift_id=shift,
        amount=amount, reason_code=reason_code, actor=actor, emit=False,
    )
