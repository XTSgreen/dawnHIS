"""模块 06 医技检验与影像闭环唯一公开门面。"""

from __future__ import annotations

from dawn_his.exceptions import DomainError

from .services.access_guard import (
    AccessDecision, enforce_decision, evaluate_clinical_object_access,
)
from .services.access_query import (
    get_detail, get_trend, list_dispatch, list_objects, list_specimens,
)
from .services.dataflow import (
    cancel_uncollected_specimens_for_order, get_unacked_criticals,
    request_specimen_for_order, specimen_workflow_counts,
)
from .services.critical import (
    acknowledge_critical_value, close_critical_value, deliver_critical_value,
    delivery_dto, escalate_critical_value, escalate_overdue_criticals,
    extract_critical_items, identify_critical_values,
)
from .services.external_auth import (
    authenticate_sender, get_sender, register_external_sender, sender_dto, sign_payload,
)
from .services.external_ingest import ingest_external_message
from .services.fhir_service import fhir_read, fhir_write, map_fhir_resource
from .services.interop_bridge import (
    get_report_ref, get_specimen_ref, ingest_hl7_result, map_fhir_report,
    map_fhir_specimen, policy_snapshot, resolve_specimen_accession,
    search_reports_dto, search_specimens_dto, search_specimens_reports,
)
from .services.lab_trends import get_encounter_lab_trends
from .services.reports_common import (
    imaging_report_dto, lab_report_dto, snapshot_hash,
)
from .services.reports_imaging import (
    amend_imaging_report, create_imaging_report, get_imaging_report,
    release_imaging_report, verify_imaging_report,
)
from .services.reports_lab import (
    amend_lab_report, create_lab_report, get_lab_report, release_lab_report,
    verify_lab_report,
)
from .services.specimen_common import specimen_dto
from .services.specimen_flow import (
    apply_specimen, collect_specimen, handover_specimen, receive_specimen,
)
from .services.specimen_terminal import (
    cancel_specimen, consume_specimen, dispose_specimen, recollect_specimen,
    reject_specimen,
)
from .services.stop import (
    ack_stop_propagation, list_stop_propagations, mark_stop_sent, propagate_stop,
    record_stop_failure, record_stop_receipt, stop_dto,
)

# 兼容规格书中的短命名调用
ingest = ingest_external_message
ingest_lis = None
ingest_pacs = None
add_external_sender = register_external_sender
create_external_sender = register_external_sender
compute_sender_signature = sign_payload
sign_request = sign_payload
sign_message = sign_payload
identify = identify_critical_values
deliver = deliver_critical_value
acknowledge = acknowledge_critical_value
escalate = escalate_critical_value
acknowledge_critical = acknowledge_critical_value
confirm_stop_receipt = record_stop_receipt
record_stop_timeout = record_stop_failure
create_specimen = apply_specimen
escalate_overdue = escalate_overdue_criticals
scan_overdue_criticals = escalate_overdue_criticals
escalate_timeouts = escalate_overdue_criticals
specimen_apply = apply_specimen
specimen_collect = collect_specimen
specimen_handover = handover_specimen
specimen_receive = receive_specimen
specimen_reject = reject_specimen
specimen_recollect = recollect_specimen
specimen_consume = consume_specimen
specimen_dispose = dispose_specimen
specimen_cancel = cancel_specimen
lab_report_create = create_lab_report
lab_report_verify = verify_lab_report
lab_report_release = release_lab_report
lab_report_amend = amend_lab_report
imaging_report_create = create_imaging_report
imaging_report_verify = verify_imaging_report
imaging_report_release = release_imaging_report
imaging_report_amend = amend_imaging_report
identify_criticals = identify_critical_values
ack_critical_value = acknowledge_critical_value
deliver_critical = deliver_critical_value
acknowledge_critical = acknowledge_critical_value
escalate_critical = escalate_critical_value
propagate_order_stop = propagate_stop
stop_propagation = propagate_stop
ingest_message = ingest_external_message


def lis_ingest(payload=None, **kwargs):
    kwargs.setdefault("channel", "LIS")
    return ingest_external_message(payload, **kwargs)


def pacs_ingest(payload=None, **kwargs):
    kwargs.setdefault("channel", "PACS")
    return ingest_external_message(payload, **kwargs)


ingest_lis = lis_ingest
ingest_pacs = pacs_ingest


def register_sender(sender_code, sender_type, **kwargs):
    if "shared_secret" not in kwargs and "secret" in kwargs:
        kwargs["shared_secret"] = kwargs.pop("secret")
    return register_external_sender(sender_code, sender_type, **kwargs)


__all__ = [
    "AccessDecision", "DomainError", "ack_critical_value", "acknowledge_critical",
    "acknowledge_critical_value", "amend_imaging_report", "amend_lab_report",
    "apply_specimen", "authenticate_sender", "cancel_specimen", "close_critical_value",
    "collect_specimen", "consume_specimen", "create_imaging_report", "create_lab_report",
    "deliver_critical", "deliver_critical_value", "delivery_dto", "dispose_specimen",
    "enforce_decision", "escalate_critical", "escalate_critical_value",
    "escalate_overdue_criticals", "evaluate_clinical_object_access",
    "extract_critical_items", "fhir_read", "fhir_write", "get_detail",
    "get_encounter_lab_trends", "get_imaging_report", "get_lab_report",
    "get_sender", "get_trend",
    "handover_specimen", "identify_criticals", "identify_critical_values",
    "ack_stop_propagation", "add_external_sender", "compute_sender_signature",
    "confirm_stop_receipt", "create_external_sender", "create_specimen",
    "deliver", "escalate", "escalate_overdue", "escalate_timeouts", "identify",
    "ingest", "ingest_lis", "ingest_pacs", "record_stop_timeout",
    "scan_overdue_criticals", "sign_message", "sign_request",
    "imaging_report_amend", "imaging_report_create", "imaging_report_dto",
    "imaging_report_release", "imaging_report_verify", "ingest_external_message",
    "ingest_message", "lab_report_amend", "lab_report_create", "lab_report_dto",
    "lab_report_release", "lab_report_verify", "lis_ingest", "list_dispatch",
    "list_objects", "list_specimens", "list_stop_propagations", "map_fhir_resource",
    "mark_stop_sent", "pacs_ingest", "propagate_order_stop", "propagate_stop",
    "receive_specimen", "recollect_specimen", "record_stop_failure",
    "record_stop_receipt", "register_external_sender", "register_sender",
    "reject_specimen", "release_imaging_report", "release_lab_report", "sender_dto",
    "sign_payload", "snapshot_hash", "specimen_apply", "specimen_cancel",
    "specimen_collect", "specimen_consume", "specimen_dispose", "specimen_dto",
    "specimen_handover", "specimen_receive", "specimen_recollect", "specimen_reject",
    "stop_dto", "stop_propagation", "verify_imaging_report", "verify_lab_report",

    "get_report_ref", "get_specimen_ref", "ingest_hl7_result", "map_fhir_report", "map_fhir_specimen", "policy_snapshot", "resolve_specimen_accession", "search_reports_dto", "search_specimens_dto", "search_specimens_reports",
    "cancel_uncollected_specimens_for_order", "get_unacked_criticals", "request_specimen_for_order", "specimen_workflow_counts",]
