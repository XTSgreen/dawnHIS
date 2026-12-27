"""FHIR 受控写入：白名单命令映射、幂等、统一策略与目标模块状态机。"""

from __future__ import annotations

import time
from uuid import uuid4

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.emr import facade as emr
from apps.orders_med import facade as orders
from apps.patient_resource import facade as pr
from apps.kernel import facade as kernel
from dawn_his.exceptions import DomainError

from ..models import FHIRClient, FHIRWriteMapping
from .common import actor_id, digest_json, uuid_or_none
from .fhir_common import (
    WRITE_TYPES, canonical_type, fhir_error, log_anonymous_denied, resolve_scope,
    scope_allows,
)
from .fhir_map import _search_common, dto_patient_encounter, fetch_resource
from .fhir_mappers import map_resource
from .fhir_runtime import audit_fhir, authorize_object, log_operation, rate_limit

ALLOWED_PAYLOAD_KEYS = {
    "MedicationRequest": {
        "resourceType", "id", "identifier", "subject", "patient", "patient_id",
        "encounter", "encounter_id", "medicationCodeableConcept", "medication",
        "medication_code", "dose", "dose_unit", "route", "freq_code",
        "dosageInstruction", "order_no", "intent", "idempotency_key",
    },
    "MedicationAdministration": {
        "resourceType", "id", "subject", "patient", "patient_id", "encounter",
        "encounter_id", "request", "medication_request_id", "order_id",
        "effectiveDateTime", "dosage", "dose_given", "dose", "dose_unit",
        "route", "batch_no", "idempotency_key",
    },
    "DocumentReference": {
        "resourceType", "id", "subject", "patient", "patient_id", "encounter",
        "encounter_id", "type", "note_type", "content_json", "content",
        "title", "description", "idempotency_key",
    },
    "Composition": {
        "resourceType", "id", "subject", "patient", "patient_id", "encounter",
        "encounter_id", "type", "note_type", "content_json", "content",
        "title", "description", "idempotency_key",
    },
}
ALLOWED_OPS = {
    "MedicationRequest": {"create", "update", "put", "post"},
    "MedicationAdministration": {"create", "put", "post"},
    "DocumentReference": {"create", "post"},
    "Composition": {"create", "post"},
}


def _ref_uuid(value, kind):
    if isinstance(value, dict):
        ref = value.get("reference") or value.get("id")
        if isinstance(ref, str) and "/" in ref:
            try:
                expected, rest = ref.split("/", 1)
            except ValueError:
                return None
            if expected != kind:
                return None
            return str(uuid_or_none(rest) or "")
        return str(uuid_or_none(ref) or "")
    if isinstance(value, str):
        text = value.split("/", 1)[1] if "/" in value and value.startswith(kind + "/") else value
        return str(uuid_or_none(text) or "")
    return ""


def _permission(scope, permission):
    actor = scope.get("actor")
    if actor is None:
        return True
    try:
        kernel.require_permission(actor, permission)
        return True
    except DomainError:
        return False


def _mark_rejected(mapping, exc):
    if mapping is None:
        return
    try:
        FHIRWriteMapping.objects.filter(pk=mapping.pk).update(
            status="REJECTED", version=mapping.version + 1,
        )
    except Exception:
        pass


def _map_target_error(exc):
    code = str(getattr(exc, "code", "") or "")
    status = int(getattr(exc, "status_code", 500) or 500)
    message = str(getattr(exc, "message", "") or "FHIR 写入失败")
    if code.startswith("FHIR_"):
        return DomainError(code, message, status, getattr(exc, "detail", None))
    if status == 404:
        return fhir_error("FHIR_OBJECT_NOT_FOUND", "目标对象不存在", 404, issue="not-found")
    if status in (401, 403, 422):
        return fhir_error("FHIR_WRITE_FORBIDDEN", message, 403, issue="forbidden")
    if status == 409:
        if "IDEMPOT" in code.upper():
            return fhir_error("FHIR_IDEMPOTENCY_CONFLICT", message, 409, issue="conflict")
        return DomainError("FHIR_STATE_CONFLICT", message, 409,
                           {"resourceType": "OperationOutcome", "issue": [{
                               "severity": "error", "code": "conflict", "diagnostics": message}]})
    return fhir_error("FHIR_DEPENDENCY_UNAVAILABLE", "目标领域门面暂不可用", 503, issue="transient")


