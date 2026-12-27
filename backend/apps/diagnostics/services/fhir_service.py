"""统一对象访问策略的 FHIR 只读适配与白名单写映射。"""

from __future__ import annotations

from apps.orders_med import facade as orders

from ..models import FhirResourceMap, ImagingReport, LabReport, Specimen
from .access_guard import (
    enforce_decision, evaluate_clinical_object_access, resolve_local_object,
)
from .access_query import get_detail, list_objects
from .common import error, uuid_value
from .specimen_flow import apply_specimen, collect_specimen, handover_specimen, receive_specimen
from .specimen_terminal import (
    cancel_specimen, consume_specimen, dispose_specimen, recollect_specimen, reject_specimen,
)
from .reports_imaging import amend_imaging_report
from .reports_lab import amend_lab_report

READ_TYPES = ("DiagnosticReport", "Specimen", "Observation", "ImagingStudy")
WRITE_TYPES = ("DiagnosticReport", "Specimen")
SPECIMEN_OPERATIONS = {
    "apply", "create", "collect", "handover", "receive", "reject", "recollect",
    "consume", "dispose", "cancel",
}
DIAGNOSTIC_REPORT_OPS = {"amend", "revise", "update"}
SEARCH_KIND = {
    "DiagnosticReport": "report", "ImagingStudy": "imaging_report",
    "Specimen": "specimen", "Observation": "lab_report",
}


def _fhir_lookup(resource_type, resource_id, tenant_id="default"):
    mapping = FhirResourceMap.objects.filter(
        resource_type=resource_type, resource_id=str(resource_id),
    ).first()
    if mapping is not None and mapping.tenant_id == (tenant_id or "default"):
        return mapping.local_type, mapping.local_id
    if mapping is not None:
        return mapping.local_type, mapping.local_id
    guess_types = {
        "DiagnosticReport": ("report", "lab_report", "imaging_report"),
        "ImagingStudy": ("imaging_report",),
        "Specimen": ("specimen",),
        "Observation": ("lab_report",),
    }.get(resource_type, ())
    for kind in guess_types:
        local_type, obj = resolve_local_object(kind, resource_id)
        if obj is not None:
            return local_type, obj.pk
    return None, None


def _wrap_fhir(resource_type, resource_id, data: dict) -> dict:
    wrapped = dict(data)
    wrapped["resourceType"] = resource_type
    wrapped["fhir_id"] = str(resource_id)
    wrapped["id"] = str(resource_id)
    return wrapped


def fhir_read(
    actor,
    resource_type,
    resource_id=None,
    *,
    patient_id=None,
    encounter_id=None,
    purpose="CLINICAL",
    tenant_id="default",
    search_params=None,
    limit=50,
    offset=0,
):
    rtype = str(resource_type or "").strip()
    if rtype not in READ_TYPES:
        error("ACCESS_FHIR_UNSUPPORTED", f"不支持读取的 FHIR 资源: {rtype}", 422)
    if resource_id is not None:
        local_type, local_id = _fhir_lookup(rtype, resource_id, tenant_id)
        if local_type is None:
            guess = {
                "DiagnosticReport": "report", "ImagingStudy": "imaging_report",
                "Specimen": "specimen", "Observation": "lab_report",
            }[rtype]
            detail = get_detail(
                actor, guess, resource_id, patient_id=patient_id,
                encounter_id=encounter_id, purpose=purpose, tenant_id=tenant_id,
            )
            local_type, local_id = detail.get("resource_type"), detail.get("report_id") or detail.get("specimen_id") or resource_id
        data = get_detail(
            actor, local_type, local_id, patient_id=patient_id,
            encounter_id=encounter_id, purpose=purpose, tenant_id=tenant_id,
        )
        return _wrap_fhir(rtype, resource_id, data)
    params = search_params if isinstance(search_params, dict) else {}
    kind = SEARCH_KIND[rtype]
    status = params.get("status")
    result = list_objects(
        actor, resource_type=kind, patient_id=patient_id, encounter_id=encounter_id,
        purpose=purpose, tenant_id=tenant_id, status=status, limit=limit, offset=offset,
    )
    entries = []
    for item in result.get("items", []):
        rid = item.get("report_id") or item.get("specimen_id") or item.get("id")
        entries.append({"resource": _wrap_fhir(rtype, rid, item)})
    return {
        "resourceType": "Bundle", "type": "searchset",
        "total": result.get("count", len(entries)), "entry": entries,
        "masked": result.get("masked", False),
        "decision": result.get("decision"),
    }


