"""模块 07 财务医保与日结账本唯一公开门面（供 API 组合根/下游调用）。"""

from __future__ import annotations

from dawn_his.exceptions import DomainError

from .models import (
    CHARGE_KINDS, CHARGE_STATUSES, FIN_STATUSES, LEDGER_DIRECTIONS, REFUND_STATUSES,
    SETTLE_STATUSES, SHIFT_STATUSES, SOURCE_TYPES, CashierShift, ChargeItem,
    DailyCloseSnapshot, DepositAccount, DepositChannelNotify, DepositLedger,
    EncounterFinancialState, EncounterFinancialStateHistory, ExecutionEvidenceCheck,
    FeeCatalogItem, InsuranceSettlement, InsuranceSettlementCallback,
    LateAccountingAdjustment, RefundFreeze, RefundTransaction,
    SettlementReconciliation, ShiftAdjustment, ShiftCloseSnapshot,
    TransactionAttribution,
)
from .services.charge import (
    charge_dto, create_catalog_item, get_charge, post_charge, price,
    settle_charge, void_charge,
)
from .services.dataflow import (
    ensure_order_draft_charge, find_fee_catalog, void_unsettled_charges_for_order,
)
from .services.workqueue import charge_workflow_counts, list_charges
from .services.daily import (
    daily_dto, get_daily_close, list_daily_closes, seal_daily_close,
)
from .services.deposit import (
    account_dto, adjust, balance, credit, debit, handle_channel_notify, ledger_dto,
)
from .services.execution import (
    assert_specimen_not_rejected, confirm_execution, verify_order_execution_evidence,
)
from .services.gate import assert_order_dispense_billing_eligible
from .services.insurance_common import (
    create_draft, settlement_dto, validate_eligibility,
)
from .services.insurance import (
    get_settlement, handle_callback, list_settlements, reconcile_settlement,
    submit_settlement,
)
from .services.recompute import (
    compute_financial_snapshot, get_state, list_needs_recompute,
    recalculate_encounter_financial_state, recompute_encounter, state_dto,
)
from .services.refund import (
    freeze_release, get_refund, list_refunds, query_refund, reconcile_refund,
    refund_dto, request_refund, submit_refund,
)
from .services.shift import close_shift, reconcile_shift
from .services.shift_common import (
    late_dto, open_shift, shift_dto, snapshot_dto,
)
from .services.shift_late import adjust_shift, attribute_late, record_late_if_needed

# 兼容规格书/子包短命名
charge_price = price
price_item = price
charge_post = post_charge
post = post_charge
charge_void = void_charge
void = void_charge
recompute = recalculate_encounter_financial_state
get_encounter_financial_state = get_state
insurance_validate_eligibility = validate_eligibility
insurance_submit = submit_settlement
insurance_callback = handle_callback
insurance_reconcile = reconcile_settlement
submit = submit_settlement
reconcile = reconcile_settlement
settlement_submit = submit_settlement
settlement_callback = handle_callback
refund_request = request_refund
refund_submit = submit_refund
refund_query = query_refund
refund_reconcile = query_refund
refund_freeze_release = freeze_release
request = request_refund
submit_refund_alias = submit_refund
query = query_refund
deposit_credit = credit
deposit_debit = debit
deposit_adjust = adjust
deposit_balance = balance
deposit_handle_channel_notify = handle_channel_notify
handle_deposit_notify = handle_channel_notify
deposit_notify = handle_channel_notify
reconcile_refund = reconcile_refund
credit_deposit = credit
debit_deposit = debit
adjust_deposit = adjust
shift_open = open_shift
shift_close = close_shift
shift_reconcile = reconcile_shift
shift_attribute_late = attribute_late
shift_adjust = adjust_shift
seal = seal_daily_close
verify_evidence = verify_order_execution_evidence

__all__ = [
    "CashierShift", "ChargeItem", "DailyCloseSnapshot", "DepositAccount",
    "DepositChannelNotify", "DepositLedger", "DomainError",
    "EncounterFinancialState", "EncounterFinancialStateHistory",
    "ExecutionEvidenceCheck", "FeeCatalogItem", "InsuranceSettlement",
    "InsuranceSettlementCallback", "LateAccountingAdjustment", "RefundFreeze",
    "RefundTransaction", "SettlementReconciliation", "ShiftAdjustment",
    "ShiftCloseSnapshot", "TransactionAttribution",
    "CHARGE_KINDS", "CHARGE_STATUSES", "FIN_STATUSES", "LEDGER_DIRECTIONS",
    "REFUND_STATUSES", "SETTLE_STATUSES", "SHIFT_STATUSES", "SOURCE_TYPES",
    "account_dto", "adjust", "adjust_deposit", "adjust_shift", "assert_order_dispense_billing_eligible",
    "assert_specimen_not_rejected", "attribute_late", "balance", "charge_dto",
    "charge_post", "charge_price", "charge_void", "charge_workflow_counts", "close_shift",
    "compute_financial_snapshot",
    "confirm_execution", "create_catalog_item", "create_draft", "credit", "credit_deposit",
    "ensure_order_draft_charge", "find_fee_catalog",
    "daily_dto", "debit", "debit_deposit", "deposit_adjust", "deposit_balance",
    "deposit_credit", "deposit_debit", "deposit_handle_channel_notify", "deposit_notify",
    "freeze_release", "get_charge", "get_daily_close", "get_encounter_financial_state",
    "handle_deposit_notify", "reconcile_refund",
    "get_refund", "get_settlement", "get_state", "handle_callback", "handle_channel_notify",
    "insurance_callback", "insurance_reconcile", "insurance_submit",
    "insurance_validate_eligibility", "late_dto", "ledger_dto", "list_charges",
    "list_daily_closes", "list_needs_recompute", "list_refunds", "list_settlements",
    "open_shift", "post", "post_charge", "price", "price_item", "query", "query_refund",
    "recalculate_encounter_financial_state", "recompute", "recompute_encounter",
    "reconcile", "reconcile_settlement", "reconcile_shift", "record_late_if_needed",
    "refund_dto", "refund_freeze_release", "refund_query", "refund_reconcile",
    "refund_request", "refund_submit", "request", "request_refund", "seal",
    "seal_daily_close", "settle_charge", "settlement_callback", "settlement_dto",
    "settlement_submit", "shift_adjust", "shift_attribute_late", "shift_close",
    "shift_dto", "shift_open", "shift_reconcile", "snapshot_dto", "state_dto",
    "submit", "submit_refund", "submit_refund_alias", "submit_settlement",
    "validate_eligibility", "verify_evidence", "verify_order_execution_evidence", "void",
    "void_charge", "void_unsettled_charges_for_order",
]
