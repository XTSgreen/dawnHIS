"""模块 09 唯一公开门面：科研队列/脱敏导出、FHIR 受控适配与 HL7 入站映射。"""

from __future__ import annotations

from dawn_his.exceptions import DomainError

from .services.common import (
    actor_from_request, audit, canonical_json, digest_json, digest_text, parse_dt,
    policy_snapshot, require_permission, uuid_or_none,
)
from .services.export_admin import get_export_for_actor, list_exports, purge_export
from .services.export_dto import _artifact_dto, _export_dto, get_export
from .services.export_execute import (
    download_export, execute_export, issue_download_token, purge_expired_exports,
)
from .services.export_tokens import issue_download_token as get_download_token
from .services.export_policy import (
    ALLOWED_FIELDS, APPROVER_ROLES, DEIDENT_POLICY_VERSION, FORBIDDEN_FIELDS,
)
from .services.export_service import approve_export, request_export
from .services.fhir_common import (
    RESOURCE_TYPES, canonical_type, decode_page_token, encode_page_token,
    outcome as fhir_outcome, resolve_client, resolve_scope, scope_allows,
)
from .services.fhir_map import (
    SEARCH_PARAMS, dto_patient_encounter, fetch_resource, validate_search_params,
)
from .services.fhir_mappers import map_resource as fhir_map_resource
from .services.fhir_runtime import log_operation as fhir_log_operation
from .services.fhir_service import (
    everything as _fhir_everything, read as _fhir_read, search as _fhir_search,
    validate_scope as fhir_validate_scope,
)
from .services.fhir_write_service import write as _fhir_write
from .services.hl7_admin import (
    hl7_ack, hl7_get_raw, hl7_retry, hl7_review_quarantine,
    hl7_status, parse_hl7,
)
from .services.hl7_mapping import process_message as hl7_process_message
from .services.hl7_parser import HL7MessageError, parse_message, validate_supported
from .services.hl7_service import (
    authenticate_sender, build_ack_string, hl7_receive, inbox_dto,
    process_inbox as hl7_process, retry_inbox,
)
from .services.research_dsl import parse_natural_language, validate_criteria
from .services.research_query import _aggregate_groups, research_subjects
from .services.research_service import (
    activate_cohort, archive_cohort, build_cohort, get_cohort, list_cohorts,
    preview_cohort, resolve_cohort_version,
)
issue_export_token = issue_download_token


def fhir_read(resource_type, resource_id=None, scope=None, **kwargs):
    if isinstance(resource_type, dict):
        cmd = dict(resource_type)
        cmd.update(kwargs)
        return _fhir_read(
            cmd.get("resource_type") or cmd.get("resourceType"),
            cmd.get("resource_id") or cmd.get("id"),
            scope or cmd.get("scope"), **{k: v for k, v in cmd.items()
                                          if k not in ("resource_type", "resourceType", "resource_id",
                                                       "id", "scope")},
        )
    return _fhir_read(resource_type, resource_id, scope, **kwargs)


def fhir_search(resource_type, params=None, scope=None, **kwargs):
    if isinstance(resource_type, dict):
        cmd = dict(resource_type)
        cmd.update(kwargs)
        return _fhir_search(
            cmd.get("resource_type") or cmd.get("resourceType"),
            cmd.get("params") or cmd.get("query") or {},
            scope or cmd.get("scope"), **{k: v for k, v in cmd.items()
                                          if k not in ("resource_type", "resourceType", "params",
                                                       "query", "scope")},
        )
    return _fhir_search(resource_type, params, scope, **kwargs)


def fhir_everything(patient_id, scope=None, params=None, **kwargs):
    if isinstance(patient_id, dict):
        cmd = dict(patient_id)
        cmd.update(kwargs)
        return _fhir_everything(
            cmd.get("patient_id") or cmd.get("patient") or cmd.get("id"),
            scope or cmd.get("scope"), cmd.get("params") or {},
            **{k: v for k, v in cmd.items()
               if k not in ("patient_id", "patient", "id", "scope", "params")},
        )
    return _fhir_everything(patient_id, scope, params, **kwargs)