def _check_payload_binding(payload: dict, obj) -> None:
    for key in ("patient_id", "encounter_id"):
        if key in payload and payload[key] not in (None, "") and str(payload[key]) != str(getattr(obj, key)):
            error("ACCESS_DENIED", "禁止跨患者或跨就诊写入", 403)
    if "order_id" in payload and hasattr(obj, "order_id"):
        if payload["order_id"] not in (None, "") and str(payload["order_id"]) != str(obj.order_id):
            error("SPEC_BINDING_IMMUTABLE", "禁止改绑医嘱", 409)


def fhir_write(
    actor,
    resource_type,
    operation,
    payload,
    *,
    resource_id=None,
    patient_id=None,
    encounter_id=None,
    tenant_id="default",
    purpose="CLINICAL",
    idempotency_key="",
):
    rtype = str(resource_type or "").strip()
    op = str(operation or "").strip().lower()
    if rtype not in WRITE_TYPES:
        error("ACCESS_FHIR_UNSUPPORTED", "非白名单 FHIR 资源禁止写入", 422)
    if not isinstance(payload, dict):
        error("INVALID_REQUEST_422", "FHIR 写负载必须为对象", 422)
    body = dict(payload)
    if rtype == "DiagnosticReport":
        if op not in DIAGNOSTIC_REPORT_OPS:
            error("ACCESS_WRITE_FORBIDDEN", "DiagnosticReport 仅支持修订命令", 403)
        report_id = resource_id or body.get("report_id") or body.get("id")
        if not report_id:
            error("INVALID_REQUEST_422", "缺少 report_id", 422)
        decision = evaluate_clinical_object_access(
            actor, "report", "WRITE", patient_id=patient_id,
            encounter_id=encounter_id, object_id=report_id,
            purpose=purpose, tenant_id=tenant_id,
        )
        enforce_decision(decision)
        obj = decision.resolved_object
        _check_payload_binding(body, obj)
        key = str(body.get("idempotency_key") or idempotency_key or "")
        if decision.object_type == "lab_report":
            content = body.get("result_json")
            if content is None:
                content = body.get("content")
            result = amend_lab_report(
                obj.pk, result_json=content,
                change_reason=str(body.get("change_reason") or body.get("reason") or ""),
                actor=actor, idempotency_key=key,
            )
        else:
            content = body.get("report_json")
            if content is None:
                content = body.get("content")
            result = amend_imaging_report(
                obj.pk, report_json=content,
                change_reason=str(body.get("change_reason") or body.get("reason") or ""),
                actor=actor, idempotency_key=key,
            )
        return {"resourceType": rtype, "operation": op, **result}

    if op not in SPECIMEN_OPERATIONS:
        error("ACCESS_WRITE_FORBIDDEN", "Specimen 写操作不在白名单", 403)
    key = str(body.get("idempotency_key") or idempotency_key or "")
    if op in ("apply", "create"):
        order_id = body.get("order_id")
        order = orders.get_order_for_diagnostics(order_id)
        if order is None:
            error("ORDER_NOT_FOUND_404", "医嘱不存在", 404)
        decision = evaluate_clinical_object_access(
            actor, "specimen", "WRITE", patient_id=order["patient_id"],
            encounter_id=order["encounter_id"], purpose=purpose, tenant_id=tenant_id,
        )
        enforce_decision(decision)
        result = apply_specimen(
            order_id, patient_id=body.get("patient_id"), encounter_id=body.get("encounter_id"),
            item_codes=body.get("item_codes"), barcode=body.get("barcode"),
            container_type=str(body.get("container_type") or ""),
            actor=actor, idempotency_key=key,
        )
        return {"resourceType": rtype, "operation": op, **result}
    spec_id = resource_id or body.get("specimen_id") or body.get("id")
    if not spec_id:
        error("INVALID_REQUEST_422", "缺少 specimen_id", 422)
    decision = evaluate_clinical_object_access(
        actor, "specimen", "WRITE", patient_id=patient_id,
        encounter_id=encounter_id, object_id=spec_id, purpose=purpose, tenant_id=tenant_id,
    )
    enforce_decision(decision)
    obj = decision.resolved_object
    _check_payload_binding(body, obj)
    expected_version = body.get("expected_version")
    if op == "collect":
        result = collect_specimen(
            obj.pk, barcode=body.get("barcode"), container_type=body.get("container_type"),
            collected_at=body.get("collected_at"), expected_version=expected_version,
            actor=actor, idempotency_key=key,
        )
    elif op == "handover":
        result = handover_specimen(
            obj.pk, to_user_id=body.get("to_user_id"), transport_note=body.get("transport_note", ""),
            at=body.get("at"), expected_version=expected_version,
            actor=actor, idempotency_key=key,
        )
    elif op == "receive":
        result = receive_specimen(
            obj.pk, barcode=body.get("barcode"), receiver_id=body.get("receiver_id"),
            received_at=body.get("received_at"), expected_version=expected_version,
            actor=actor, idempotency_key=key,
        )
    elif op == "reject":
        result = reject_specimen(
            obj.pk, reason_code=body.get("reason_code"), reason_text=body.get("reason_text", ""),
            expected_version=expected_version, actor=actor, idempotency_key=key,
        )
    elif op == "recollect":
        result = recollect_specimen(
            obj.pk, new_barcode=body.get("new_barcode") or body.get("barcode"),
            reason_code=str(body.get("reason_code") or "RECOLLECT"),
            item_codes=body.get("item_codes"), actor=actor, idempotency_key=key,
        )
    elif op == "consume":
        result = consume_specimen(
            obj.pk, expected_version=expected_version, actor=actor, idempotency_key=key,
        )
    elif op == "dispose":
        result = dispose_specimen(
            obj.pk, expected_version=expected_version, actor=actor, idempotency_key=key,
        )
    else:
        result = cancel_specimen(
            obj.pk, reason=str(body.get("reason") or ""),
            expected_version=expected_version, actor=actor, idempotency_key=key,
        )
    return {"resourceType": rtype, "operation": op, **result}


