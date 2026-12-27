"""医保结算提交、回调去重与终态保护服务。"""

from __future__ import annotations

from django.db import IntegrityError, transaction

from apps.kernel import facade as kernel

from ..models import InsuranceSettlement, InsuranceSettlementCallback, SettlementReconciliation
from .common import (
    FINANCE_ROLES, assert_encounter_access, db_now, digest, emit_event, error,
    require_roles, uuid_or_none, uuid_value,
)
from .insurance_common import (
    _data, active_shift_id, parse_amounts, record_late_for_settlement,
    settlement_dto, validate_callback_amounts,
)
from .channel_adapter import (
    parse_amount, require_verified_result, resolve_adapter,
)
from .recompute import recalculate_encounter_financial_state


def submit_settlement(cmd=None, **kwargs) -> dict:
    data = _data(cmd, kwargs)
    actor = data.get("actor")
    require_roles(actor, FINANCE_ROLES)
    encounter_id = uuid_value(data.get("encounter_id"))
    assert_encounter_access(encounter_id, actor)
    total, fund, account, self_pay, other, breakdown = parse_amounts(
        data, required_total=True,
    )
    settle_no = str(data.get("settle_no") or "").strip()
    if not settle_no:
        settle_no = f"ST-{encounter_id.hex[:12]}-{db_now().strftime('%Y%m%d%H%M%S%f')}"
    settle_no = settle_no[:128]
    external_no = str(data.get("external_request_no") or "").strip() or f"EXT-{settle_no}"
    external_no = external_no[:128]
    request_hash = digest({
        "encounter_id": str(encounter_id), "total_amount": str(total),
        "fund_pay": str(fund), "personal_account_pay": str(account),
        "self_pay": str(self_pay), "other_pay": str(other),
    }, purpose="billing-settlement")
    now = db_now()
    existing = InsuranceSettlement.objects.filter(settle_no=settle_no).first()
    if existing is None:
        by_ext = InsuranceSettlement.objects.filter(external_request_no=external_no).first()
        if by_ext is not None:
            error("BILL_SETTLE_NO_MISMATCH", "外部请求号已绑定其他结算单", 409,
                  {"settle_no": by_ext.settle_no})
        try:
            with transaction.atomic():
                row = InsuranceSettlement.objects.create(
                    encounter_id=encounter_id,
                    patient_id=uuid_or_none(data.get("patient_id")),
                    settle_no=settle_no,
                    external_request_no=external_no,
                    status="SUBMITTED",
                    total_amount=total,
                    fund_pay=fund,
                    personal_account_pay=account,
                    self_pay=self_pay,
                    other_pay=other,
                    breakdown=breakdown,
                    request_hash=request_hash,
                    shift_id=active_shift_id(actor, data.get("shift_id")),
                    submitted_at=now,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
                recalculate_encounter_financial_state(
                    encounter_id, trigger_event_id=row.pk, actor=None, emit=False,
                )
                emit_event(
                    actor, stream_type="encounter", stream_id=str(encounter_id),
                    event_type="SettlementChanged",
                    payload={"settlement_id": str(row.pk), "settle_no": row.settle_no,
                             "status": row.status, "total_amount": str(row.total_amount)},
                    action="BILLING_SETTLEMENT_SUBMITTED",
                    resource_type="insurance_settlement", resource_id=str(row.pk),
                    detail={"settle_no": row.settle_no,
                            "external_request_no": row.external_request_no},
                )
                return settlement_dto(row)
        except IntegrityError:
            again = InsuranceSettlement.objects.filter(settle_no=settle_no).first()
            if again is None:
                error("BILL_SETTLE_NO_MISMATCH", "结算号或外部请求号冲突", 409)
            existing = again
        except Exception as exc:
            if isinstance(exc, IntegrityError):
                error("BILL_SETTLE_NO_MISMATCH", "结算号或外部请求号冲突", 409)
            raise
    if existing is not None:
        if existing.status == "RECONCILED":
            if existing.external_request_no == external_no and \
                    (existing.request_hash in ("", request_hash)):
                return settlement_dto(existing, replayed=True)
            error("BILL_SETTLE_TERMINAL", "已对账终态结算严禁覆盖", 409)
        if (
            existing.external_request_no != external_no
            or (existing.request_hash and existing.request_hash != request_hash)
            or existing.encounter_id != encounter_id
        ):
            error("BILL_SETTLE_NO_MISMATCH", "结算号与外部请求/金额分项不匹配", 409)
        if existing.status in ("SUBMITTED", "ACCEPTED"):
            return settlement_dto(existing, replayed=True)
        if existing.status == "CANCELLED":
            error("INS_ILLEGAL_TRANSITION", "已取消结算不可提交", 409)
        with transaction.atomic():
            row = kernel.lock_one(InsuranceSettlement, existing.pk)
            if row.status == "RECONCILED":
                error("BILL_SETTLE_TERMINAL", "已对账终态结算严禁覆盖", 409)
            row.status = "SUBMITTED"
            row.submitted_at = now
            row.version = int(row.version or 0) + 1
            row.updated_at = now
            row.save(update_fields=["status", "submitted_at", "version", "updated_at"])
            recalculate_encounter_financial_state(
                row.encounter_id, trigger_event_id=row.pk, actor=None, emit=False,
            )
            emit_event(
                actor, stream_type="encounter", stream_id=str(row.encounter_id),
                event_type="SettlementChanged",
                payload={"settlement_id": str(row.pk), "settle_no": row.settle_no,
                         "status": row.status},
                action="BILLING_SETTLEMENT_SUBMITTED",
                resource_type="insurance_settlement", resource_id=str(row.pk),
                detail={"retry": True, "external_request_no": row.external_request_no},
            )
            return settlement_dto(row)


def handle_callback(cmd=None, **kwargs) -> dict:
    data = _data(cmd, kwargs)
    actor = data.get("actor")
    settle_no = str(data.get("settle_no") or "").strip()
    if not settle_no:
        error("BILL_SETTLE_NO_MISMATCH", "回调缺少原 settle_no", 409)
    row = InsuranceSettlement.objects.filter(settle_no=settle_no).first()
    if row is None:
        error("BILL_SETTLE_NO_MISMATCH", "回调指向未知 settle_no", 409)
    if data.get("signature_verified") is False:
        error("INS_CALLBACK_SIGNATURE_INVALID", "回调验签失败", 401)
    raw_status = str(
        data.get("status") or data.get("channel_status") or data.get("provider_status") or ""
    ).strip().upper()
    adapter = resolve_adapter(data)
    verified_result = require_verified_result(
        data, adapter, "verify_insurance_result", row, purpose="insurance-callback",
    ) if raw_status or adapter is not None else None
    if verified_result is None:
        error(
            "BILL_CHANNEL_CREDENTIAL_REQUIRED",
            "医保结算必须由受信渠道适配器或有效签名回调凭据推进，禁止无凭据结账",
            401,
        )
    channel_status = verified_result.status
    channel_trade_no = verified_result.channel_ref
    if not channel_trade_no:
        error("INS_CHANNEL_TRADE_NO_REQUIRED", "回调缺少绑定原结算单的渠道交易流水号", 409)
    if verified_result.amount is not None and verified_result.amount != row.total_amount:
        error("BILL_SETTLE_NO_MISMATCH", "渠道回调金额与本地结算冲突", 409,
              {"expected_total": str(row.total_amount),
               "channel_amount": str(verified_result.amount)})
    callback_no = str(data.get("callback_no") or "").strip() or (
        f"CB-{digest([settle_no, channel_status, channel_trade_no], purpose='cb')[:32]}"
    )
    payload_hash = digest({
        "settle_no": settle_no, "status": channel_status,
        "channel_trade_no": channel_trade_no,
        "amounts": data.get("breakdown") or {
            k: data.get(k) for k in (
                "fund_pay", "personal_account_pay", "self_pay", "other_pay",
                "total_amount",
            ) if data.get(k) is not None
        },
        "channel_version": data.get("channel_version", data.get("version", 0)),
    }, purpose="billing-callback")
    terminal = False
    now = db_now()
    with transaction.atomic():
        locked = kernel.lock_one(InsuranceSettlement, row.pk)
        if locked.status != "RECONCILED":
            if locked.channel_trade_no and locked.channel_trade_no != channel_trade_no:
                error("BILL_SETTLE_NO_MISMATCH", "渠道交易流水号与已绑定结算不一致", 409)
            conflict = InsuranceSettlement.objects.filter(
                channel_trade_no=channel_trade_no,
            ).exclude(pk=locked.pk).exists()
            if conflict:
                error("BILL_SETTLE_NO_MISMATCH", "渠道交易流水号已绑定其他结算单", 409)
        existing_cb = InsuranceSettlementCallback.objects.filter(callback_no=callback_no).first()
        if locked.status == "RECONCILED":
            if existing_cb is None:
                InsuranceSettlementCallback.objects.create(
                    settle_no=locked.settle_no, callback_no=callback_no[:160],
                    payload_hash=payload_hash, channel_status=channel_status,
                    channel_trade_no=channel_trade_no[:160],
                    channel_amounts=data.get("breakdown") or {},
                    signature_verified=True, applied=False, stale=True, received_at=now,
                )
            terminal = True
        elif existing_cb is not None:
            return settlement_dto(locked, replayed=True, duplicate_callback=True)
        else:
            if locked.status not in ("SUBMITTED", "ACCEPTED"):
                error("INS_ILLEGAL_TRANSITION", "当前结算状态不接受渠道回调", 409)
            validate_callback_amounts(locked, data)
            if channel_status in ("ACCEPTED", "SUCCESS"):
                if not locked.channel_trade_no:
                    locked.channel_trade_no = channel_trade_no[:160]
                if locked.status == "SUBMITTED":
                    locked.status = "ACCEPTED"
                    locked.accepted_at = now
                    locked.version = int(locked.version or 0) + 1
                    locked.channel_version = int(
                        data.get("channel_version", locked.channel_version + 1) or 0
                    )
                    locked.updated_at = now
                    locked.save(update_fields=[
                        "status", "accepted_at", "version", "channel_version",
                        "channel_trade_no", "updated_at",
                    ])
                    recalculate_encounter_financial_state(
                        locked.encounter_id, trigger_event_id=locked.pk, actor=None, emit=False,
                    )
                elif not locked.channel_trade_no:
                    locked.save(update_fields=["channel_trade_no"])
                InsuranceSettlementCallback.objects.create(
                    settle_no=locked.settle_no, callback_no=callback_no[:160],
                    payload_hash=payload_hash, channel_status=channel_status,
                    channel_trade_no=channel_trade_no[:160],
                    channel_amounts=data.get("breakdown") or {},
                    signature_verified=True, applied=True, stale=False, received_at=now,
                )
                emitted, _late = record_late_for_settlement(
                    locked, reason_code="LATE_RECONCILIATION",
                    txn_id=locked.settle_no, amount=locked.total_amount, actor=actor,
                )
                emit_event(
                    actor, stream_type="encounter", stream_id=str(locked.encounter_id),
                    event_type="SettlementChanged",
                    payload={"settlement_id": str(locked.pk), "settle_no": locked.settle_no,
                             "status": locked.status, "callback_no": callback_no,
                             "channel_trade_no": locked.channel_trade_no,
                             "late_attribution": emitted},
                    action="BILLING_SETTLEMENT_CALLBACK",
                    resource_type="insurance_settlement", resource_id=str(locked.pk),
                    detail={"status": locked.status, "callback_no": callback_no,
                            "channel_trade_no": locked.channel_trade_no},
                )
                return settlement_dto(locked, callback_no=callback_no,
                                      late_attribution=emitted)
            if channel_status in ("FAILED",):
                locked.status = "FAILED"
                locked.channel_trade_no = channel_trade_no[:160]
                locked.version = int(locked.version or 0) + 1
                locked.updated_at = now
                locked.save(update_fields=[
                    "status", "channel_trade_no", "version", "updated_at",
                ])
                InsuranceSettlementCallback.objects.create(
                    settle_no=locked.settle_no, callback_no=callback_no[:160],
                    payload_hash=payload_hash, channel_status=channel_status,
                    channel_trade_no=channel_trade_no[:160],
                    channel_amounts=data.get("breakdown") or {}, signature_verified=True,
                    applied=True, stale=False, received_at=now,
                )
                recalculate_encounter_financial_state(
                    locked.encounter_id, trigger_event_id=locked.pk, actor=None, emit=False,
                )
                emit_event(
                    actor, stream_type="encounter", stream_id=str(locked.encounter_id),
                    event_type="SettlementChanged",
                    payload={"settlement_id": str(locked.pk), "settle_no": locked.settle_no,
                             "status": locked.status},
                    action="BILLING_SETTLEMENT_FAILED",
                    resource_type="insurance_settlement", resource_id=str(locked.pk),
                    detail={"status": locked.status, "callback_no": callback_no},
                )
                return settlement_dto(locked, callback_no=callback_no)
            error("INS_ILLEGAL_TRANSITION", "不支持的回调状态", 409)
    if terminal:
        error("BILL_SETTLE_TERMINAL", "RECONCILED 为永久终态，迟到/重复回调不得覆盖", 409,
              {"settle_no": settle_no, "callback_no": callback_no})
    return settlement_dto(row)

def get_settlement(settle_no=None, *, settlement_id=None, actor=None) -> dict:
    if settle_no:
        row = InsuranceSettlement.objects.filter(settle_no=str(settle_no)).first()
    elif settlement_id:
        row = InsuranceSettlement.objects.filter(pk=uuid_value(settlement_id)).first()
    else:
        row = None
    if row is None:
        error("INS_SETTLE_NOT_FOUND", "结算单不存在", 404)
    if actor is not None:
        assert_encounter_access(row.encounter_id, actor)
    return settlement_dto(row)


def list_settlements(*, encounter_id=None, actor=None, limit=100) -> dict:
    qs = InsuranceSettlement.objects.all()
    if encounter_id:
        enc = uuid_value(encounter_id)
        assert_encounter_access(enc, actor)
        qs = qs.filter(encounter_id=enc)
    rows = list(qs.order_by("-created_at")[: max(1, min(int(limit), 500))])
    return {"count": len(rows), "items": [settlement_dto(row) for row in rows]}


from .insurance_common import create_draft, validate_eligibility  # noqa: E402
from .insurance_reconcile import reconcile_settlement  # noqa: E402

submit = submit_settlement
reconcile = reconcile_settlement