def fhir_write(resource_type, operation=None, payload=None, scope=None, **kwargs):
    if isinstance(resource_type, dict):
        cmd = dict(resource_type)
        cmd.update(kwargs)
        rtype = cmd.get("resource_type") or cmd.get("resourceType")
        op = cmd.get("operation") or cmd.get("op") or (
            "update" if cmd.get("resource_id") or cmd.get("id") else "create"
        )
        body = cmd.get("payload") or cmd.get("body") or cmd.get("resource") or cmd
        extra = {k: v for k, v in cmd.items() if k not in (
            "resource_type", "resourceType", "operation", "op", "payload", "body",
            "resource", "scope",
        )}
        return _fhir_write(rtype, op, body, scope or cmd.get("scope"), **extra)
    return _fhir_write(resource_type, operation, payload, scope, **kwargs)


def fhir_map(resource, resource_type=None):
    return fhir_map_resource(resource, resource_type)


def validate_scope(request=None, **kwargs):
    return fhir_validate_scope(request=request, **kwargs)


def hl7_ingest(raw=None, **kwargs):
    return hl7_receive(raw, **kwargs)


def receive_hl7(raw=None, **kwargs):
    return hl7_receive(raw, **kwargs)


def process_hl7(inbox_id, **kwargs):
    return hl7_process(inbox_id, **kwargs)


def parse(raw, **kwargs):
    return parse_message(raw, **kwargs)


def hl7_parse(raw, **kwargs):
    return parse_hl7(raw, **kwargs)


def authenticate_hl7_sender(cert_fingerprint=None, **kwargs):
    try:
        sender = authenticate_sender(cert_fingerprint, **kwargs)
        return {"id": str(sender.pk), "sender_code": sender.sender_code,
                "tenant_id": sender.tenant_id, "enabled": bool(sender.enabled),
                "allowed_message_types": list(sender.allowed_message_types or [])}
    except HL7MessageError as exc:
        raise DomainError(exc.code, exc.message, 401, {"ack_code": exc.ack_code}) from exc


__all__ = [
    "ALLOWED_FIELDS", "APPROVER_ROLES", "DEIDENT_POLICY_VERSION", "FORBIDDEN_FIELDS",
    "HL7MessageError", "RESOURCE_TYPES", "SEARCH_PARAMS",
    "_aggregate_groups", "_artifact_dto", "_export_dto", "activate_cohort",
    "actor_from_request", "approve_export", "archive_cohort", "audit",
    "authenticate_hl7_sender", "authenticate_sender", "build_ack_string",
    "build_cohort", "canonical_json", "canonical_type", "decode_page_token",
    "digest_json", "digest_text", "download_export", "dto_patient_encounter",
    "encode_page_token", "execute_export", "fhir_everything", "fhir_log_operation",
    "fhir_map", "fhir_map_resource", "fhir_outcome", "fhir_read", "fhir_search",
    "fhir_validate_scope", "fhir_write", "fetch_resource", "get_cohort",
    "get_export", "get_export_for_actor", "get_download_token", "hl7_ack", "hl7_get_raw", "hl7_ingest", "hl7_parse",
    "hl7_process", "hl7_process_message", "hl7_receive", "hl7_retry",
    "hl7_review_quarantine", "hl7_status", "inbox_dto", "list_cohorts",
    "parse", "parse_dt", "parse_hl7", "parse_message", "parse_natural_language",
    "list_exports", "policy_snapshot", "preview_cohort", "process_hl7", "purge_expired_exports", "purge_export",
    "receive_hl7", "request_export", "require_permission", "research_subjects",
    "issue_download_token", "issue_export_token",
    "resolve_client", "resolve_cohort_version", "resolve_scope", "retry_inbox",
    "scope_allows", "uuid_or_none", "validate_criteria", "validate_scope",
    "validate_search_params", "validate_supported",
]
