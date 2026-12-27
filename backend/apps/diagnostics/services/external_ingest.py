"""LIS/PACS 外部结果入站主流程：鉴权、去重、空结果、隔离与停嘱防覆写。"""

from __future__ import annotations

from django.db import IntegrityError, transaction
from django.db.models import Max

from apps.kernel import facade as kernel

from ..models import (
    ExternalMessage, ExternalQuarantine, ImagingReport, LabReport, Specimen,
)
from .common import db_now, digest, emit_domain, error, jsonable
from .external_auth import authenticate_sender
from .external_match import detect_empty_result, is_late_after_stop, match_external_identity
from .reports_common import ensure_fhir_map, snapshot_hash

SECURITY_KEYS = {"signature", "timestamp", "password", "shared_secret", "certificate_fingerprint"}
META_AUTH_KEYS = {
    "sender_code", "sender_type", "msg_no", "msg_type", "message_version", "version",
    "order_no", "local_order_no", "patient_no", "specimen_barcode", "barcode",
    "accession_no", "stop_version", "channel", "idempotency_key", "trace_id",
}
SYSTEM_STAFF = {"id": "external", "username": "external_gateway", "role": "external_system"}


def _duplicate_result(existing: ExternalMessage) -> dict:
    stored = existing.response_json or {}
    return {
        "outcome": "DUPLICATE",
        "duplicate": True,
        "original_outcome": existing.outcome,
        "code": "EXT_DUPLICATE_MSG",
        "http_status": 200,
        "message_id": str(existing.pk),
        "report_id": stored.get("report_id"),
        "quarantine_id": stored.get("quarantine_id"),
        "late_after_stop": bool(stored.get("late_after_stop", existing.outcome == "LATE_AFTER_STOP")),
        "status": stored.get("status"),
        "channel": existing.channel,
    }


def _normalize_input(
    payload=None, *, sender_code=None, msg_no=None, msg_type=None, order_no=None,
    patient_no=None, specimen_barcode=None, accession_no=None, result_json=None,
    report_json=None, observations=None, items=None, stop_version=None,
    message_version=None, signature=None, timestamp=None,
    certificate_fingerprint=None, channel=None, extra=None,
):
    if isinstance(payload, dict):
        data = dict(payload)
        nested = data.get("payload") if isinstance(data.get("payload"), dict) else None
        envelope = data
        business = dict(nested) if nested is not None else {
            key: value for key, value in data.items() if key not in SECURITY_KEYS
        }
    else:
        envelope = {}
        business = {}
        data = {}
    if extra:
        for key, value in extra.items():
            if key in {"actor", "idempotency_key"}:
                continue
            data.setdefault(key, value)
            if payload is None and key not in SECURITY_KEYS:
                business[key] = value
    sender = sender_code or data.get("sender_code") or business.get("sender_code")
    msg = msg_no or data.get("msg_no") or business.get("msg_no")
    mtype = msg_type or data.get("msg_type") or business.get("msg_type")
    order_text = order_no or data.get("order_no") or data.get("local_order_no") or business.get("order_no") or business.get("local_order_no")
    patient_text = patient_no or data.get("patient_no") or business.get("patient_no")
    s_barcode = specimen_barcode or data.get("specimen_barcode") or data.get("barcode") or business.get("specimen_barcode") or business.get("barcode")
    acc = accession_no or data.get("accession_no") or business.get("accession_no")
    stop_val = stop_version if stop_version is not None else (
        message_version if message_version is not None else data.get("stop_version")
    )
    if stop_val is None:
        stop_val = data.get("message_version", business.get("stop_version", 0))
    sig = signature if signature is not None else data.get("signature")
    ts = timestamp if timestamp is not None else data.get("timestamp")
    cert = certificate_fingerprint if certificate_fingerprint is not None else data.get("certificate_fingerprint")
    resolved_result = result_json if result_json is not None else (
        report_json if report_json is not None else (
            data.get("result_json") if data.get("result_json") is not None
            else business.get("result_json")
        )
    )
    resolved_report = report_json if report_json is not None else (
        data.get("report_json") if data.get("report_json") is not None
        else business.get("report_json")
    )
    return {
        "data": data, "envelope": envelope, "business": business,
        "sender_code": sender, "msg_no": msg, "msg_type": mtype,
        "order_no": order_text, "patient_no": patient_text,
        "specimen_barcode": s_barcode, "accession_no": acc,
        "result_json": resolved_result, "report_json": resolved_report,
        "observations": observations, "items": items,
        "stop_version": stop_val, "signature": sig, "timestamp": ts,
        "certificate_fingerprint": cert, "channel": channel or data.get("channel") or business.get("channel"),
    }