def map_fhir_resource(
    resource_type,
    resource_id,
    local_type,
    local_id,
    *,
    patient_id=None,
    encounter_id=None,
    tenant_id="default",
    actor=None,
):
    key = uuid_value(local_id, code="INVALID_REQUEST_422", status=422)
    local_kind, obj = resolve_local_object(local_type, key, object_type=local_type)
    if obj is None:
        error("ACCESS_OBJECT_NOT_FOUND", "本地对象不存在", 404)
    patient = patient_id or getattr(obj, "patient_id", None)
    encounter = encounter_id or getattr(obj, "encounter_id", None)
    if not patient or not encounter:
        error("ACCESS_SCOPE_MISSING", "缺少患者或就诊范围", 400)
    if actor is not None:
        decision = evaluate_clinical_object_access(
            actor, "object", "WRITE", patient_id=patient, encounter_id=encounter,
            purpose="CLINICAL", tenant_id=tenant_id,
        )
        enforce_decision(decision)
    row, created = FhirResourceMap.objects.get_or_create(
        resource_type=str(resource_type), resource_id=str(resource_id),
        defaults={
            "local_type": local_kind, "local_id": obj.pk,
            "patient_id": patient, "encounter_id": encounter,
            "tenant_id": str(tenant_id or "default"),
        },
    )
    if not created:
        row.local_type = local_kind
        row.local_id = obj.pk
        row.patient_id = patient
        row.encounter_id = encounter
        row.tenant_id = str(tenant_id or "default")
        row.version = int(row.version or 0) + 1
        row.save(update_fields=["local_type", "local_id", "patient_id", "encounter_id",
                                "tenant_id", "version", "updated_at"])
    return {
        "resource_type": row.resource_type, "resource_id": row.resource_id,
        "local_type": row.local_type, "local_id": str(row.local_id),
        "patient_id": str(row.patient_id), "encounter_id": str(row.encounter_id),
    }