def write(resource_type, operation, payload, scope=None, **kwargs):
    started = time.time()
    rtype = canonical_type(resource_type) or str(resource_type or "")
    op = str(operation or "").strip().lower()
    try:
        scope = resolve_scope(scope, **kwargs)
    except DomainError as exc:
        if str(exc.code).startswith("FHIR_"):
            log_anonymous_denied(rtype, "WRITE", exc.code, client_id=kwargs.get("client_id"))
        raise
    if rtype not in WRITE_TYPES:
        log_operation(scope, rtype or "unknown", "WRITE", decision="DENY",
                      reason_codes=["FHIR_WRITE_FORBIDDEN"])
        raise fhir_error("FHIR_WRITE_FORBIDDEN", "资源类型不在受控写入白名单", 403, issue="forbidden")
    if op not in ALLOWED_OPS.get(rtype, set()) or op == "delete":
        log_operation(scope, rtype, "WRITE", decision="DENY", reason_codes=["FHIR_WRITE_FORBIDDEN"])
        raise fhir_error("FHIR_WRITE_FORBIDDEN", "写交互不在白名单", 403, issue="forbidden")
    if not _permission(scope, "fhir.write.mapped"):
        log_operation(scope, rtype, "WRITE", decision="DENY", reason_codes=["FHIR_SCOPE_INVALID"])
        raise fhir_error("FHIR_SCOPE_INVALID", "主体缺少 fhir.write.mapped 权限", 403, issue="forbidden")
    if not scope_allows(scope.get("scopes"), rtype, "write"):
        log_operation(scope, rtype, "WRITE", decision="DENY", reason_codes=["FHIR_SCOPE_INVALID"])
        raise fhir_error("FHIR_SCOPE_INVALID", f"scope 不允许写入 {rtype}", 403, issue="forbidden")
    rate_limit(scope)
    if not isinstance(payload, dict):
        raise fhir_error("FHIR_WRITE_FORBIDDEN", "FHIR 写负载必须为对象", 403, issue="invalid")
    body = dict(payload)
    allowed_keys = ALLOWED_PAYLOAD_KEYS[rtype]
    unknown = sorted(set(body) - allowed_keys)
    if unknown:
        log_operation(scope, rtype, "WRITE", decision="DENY", reason_codes=["FHIR_WRITE_FORBIDDEN"])
        raise fhir_error("FHIR_WRITE_FORBIDDEN", f"包含未映射或禁止覆写字段: {', '.join(unknown[:5])}",
                         403, issue="forbidden")
    request = kwargs.get("request")
    header_key = ""
    if request is not None:
        try:
            header_key = request.META.get("HTTP_IDEMPOTENCY_KEY", "") or request.headers.get("Idempotency-Key", "")
        except Exception:
            header_key = ""
    idem_key = str(
        kwargs.get("idempotency_key") or body.get("idempotency_key") or header_key or uuid4().hex
    )[:128]
    resource_id = kwargs.get("resource_id") or body.get("id")
    patient_id = str(
        kwargs.get("patient_id") or _ref_uuid(body.get("patient_id") or body.get("patient"), "Patient")
        or _ref_uuid(body.get("subject"), "Patient") or ""
    )
    encounter_id = str(
        kwargs.get("encounter_id") or _ref_uuid(body.get("encounter_id") or body.get("encounter"), "Encounter")
        or ""
    )
    digest_body = {str(k): v for k, v in body.items() if k != "idempotency_key"}
    request_digest = digest_json({
        "resource_type": rtype, "operation": op,
        "resource_id": str(resource_id or ""), "payload": digest_body,
    })
    existing = FHIRWriteMapping.objects.filter(idempotency_key=idem_key).first()
    if existing is not None:
        if existing.request_digest != request_digest:
            log_operation(scope, rtype, "WRITE", decision="DENY",
                          query_digest=request_digest, reason_codes=["FHIR_IDEMPOTENCY_CONFLICT"])
            raise fhir_error("FHIR_IDEMPOTENCY_CONFLICT", "同幂等键请求摘要不一致", 409, issue="conflict")
        if existing.status == "APPLIED" and existing.target_command_id:
            replayed = _replay(rtype, existing.target_command_id)
            if replayed is not None:
                log_operation(scope, rtype, "WRITE", resource_id=existing.target_command_id,
                              query_digest=request_digest, decision="ALLOW",
                              reason_codes=["IDEMPOTENT_REPLAY"], object_refs=[existing.target_command_id])
                return replayed | {"replayed": True, "replay": True}
        raise fhir_error("FHIR_IDEMPOTENCY_CONFLICT", "同幂等键请求正在处理或已失败", 409, issue="conflict")
    if not patient_id and not encounter_id:
        log_operation(scope, rtype, "WRITE", decision="DENY", reason_codes=["FHIR_WRITE_FORBIDDEN"])
        raise fhir_error("FHIR_WRITE_FORBIDDEN", "缺少显式患者或就诊引用", 403, issue="forbidden")
    if encounter_id and not patient_id:
        try:
            enc = pr.get_encounter(encounter_id)
            patient_id = str(enc.get("patient_id") or "")
        except Exception:
            enc = None
        if not patient_id:
            log_operation(scope, rtype, "WRITE", decision="DENY", reason_codes=["FHIR_OBJECT_NOT_FOUND"])
            raise fhir_error("FHIR_OBJECT_NOT_FOUND", "就诊不存在", 404, issue="not-found")
    decision = authorize_object(scope, rtype, "WRITE",
                                patient_id=patient_id or None, encounter_id=encounter_id or None)
    if not decision["allowed"]:
        log_operation(scope, rtype, "WRITE", resource_id=resource_id, decision="DENY",
                      query_digest=request_digest,
                      reason_codes=[decision.get("reason_code") or "FHIR_WRITE_FORBIDDEN"])
        audit_fhir(scope, "WRITE", rtype, resource_id or rtype, "DENY", "FHIR_WRITE_FORBIDDEN")
        raise fhir_error("FHIR_WRITE_FORBIDDEN", "统一策略拒绝写入或跨患者写入", 403, issue="forbidden")
    client_pk = scope.get("client_pk")
    client_row = None
    if client_pk:
        try:
            client_row = FHIRClient.objects.filter(pk=client_pk).first()
        except Exception:
            client_row = None
    try:
        with transaction.atomic():
            mapping = FHIRWriteMapping.objects.create(
                request_id=digest_json({"idempotency_key": idem_key, "digest": request_digest})[:64],
                client=client_row, resource_type=rtype,
                target_module="orders_med" if rtype.startswith("Medication") else "emr",
                idempotency_key=idem_key, request_digest=request_digest,
                status="ACCEPTED", version=0, created_at=timezone.now(),
            )
    except IntegrityError:
        existing = FHIRWriteMapping.objects.filter(idempotency_key=idem_key).first()
        if existing is not None and existing.request_digest == request_digest and \
                existing.status == "APPLIED" and existing.target_command_id:
            replayed = _replay(rtype, existing.target_command_id)
            if replayed is not None:
                return replayed | {"replayed": True, "replay": True}
        raise fhir_error("FHIR_IDEMPOTENCY_CONFLICT", "并发写幂等冲突", 409, issue="conflict")
    try:
        result = _dispatch(scope, rtype, op, body, resource_id=resource_id,
                           patient_id=patient_id, encounter_id=encounter_id,
                           idem_key=idem_key, request_digest=request_digest)
    except DomainError as exc:
        _mark_rejected(mapping, exc)
        mapped = _map_target_error(exc)
        log_operation(scope, rtype, "WRITE", resource_id=resource_id, query_digest=request_digest,
                      decision="DENY", reason_codes=[mapped.code])
        audit_fhir(scope, "WRITE", rtype, resource_id or rtype, "DENY", mapped.code)
        raise mapped from exc
    except Exception as exc:
        _mark_rejected(mapping, None)
        mapped = fhir_error("FHIR_DEPENDENCY_UNAVAILABLE", "目标领域门面暂不可用", 503,
                            issue="transient")
        log_operation(scope, rtype, "WRITE", resource_id=resource_id, query_digest=request_digest,
                      decision="DENY", reason_codes=[mapped.code])
        raise mapped from exc
    resource = _normalize_result(result, rtype)
    rid = str(resource.get("id") or resource_id or patient_id or "")
    FHIRWriteMapping.objects.filter(pk=mapping.pk).update(
        status="APPLIED", target_command_id=rid, version=mapping.version + 1,
    )
    log_operation(scope, rtype, "WRITE", resource_id=rid, query_digest=request_digest,
                  decision="ALLOW", reason_codes=["WRITE_MAPPED"], object_refs=[rid],
                  latency_ms=int((time.time() - started) * 1000))
    audit_fhir(scope, "WRITE", rtype, rid, "ALLOW", "WRITE_MAPPED")
    return resource | {"resource": resource, "operation": op, "replayed": False, "replay": False}