def _extract_content(channel: str, norm: dict) -> dict:
    if norm.get("report_json") is not None:
        content = norm["report_json"]
    elif norm.get("result_json") is not None:
        content = norm["result_json"]
    else:
        business = norm["business"]
        if channel == "LIS":
            content = business.get("result") if isinstance(business.get("result"), dict) else None
            content = content if content is not None else business
        else:
            content = business.get("report") if isinstance(business.get("report"), dict) else None
            content = content if content is not None else business
    if isinstance(content, list):
        content = {"items": content} if channel == "LIS" else {"findings": content}
    if not isinstance(content, dict):
        content = {}
    if norm.get("observations") is not None and "observations" not in content:
        content = {**content, "observations": norm["observations"]}
    if norm.get("items") is not None and "items" not in content:
        content = {**content, "items": norm["items"]}
    return content


def _safe_payload(business: dict) -> dict:
    return jsonable({k: v for k, v in business.items() if k not in SECURITY_KEYS})


def _persist_quarantine(
    *, sender_code, msg_no, channel, msg_type, norm, content, safe_payload, payload_hash,
    outcome, reason_code, code, message, status_code,
):
    now = db_now()
    ext_msg = ExternalMessage.objects.create(
        sender_code=sender_code, msg_no=msg_no, msg_type=msg_type,
        channel=channel, payload_hash=payload_hash,
        local_order_no=str(norm.get("order_no") or ""),
        specimen_barcode=str(norm.get("specimen_barcode") or ""),
        accession_no=str(norm.get("accession_no") or ""),
        patient_no=str(norm.get("patient_no") or ""),
        outcome=outcome, stop_version=max(0, int(norm.get("stop_version") or 0)),
        raw_payload=safe_payload, response_json={}, received_at=now,
    )
    quarantine = ExternalQuarantine.objects.create(
        message=ext_msg, reason_code=reason_code, raw_payload=safe_payload, status="OPEN",
    )
    result = {
        "outcome": outcome, "code": code, "http_status": status_code,
        "message_id": str(ext_msg.pk), "quarantine_id": str(quarantine.pk),
        "reason_code": reason_code, "channel": channel, "report_id": None,
        "late_after_stop": False,
    }
    ext_msg.response_json = jsonable(result)
    ext_msg.version = 1
    ext_msg.updated_at = now
    ext_msg.save(update_fields=["response_json", "version", "updated_at"])
    emit_domain(
        staff=SYSTEM_STAFF, stream_type="external_message", stream_id=ext_msg.pk,
        action="EXTERNAL_INGEST_REJECTED", resource_type="external_message",
        resource_id=ext_msg.pk,
        events=[("ExternalMessageQuarantined", {
            "message_id": str(ext_msg.pk), "outcome": outcome,
            "reason_code": reason_code, "channel": channel,
        })],
        outbox=[("diagnostics.external.quarantine", {
            "message_id": str(ext_msg.pk), "quarantine_id": str(quarantine.pk),
            "reason_code": reason_code,
        })],
        detail={"message_id": str(ext_msg.pk), "quarantine_id": str(quarantine.pk),
                "outcome": outcome, "reason_code": reason_code},
    )
    result["_raise"] = True
    return result


