"""模块 05 医嘱药房与给药安全唯一公开门面。"""

from __future__ import annotations

from dawn_his.exceptions import DomainError

from .services.administration import (
    check_min_interval, execute_medication_administration, get_mar, list_mars,
)
from .services.approvals import (
    consume_override_approval, expire_override_approvals, get_override_approval,
    issue_override_approval, list_override_approvals, revoke_override_approval,
)
from .services.common import (
    APPROVER_ROLES, CLINICAL, NURSES, PHARMACISTS, PHYSICIANS, RECALL_ROLES, SHANGHAI,
)
from .services.dataflow import (
    cancel_open_plans_for_order, ensure_execution_plans_for_order, get_order_dataflow,
    order_workflow_counts, patient_skin_tests,
)
from .services.diagnostics_read import (
    find_orders_by_order_no, get_order_for_diagnostics, list_orders_for_diagnostics,
    order_dto_for_diagnostics,
)
from .services.orders import (
    activate_order, bind_long_order_plan, cancel_draft, discontinue_order, draft_order,
    evaluate_safety, get_order, list_orders, verify_order,
)
from .services.order_workqueue import list_order_workqueue
from .services.pharmacy import (
    dispense_order, get_dispense, get_order_dispense_remaining_qty, list_dispenses,
    partial_dispense, review_order,
)
from .services.recall import (
    ack_recall_notice, create_drug_recall, dispatch_recall_notice, issue_drug_recall,
)
from .services.recall_recovery import (
    ack_recall_fee_adjustment, close_drug_recall, execute_recall_return, get_drug_recall,
    list_drug_recalls, request_recall_fee_adjustment,
)
from .services.retrospective import record_retrospective_administration
from .services.returns import (
    cancel_return, get_return, list_returns, receive_return, request_dispense_return,
    restock_return,
)
from .services.schedules import (
    cancel_plan, check_prn_eligibility, generate_execution_plans, get_execution_plan,
    list_plans, pause_plan, resume_plan,
)
from .services.skin_tests import (
    check_skin_test_gate, dual_sign_skin_test, expire_skin_tests, get_skin_test,
    list_skin_tests, order_skin_test, record_skin_test,
)

__all__ = [
    "APPROVER_ROLES", "CLINICAL", "DomainError", "NURSES", "PHARMACISTS", "PHYSICIANS",
    "RECALL_ROLES", "SHANGHAI", "ack_recall_fee_adjustment", "ack_recall_notice",
    "activate_order", "bind_long_order_plan", "cancel_draft", "cancel_plan", "cancel_return",
    "check_min_interval", "check_prn_eligibility", "check_skin_test_gate", "close_drug_recall",
    "consume_override_approval", "create_drug_recall", "discontinue_order", "dispatch_recall_notice",
    "dispense_order", "draft_order", "dual_sign_skin_test", "evaluate_safety",
    "execute_medication_administration", "execute_recall_return", "expire_override_approvals",
    "expire_skin_tests", "find_orders_by_order_no", "generate_execution_plans", "get_dispense",
    "get_drug_recall", "get_execution_plan", "get_mar", "get_order",
    "get_order_dispense_remaining_qty", "get_order_for_diagnostics", "get_override_approval", "get_return", "get_skin_test",
    "issue_drug_recall", "issue_override_approval", "list_dispenses", "list_drug_recalls",
    "list_mars", "list_order_workqueue", "list_orders", "list_orders_for_diagnostics", "list_override_approvals",
    "list_plans", "list_returns", "list_skin_tests", "order_dto_for_diagnostics",
    "order_skin_test", "partial_dispense", "pause_plan",
    "receive_return", "record_retrospective_administration", "record_skin_test", "request_dispense_return",
    "request_recall_fee_adjustment", "restock_return", "resume_plan", "review_order",
    "revoke_override_approval", "verify_order",

    "get_allergy_refs", "get_dispense_refs", "get_mar_refs", "get_medication_refs", "get_order_by_external_no", "get_order_ref", "mark_late_result_after_stop", "search_orders_dto", "submit_external_order", "submit_fhir_command",
    "cancel_open_plans_for_order", "ensure_execution_plans_for_order", "get_order_dataflow", "order_workflow_counts", "patient_skin_tests",]

from .services.interop_bridge import (  # noqa: E402,F401
    get_allergy_refs, get_dispense_refs, get_mar_refs, get_medication_refs,
    get_order_by_external_no, get_order_ref, mark_late_result_after_stop,
    search_orders_dto, submit_external_order, submit_fhir_command,
)
