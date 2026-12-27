"""复现包导出白名单与隐私清洗常量（完整值闭集）。"""
from __future__ import annotations

import re

SCHEMA_VERSION = "repro_bundle_v1"
TOP_LEVEL_KEYS = frozenset({"schema_version", "code_version", "request_ref", "timeline"})
EVENT_KEYS = frozenset({"seq", "rel_offset_sec", "source", "module", "event_type", "action", "http_status", "error_code", "result", "entity_refs", "safe_attributes"})
SOURCE_VALUES = frozenset({"audit", "outbox"})
ENTITY_REF_TYPES = frozenset({"patient", "encounter", "order", "specimen", "charge", "staff", "terminal", "department"})
SAFE_ATTRIBUTE_KEYS = frozenset({"status", "order_type", "priority", "retry_count", "quantity_bucket", "break_glass", "severity", "channel", "item_count", "dose_bucket", "success", "retryable", "duration_bucket", "count_bucket", "category"})
MODULE_VALUES = frozenset({"kernel", "realtime", "patient_resource", "emr", "orders_med", "diagnostics", "billing", "ai_twin", "interop_research", "gateway", "unknown"})
REDACTED_ACTION = "REDACTED_ACTION"
UNKNOWN_EVENT = "unknown.event"
ALLOWED_ACTIONS = frozenset("""
ACCESS_ALLOW_LIST ACCESS_ALLOW_READ ACCESS_MASK_LIST ACCESS_MASK_READ ACCESS_DENY_LIST ACCESS_DENY_READ
APPROVE ARCHIVE_REFROZEN_AFTER_WINDOW AUDIT_EXPORT AUTH_LOGIN AUTH_LOGOUT
BILLING_CHARGE_POSTED BILLING_CHARGE_SETTLED BILLING_CHARGE_VOIDED BILLING_DAILY_CLOSE_SEALED
BILLING_LATE_ATTRIBUTION BILLING_RECOMPUTE BILLING_REFUND_FREEZE_RELEASED BILLING_REFUND_REQUESTED
BILLING_REFUND_SUBMITTED BILLING_REFUND_SUCCEEDED BILLING_REFUND_UNKNOWN BILLING_SETTLEMENT_CALLBACK
BILLING_SETTLEMENT_DRAFT BILLING_SETTLEMENT_FAILED BILLING_SETTLEMENT_RECONCILED BILLING_SETTLEMENT_SUBMITTED
BILLING_SHIFT_ADJUSTMENT BILLING_SHIFT_CLOSED BILLING_SHIFT_OPENED BILLING_SHIFT_RECONCILED
BOOTSTRAP BOOTSTRAP_REPORT BREAK_GLASS_EXPIRE BREAK_GLASS_GRANT BREAK_GLASS_OPEN BREAK_GLASS_READ
BREAK_GLASS_REVOKE CANCEL CHARGE_CREATE CHARGE_PAY CLINICAL_NOTE_READ CLINICAL_NOTE_VERIFY CLINICAL_NOTE_VIEW
COLLECT CONSULT_EXPIRED CONSULT_NOTE CONSULT_VIEW CONSUME CORRECT_UNIT CREATE CRITICAL_ACK CRITICAL_CLOSE
CRITICAL_DELIVER CRITICAL_ESCALATE CRITICAL_IDENTIFY CRITICAL_SLA_SCAN DISPOSE ENCOUNTER_CREATE ENCOUNTER_FINISH
EVENT_COMMIT EXECUTE EXECUTE_MEDICATION_ADMINISTRATION EXPIRE_OVERRIDE_APPROVALS EXPIRE_SKIN_TESTS
EXTERNAL_AUTH_DENIED EXTERNAL_INGEST EXTERNAL_INGEST_REJECTED EXTERNAL_SENDER_REGISTER HANDOVER
IMAGING_REPORT_AMEND IMAGING_REPORT_DRAFT IMAGING_REPORT_RELEASE IMAGING_REPORT_VERIFY
ISOLATE_AND_RETURN LAB_REPORT_AMEND LAB_REPORT_DRAFT LAB_REPORT_RELEASE LAB_REPORT_VERIFY LIST
LOGIN LOGOUT MICRO_PLUGIN_SEEDED MODIFIED NAVIGATE NO_ACTOR NOTE_AMEND NOTE_DRAFT NOTE_SAVED NOTE_SIGN
ORDER_ACTIVATE ORDER_ACTIVATED ORDER_CANCEL ORDER_CANCELLED ORDER_CREATE ORDER_DISPENSE ORDER_DRAFT
ORDER_STOP ORDER_STOPPED OUTBOX_PUBLISH PATIENT_CREATE PLUGIN_CREATE PLUGIN_DRAFT_APPLY PLUGIN_PROMOTE
PLUGIN_RESTORE PLUGIN_RUN PLUGIN_TRIP PLUGIN_UPDATE QUEUE_CALL QUEUE_CHECKIN READ RECEIPT_DELIVERED RECEIVE
RECOLLECT RECTIFY REDACTED_ACTION REDUCE_DOSE REFUND_APPROVE REFUND_CREATE REJECT REPORT_RELEASE RESUME
REVIEW SCOPE_OK SPECIMEN_APPLY SPECIMEN_CANCEL SPECIMEN_COLLECT SPECIMEN_CONSUME SPECIMEN_DISPOSE
SPECIMEN_HANDOVER SPECIMEN_RECEIVE SPECIMEN_RECOLLECT SPECIMEN_REJECT STOP_COMBINATION STOP_DELIVERY_FAILED
STOP_DUPLICATE STOP_ORDER STOP_PROPAGATE STOP_RECEIPT TREND WRITE
AI_EVALUATE AI_HUMAN_DECISION AICIRCUIT_RECOVERED AIREGISTER_SLOT AITOGGLE_SLOT
SUBMIT_SIMULATION RUN_SIMULATION CANCEL_SIMULATION MICRO_PLUGIN_CREATED MICRO_PLUGIN_UPDATED
MICRO_PLUGIN_CLINICAL_RUN MICRO_PLUGIN_PROMOTED MICRO_PLUGIN_TRIPPED MICRO_PLUGIN_RESTORED
RESEARCH_EXPORT_PURGE RESEARCH_EXPORT_EXECUTE RESEARCH_EXPORT_DOWNLOAD RESEARCH_EXPORT_REQUEST
RESEARCH_EXPORT_APPROVE RESEARCH_EXPORT_TOKEN_ISSUE RESEARCH_COHORT_BUILD RESEARCH_COHORT_ACTIVATE
RESEARCH_COHORT_ARCHIVE RESEARCH_COHORT_PREVIEW DUPLICATE PROCESS_FAILED QUARANTINED PROCESSED
REJECTED RATE_LIMITED PARSE_QUARANTINED REQUEST APPLY RECOLLECT_LINKED DISCHARGE DISPENSE
NURSE_ADMINISTERED RECALL_QUARANTINE RETURN_RESTOCK RETURN_SCRAP TRANSFER_IN TRANSFER_OUT
RESERVED_CANCELLED RESERVED_CREATED RESERVED_EXPIRED
""".split())
ALLOWED_EVENT_TYPES = frozenset("""
REGISTRATION_CREATED QUEUE_WAITING QUEUE_CALLED QUEUE_SKIPPED CONSULT_STARTED PHARMACY_CALLED
MEDICATION_DISPENSED CRITICAL_VALUE_CREATED CRITICAL_VALUE_DELIVERED CRITICAL_VALUE_ESCALATED
CRITICAL_VALUE_ACKED REPORT_RELEASED CLINICAL_NOTE_DRAFT_SAVED CLINICAL_NOTE_SIGNED CLINICAL_NOTE_AMENDED
ORDER_DRAFTED ORDER_VERIFIED ORDER_ACTIVATED ORDER_STOPPED ORDER_DISCONTINUED ORDER_CANCELLED ORDER_REVIEWED
CHARGE_CREATED CHARGE_SETTLED REFUND_SETTLED SPECIMEN_REQUESTED SPECIMEN_COLLECTED MEDICATION_RETURN_REQUESTED
MEDICATION_RETURN_RECEIVED SECURITY_BREAK_GLASS_OPENED DOMAIN_EVENT NOTE_SAVED
orders.activated orders.drafted orders.cancelled orders.dispensed billing.charge_created billing.paid
billing.refunded diagnostics.specimen_collected diagnostics.report_released diagnostics.critical_delivered
diagnostics.stop.propagate diagnostics.critical.acked diagnostics.critical.deliver diagnostics.critical.escalate
diagnostics.critical.identified diagnostics.specimen.applied diagnostics.specimen.received
diagnostics.specimen.rejected diagnostics.report.late.archived diagnostics.external.quarantine
diagnostics.external.accepted security.break_glass.opened emr.note_signed emr.note_drafted patient.registered
encounter.created encounter.finished encounter.changed queue.called queue.checked_in pharmacy.ready
pharmacy.dispensed kernel.break_glass ai_twin.plugin_run unknown.event
ADJUSTMENT_POSTED BED_TRANSFERRED CHARGE_ITEM_CREATED CHARGE_POSTED CHARGE_VOIDED CRITICAL_VALUE_CLOSED
CRITICAL_VALUE_ACKNOWLEDGED CRITICAL_VALUE_IDENTIFIED DAILY_CLOSE_SEALED DEFECT_CLOSED DEPOSIT_CHANGED
ENCOUNTER_FINANCIAL_STATE_CHANGED EXTERNAL_MESSAGE_QUARANTINED LATE_ATTRIBUTION_RECORDED
MEDICATION_RETURN_RESTOCKED MEDICATION_RETURN_SCRAPPED PATIENT_DISCHARGED REFUND_FREEZE_RELEASED
REFUND_REQUESTED REFUND_SUBMITTED REFUND_SUCCEEDED REFUND_UNKNOWN REGISTRATION_BOOKED SETTLEMENT_CHANGED
SHIFT_CLOSED SHIFT_OPENED SHIFT_RECONCILED STOP_PROPAGATION_ACKED STOP_PROPAGATION_SENT
STOP_RECEIPT_RECORDED STOP_DELIVERY_FAILED REPORT_AMENDED REPORT_DRAFT_CREATED REPORT_VERIFIED
SPECIMEN_APPLIED SPECIMEN_CANCELLED SPECIMEN_CONSUMED SPECIMEN_DISPOSED SPECIMEN_IN_TRANSIT
SPECIMEN_RECEIVED SPECIMEN_RECOLLECTED SPECIMEN_REJECTED WORKER_RUNTIME_TEST
""".split())
_STATUS_VALUES = "PENDING ACTIVE COMPLETED CANCELLED DRAFT RELEASED FAILED DEAD PUBLISHED SUCCEEDED BLOCKED PAID REFUNDED DISPENSED COLLECTED RECEIVED DELIVERED ESCALATED VERIFIED OPEN CLOSED UNKNOWN".split()
_ENUMS = {
    "status": frozenset(_STATUS_VALUES),
    "order_type": frozenset("DRUG LAB IMAGING TREATMENT NURSING CONSULT UNKNOWN".split()),
    "priority": frozenset("STAT URGENT ROUTINE NORMAL HIGH LOW UNKNOWN".split()),
    "severity": frozenset("INFO LOW MEDIUM MODERATE HIGH CRITICAL BLOCK WARN PASS REQUIRE_HUMAN REDACT UNKNOWN".split()),
    "channel": frozenset("AUDIT OUTBOX EVENT API UI SYSTEM WORKER STAFF TERMINAL UNKNOWN".split()),
    "category": frozenset("IDENTITY STATE DOSE ALLERGY_SKIN DUAL_SIGN REPORT FINANCE PRIVACY OUTPUT UNKNOWN".split()),
}
_BOOL_ATTRS = frozenset({"break_glass", "success", "retryable"})
_INT_ATTRS = frozenset({"retry_count", "item_count"})
_BUCKET_ATTRS = frozenset({"quantity_bucket", "dose_bucket", "duration_bucket", "count_bucket"})
_BUCKET_VALUES = ("0", "1", "2-5", "6-20", "21+")
_BUCKET_SET = frozenset(_BUCKET_VALUES)
_CODE_VERSION_RE = re.compile(r"^v?\d+\.\d+\.\d+$")
_REQUEST_REF_RE = re.compile(r"^[A-Z][A-Z0-9]*-\d+$")
_UPPER_IDENT_RE = re.compile(r"^[A-Z][A-Z0-9]*(?:[._:-][A-Z][A-Z0-9]*)*$")
_OFFSET_RE = re.compile(r"^\+\d+\.\d{3}s$")
_PREFIXES = {"patient": "P", "encounter": "E", "order": "O", "specimen": "S", "charge": "C", "staff": "U", "terminal": "T", "department": "D"}
_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_ID_CARD_RE = re.compile(r"(?<!\d)(?:\d{17}[\dXx]|\d{15})(?!\d)")
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_MRN_RE = re.compile(r"(?i)(?:\bMRN[-_ ]?\d+\b|\bP-?\d{6,}\b)")
_ISO_DATE_RE = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?:[T\s]\d{2}:\d{2}|(?!\d))")
_PII_PATTERNS = (_UUID_RE, _ID_CARD_RE, _PHONE_RE, _EMAIL_RE, _MRN_RE, _ISO_DATE_RE)
_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_REF_PATTERNS = {k: re.compile(rf"^{v}\d+$") for k, v in _PREFIXES.items()}
_REF_PATTERNS["department"] = re.compile(r"^(?:D\d+|[A-Z][A-Z0-9_]{1,31})$")
_KIND_ALIASES = {**{p.lower(): k for k, p in _PREFIXES.items()}, "patients": "patient", "encounters": "encounter", "visit": "encounter", "orders": "order", "clinical_order": "order", "specimens": "specimen", "sample": "specimen", "charges": "charge", "charge_item": "charge", "bill": "charge", "staff_user": "staff", "employee": "staff", "user": "staff", "terminals": "terminal", "device": "terminal", "departments": "department", "dept": "department"}
_ENTITY_FIELDS = (
    ("patient", ("patient_id", "patient_uuid", "patient_ref")), ("encounter", ("encounter_id", "encounter_uuid", "visit_id")),
    ("order", ("order_id", "clinical_order_id", "order_uuid")), ("specimen", ("specimen_id", "specimen_request_id", "sample_id")),
    ("charge", ("charge_id", "charge_item_id", "bill_id", "charge_uuid")),
    ("staff", ("staff_id", "actor_id", "operator_id", "user_id", "doctor_id", "target_doctor_id", "acked_by", "pharmacist_id", "nurse_id", "reviewer_id")),
    ("terminal", ("terminal_id", "device_id", "terminal_code", "device_code")), ("department", ("department_code", "dept_code", "department_id")))
_KIND_LABELS = (("patient", ("patient",)), ("encounter", ("encounter", "visit")), ("order", ("order",)), ("specimen", ("specimen", "sample")), ("charge", ("charge", "refund", "bill", "invoice")), ("staff", ("staff", "user", "actor", "employee")), ("terminal", ("terminal", "device")), ("department", ("dept",)))
_SENSITIVE_KEY_TOKENS = ("name", "patient", "mrn", "phone", "mobile", "tel", "id_card", "idcard",
    "id_number", "passport", "address", "email", "complaint", "history", "present", "diagnos",
    "allerg", "content", "reason", "opinion", "note", "comment", "body", "traceback", "raw", "text", "message", "birth")
_EXPORTED_SCALAR_SOURCE_KEYS = frozenset({
    "module", "event_type", "action", "http_status", "status_code", "error_code", "result"}) | frozenset(f for _, fs in _ENTITY_FIELDS for f in fs)