def _create_message_and_report(
    *, sender_code, msg_no, channel, msg_type, norm, content, safe_payload,
    payload_hash, matched, stop_state, now,
):
    order = matched["order"]
    specimen = matched.get("specimen")
    late = bool(stop_state["late"])
    if channel == "LIS":
        specimen = kernel.lock_one(Specimen, specimen.pk)
        report_ids = sorted(LabReport.objects.filter(specimen=specimen).values_list("pk", flat=True))
        locked = kernel.lock_rows(LabReport, report_ids) if report_ids else []
        next_ver = max([int(row.version) for row in locked] or [0]) + 1
    else:
        if specimen is not None:
            specimen = kernel.lock_one(Specimen, specimen.pk)
        report_ids = sorted(ImagingReport.objects.filter(order_id=order["order_id"]).values_list("pk", flat=True))
        locked = kernel.lock_rows(ImagingReport, report_ids) if report_ids else []
        next_ver = max([int(row.version) for row in locked] or [0]) + 1
    ext_msg = ExternalMessage.objects.create(
        sender_code=sender_code, msg_no=msg_no, msg_type=msg_type,
        channel=channel, payload_hash=payload_hash,
        local_order_no=str(order["order_no"]),
        specimen_barcode=str(norm.get("specimen_barcode") or ""),
        accession_no=str(norm.get("accession_no") or ""),
        patient_no=str(norm.get("patient_no") or ""),
        outcome="LATE_AFTER_STOP" if late else "ACCEPTED",
        stop_version=max(0, int(norm.get("stop_version") or 0)),
        raw_payload=safe_payload, response_json={}, received_at=now,
    )
    status = "LATE_AFTER_STOP" if late else "DRAFT"
    if channel == "LIS":
        report = LabReport.objects.create(
            specimen=specimen, order_id=order["order_id"],
            patient_id=order["patient_id"], encounter_id=order["encounter_id"],
            version=next_ver, status=status, result_json=content,
            snapshot_hash=snapshot_hash(content=content, version=next_ver, owner_key=str(specimen.pk)),
            current=False, late_after_stop=late, source_message_id=ext_msg.pk,
            rule_version=str(norm["data"].get("rule_version", "")), updated_at=now,
        )
        ensure_fhir_map(
            resource_type="DiagnosticReport", resource_id=str(report.pk),
            local_type="lab_report", local_id=report.pk,
            patient_id=report.patient_id, encounter_id=report.encounter_id,
        )
        report_type = "lab"
    else:
        report = ImagingReport.objects.create(
            order_id=order["order_id"],
            accession_no=str(norm.get("accession_no") or norm.get("specimen_barcode") or order["order_no"]),
            patient_id=order["patient_id"], encounter_id=order["encounter_id"],
            version=next_ver, status=status, report_json=content,
            snapshot_hash=snapshot_hash(content=content, version=next_ver, owner_key=str(order["order_id"])),
            current=False, late_after_stop=late, source_message_id=ext_msg.pk,
            rule_version=str(norm["data"].get("rule_version", "")), updated_at=now,
        )
        ensure_fhir_map(
            resource_type="DiagnosticReport", resource_id=str(report.pk),
            local_type="imaging_report", local_id=report.pk,
            patient_id=report.patient_id, encounter_id=report.encounter_id,
        )
        ensure_fhir_map(
            resource_type="ImagingStudy", resource_id=str(report.pk),
            local_type="imaging_report", local_id=report.pk,
            patient_id=report.patient_id, encounter_id=report.encounter_id,
        )
        report_type = "imaging"
    result = {
        "outcome": "LATE_AFTER_STOP" if late else "ACCEPTED",
        "code": "EXT_LATE_AFTER_STOP" if late else "EXT_INGESTED",
        "http_status": 202 if late else 200,
        "message_id": str(ext_msg.pk), "report_id": str(report.pk),
        "quarantine_id": None, "late_after_stop": late,
        "status": report.status, "version": next_ver, "channel": channel,
        "report_type": report_type,
    }
    ext_msg.response_json = jsonable(result)
    ext_msg.version = 1
    ext_msg.updated_at = now
    ext_msg.save(update_fields=["response_json", "version", "updated_at"])
    events = [("ExternalResultIngested", {
        "message_id": str(ext_msg.pk), "outcome": result["outcome"],
        "channel": channel, "report_id": str(report.pk),
    })]
    if late:
        events.append(("ReportLateArchived", {
            "report_id": str(report.pk), "report_type": report_type,
            "order_id": str(order["order_id"]), "late_after_stop": True,
        }))
    outbox_topic = "diagnostics.report.late.archived" if late else "diagnostics.external.accepted"
    emit_domain(
        staff=SYSTEM_STAFF, stream_type="external_message", stream_id=ext_msg.pk,
        action="EXTERNAL_INGEST", resource_type="external_message", resource_id=ext_msg.pk,
        events=events,
        outbox=[(outbox_topic, {
            "message_id": str(ext_msg.pk), "report_id": str(report.pk),
            "report_type": report_type, "late_after_stop": late,
        })],
        detail={"message_id": str(ext_msg.pk), "report_id": str(report.pk),
                "outcome": result["outcome"], "channel": channel},
    )
    return result