def _dispatch(scope, rtype, op, body, *, resource_id, patient_id, encounter_id,
              idem_key, request_digest):
    actor = scope.get("actor")
    if rtype in ("MedicationRequest", "MedicationAdministration"):
        return orders.submit_fhir_command(
            actor=actor, resource_type=rtype, operation=op, payload=body,
            resource_id=resource_id, patient_id=patient_id or None,
            encounter_id=encounter_id or None,
            tenant_id=scope.get("tenant") or "default", purpose=scope.get("purpose") or "CLINICAL",
            idempotency_key=idem_key, request_digest=request_digest,
            actor_id=actor_id(actor) if actor is not None else None,
        )
    if not patient_id or not encounter_id:
        raise fhir_error("FHIR_WRITE_FORBIDDEN", "创建文书必须显式提供患者与就诊引用", 403,
                         issue="forbidden")
    content = body.get("content_json") if "content_json" in body else body.get("content")
    if content is None:
        content = {}
    dto = emr.create_clinical_document(
        command={
            "patient_id": patient_id, "encounter_id": encounter_id,
            "note_type": body.get("note_type") or body.get("type") or "PROGRESS",
            "content_json": content if isinstance(content, dict) else {"text": str(content)},
            "actor_id": actor_id(actor) if actor is not None else None,
        },
        actor=actor,
    )
    return dto


def _normalize_result(result, rtype):
    if isinstance(result, dict) and result.get("resourceType") == rtype:
        return dict(result)
    if isinstance(result, dict):
        mapped = map_resource(result, rtype)
        return mapped
    raise fhir_error("FHIR_DEPENDENCY_UNAVAILABLE", "目标门面返回结果无法映射", 503, issue="transient")


def _replay(rtype, target_id):
    try:
        dto = fetch_resource(rtype, target_id)
    except Exception:
        dto = None
    if dto is None:
        try:
            dto = orders.get_order_ref(target_id) if rtype == "MedicationRequest" else None
        except Exception:
            dto = None
    if dto is None:
        return None
    resource = map_resource(dto, rtype)
    return resource | {"resource": resource}