def ingest_external_message(payload=None, **kwargs):
    actor = kwargs.pop("actor", None)
    idempotency_key = kwargs.pop("idempotency_key", "")
    norm = _normalize_input(payload, extra=kwargs)
    sender_code = str(norm["sender_code"] or "").strip()
    msg_no = str(norm["msg_no"] or "").strip()
    business_payload = norm["business"]
    # 认证：兼容结果载荷签名与信封签名
    candidates = [business_payload]
    core_payload = {k: v for k, v in business_payload.items() if k not in META_AUTH_KEYS}
    if core_payload and core_payload != business_payload:
        candidates.append(core_payload)
    clean_envelope = {k: v for k, v in (norm["envelope"] or {}).items() if k not in SECURITY_KEYS}
    if clean_envelope and clean_envelope not in candidates:
        candidates.append(clean_envelope)
    if norm["envelope"] and norm["envelope"] not in candidates:
        candidates.append(norm["envelope"])
    identity = None
    last_error = None
    for candidate_payload in candidates:
        try:
            identity = authenticate_sender(
                sender_code, signature=norm["signature"], timestamp=norm["timestamp"],
                payload=candidate_payload,
                certificate_fingerprint=norm["certificate_fingerprint"],
            )
            break
        except Exception as exc:
            last_error = exc
    if identity is None:
        raise last_error
    if not msg_no:
        error("INVALID_REQUEST_422", "缺少 msg_no", 422)
    channel = str(norm.get("channel") or identity.sender_type or "").strip().upper()
    if channel not in ("LIS", "PACS"):
        error("INVALID_REQUEST_422", "消息通道非法", 422)
    msg_type = str(norm.get("msg_type") or ("LAB_RESULT" if channel == "LIS" else "IMAGING_RESULT"))
    payload_hash = digest(
        {"channel": channel, "msg_no": msg_no, "payload": business_payload},
        purpose="diag-ext-payload",
    )
    existing = ExternalMessage.objects.filter(
        sender_code=identity.sender_code, msg_no=msg_no,
    ).first()
    if existing is not None:
        return _duplicate_result(existing)
    content = _extract_content(channel, norm)
    safe_payload = _safe_payload(business_payload)
    try:
        with transaction.atomic():
            empty = detect_empty_result(channel, content, business_payload)
            if empty:
                result = _persist_quarantine(
                    sender_code=identity.sender_code, msg_no=msg_no, channel=channel,
                    msg_type=msg_type, norm=norm, content=content, safe_payload=safe_payload,
                    payload_hash=payload_hash, outcome="REJECTED_EMPTY",
                    reason_code="EMPTY_RESULT", code="EXT_EMPTY_RESULT",
                    message="解析后结果为空，拒绝入站并隔离", status_code=422,
                )
            else:
                matched = match_external_identity(
                    channel, order_no=norm["order_no"], patient_no=norm["patient_no"],
                    specimen_barcode=norm["specimen_barcode"], accession_no=norm["accession_no"],
                )
                if not matched.get("ok"):
                    result = _persist_quarantine(
                        sender_code=identity.sender_code, msg_no=msg_no, channel=channel,
                        msg_type=msg_type, norm=norm, content=content, safe_payload=safe_payload,
                        payload_hash=payload_hash, outcome="QUARANTINED",
                        reason_code=matched["reason_code"], code=matched["error_code"],
                        message="外部消息身份三元组不匹配，已进入隔离",
                        status_code=int(matched.get("http_status", 409)),
                    )
                    result["detail"] = matched.get("detail") or {}
                else:
                    stop_state = is_late_after_stop(
                        matched["order"], channel, norm["stop_version"],
                    )
                    result = _create_message_and_report(
                        sender_code=identity.sender_code, msg_no=msg_no, channel=channel,
                        msg_type=msg_type, norm=norm, content=content,
                        safe_payload=safe_payload, payload_hash=payload_hash,
                        matched=matched, stop_state=stop_state, now=db_now(),
                    )
    except IntegrityError:
        existing = ExternalMessage.objects.filter(
            sender_code=identity.sender_code, msg_no=msg_no,
        ).first()
        if existing is not None:
            return _duplicate_result(existing)
        raise
    if result.pop("_raise", False):
        detail = {k: v for k, v in result.items() if k not in {"detail"}}
        if isinstance(result.get("detail"), dict):
            detail.update(result["detail"])
        raise error_code_error(result, detail)
    return result


def error_code_error(result: dict, detail: dict):
    from dawn_his.exceptions import DomainError

    code = result.get("code") or "EXT_INGEST_FAILED"
    messages = {
        "EXT_EMPTY_RESULT": "解析后结果为空，拒绝入站",
        "EXT_PATIENT_MISMATCH": "患者号不匹配，已进入隔离",
        "EXT_ORDER_MISMATCH": "申请号不匹配，已进入隔离",
        "EXT_AMBIGUOUS_ORDER": "一号多单，已进入隔离",
        "EXT_BARCODE_MISMATCH": "标本条码/accession 不匹配，已进入隔离",
    }
    return DomainError(code, messages.get(code, "外部消息校验失败"), int(result.get("http_status", 409)), detail)
