"""HL7 ORU^R01 结果映射：身份隔离、医嘱/标本定位、检验/检查通道与停嘱迟到。"""

from __future__ import annotations

from apps.diagnostics import facade as diagnostics
from apps.orders_med import facade as orders

from .common import digest_json, uuid_or_none
from .hl7_parser import HL7MessageError, find_segment, hl7_value, segments_by_name
from .hl7_mapping import (
    _event_time, _is_stale, _prior_duplicate, _seg_value, _summary,
    parse_hl7_ts, record_mapping, resolve_patient,
)


def _impl():
    return None


def _infer_channel(parsed, explicit=None):
    if explicit:
        text = str(explicit).strip().upper()
        return "PACS" if text in ("PACS", "RIS", "IMAGING", "IMG") else "LIS"
    for obx in segments_by_name(parsed, "OBX"):
        value_type = str(_seg_value(obx, 2)).upper()
        code = str(_seg_value(obx, 3, 0)).upper()
        if value_type in ("RP", "ED") or code.startswith(("IMG", "US", "CT", "MR", "XR", "PACS")):
            return "PACS"
    sect = str(hl7_value(parsed, "OBR", 24, default="") or "").upper()
    code = str(hl7_value(parsed, "OBR", 4, comp=0, default="") or "").upper()
    text = str(hl7_value(parsed, "OBR", 4, comp=1, default="") or "").upper()
    if sect in ("RAD", "IMG", "PACS") or code.startswith(("IMG", "RAD", "PACS")) or \
            any(token in text for token in ("PACS", "IMAGING", "RADIOLOGY", "影像")):
        return "PACS"
    return "LIS"


def _oru_items(parsed):
    items = []
    for obx in segments_by_name(parsed, "OBX"):
        code = _seg_value(obx, 3, 0)
        name = _seg_value(obx, 3, 1)
        value = _seg_value(obx, 5, 0)
        if not code and not value:
            continue
        items.append({
            "item_code": code, "name": name, "value": value,
            "unit": _seg_value(obx, 6, 0), "reference_range": _seg_value(obx, 7, 0),
            "abnormal_flag": _seg_value(obx, 8, 0), "status": _seg_value(obx, 11, 0) or "F",
            "value_type": _seg_value(obx, 2, 0) or "ST",
            "observed_at": str(parse_hl7_ts(_seg_value(obx, 14)) or ""),
        })
    return items


def _process_oru(inbox, parsed, sender, overrides, channel=None):
    patient_id, _patient = resolve_patient(parsed, (overrides or {}).get("patient_id"))
    if find_segment(parsed, "OBR") is None:
        raise HL7MessageError("HL7_MAPPING_INVALID", "缺少必需的 OBR 段")
    items = _oru_items(parsed)
    if not items:
        raise HL7MessageError("HL7_MAPPING_INVALID", "缺少可映射的 OBX 结果字段")
    resolved_channel = _infer_channel(parsed, channel or (overrides or {}).get("channel"))
    accession_no = (str(hl7_value(parsed, "OBR", 3, default="") or "") or
                    str(hl7_value(parsed, "SPM", 2, default="") or "")).strip()
    specimen_barcode = str(hl7_value(parsed, "SPM", 2, default="") or "").strip() or accession_no
    candidates = []
    for value in (
        hl7_value(parsed, "OBR", 2), hl7_value(parsed, "OBR", 3),
        hl7_value(parsed, "ORC", 2), hl7_value(parsed, "ORC", 3),
    ):
        text = str(value or "").strip()
        if text and text not in candidates:
            candidates.append(text)
    order_dto = None
    order_id = None
    specimen_dto = None
    for cand in candidates:
        found = orders.get_order_by_external_no(cand)
        if found is None and uuid_or_none(cand) is not None:
            found = orders.get_order_ref(cand)
        if found is not None:
            order_dto = found
            order_id = str(found.get("order_id") or found.get("id") or "")
            break
    if order_dto is None:
        try:
            specimen_dto = diagnostics.resolve_specimen_accession(
                accession_no=accession_no or specimen_barcode, barcode=specimen_barcode,
            )
        except Exception as exc:
            raise RuntimeError(exc) from exc
        if specimen_dto:
            if str(specimen_dto.get("patient_id") or "") != patient_id:
                raise HL7MessageError("HL7_PATIENT_MISMATCH", "标本归属与患者不符")
            order_id = str(specimen_dto.get("order_id") or "")
            if uuid_or_none(order_id) is not None:
                order_dto = orders.get_order_ref(order_id)
            specimen_barcode = str(specimen_dto.get("barcode") or specimen_barcode)
            accession_no = accession_no or specimen_barcode
    if not order_id and not specimen_dto:
        raise HL7MessageError("HL7_IDENTITY_UNKNOWN", "无法唯一定位医嘱或标本")
    if order_dto is not None:
        if str(order_dto.get("patient_id") or "") != patient_id:
            raise HL7MessageError("HL7_PATIENT_MISMATCH", "患者与医嘱归属不一致")
        order_id = str(order_dto.get("order_id") or order_dto.get("id") or order_id)
        encounter_id = str(order_dto.get("encounter_id") or "")
    else:
        encounter_id = ""
    request_digest = digest_json({
        "order_id": str(order_id or ""), "accession": accession_no,
        "specimen": specimen_barcode, "channel": resolved_channel, "items": items,
    })
    business_key = (accession_no or specimen_barcode or order_id)[:128]
    resource_type = "IMAGING_REPORT" if resolved_channel == "PACS" else "LAB_REPORT"
    prior_dup = _prior_duplicate(inbox.tenant_id, resource_type, business_key, request_digest, inbox)
    if prior_dup is not None:
        record_mapping(inbox, resource_type=resource_type, business_key=business_key,
                       outcome="IGNORED", target_id=prior_dup.target_id,
                       target_module="diagnostics", command_id=f"oru:{parsed.get("control_id") or ""}"[:128],
                       request_digest=request_digest, reason_code="HL7_DUPLICATE")
        return _summary(business_key, duplicate=True, error_code="HL7_DUPLICATE",
                        extra={"report_id": str(prior_dup.target_id) if prior_dup.target_id else None,
                               "order_id": order_id, "channel": resolved_channel})
    event_time = _event_time(parsed, "ORU")
    if _is_stale(inbox.tenant_id, (resource_type,), business_key, event_time, inbox):
        record_mapping(inbox, resource_type=resource_type, business_key=business_key,
                       outcome="IGNORED", target_module="diagnostics",
                       command_id=f"oru:{parsed.get("control_id") or ""}"[:128], request_digest=request_digest,
                       reason_code="HL7_STALE_OR_OUT_OF_ORDER")
        return _summary(business_key, stale=True, error_code="HL7_STALE_OR_OUT_OF_ORDER",
                        extra={"order_id": order_id, "channel": resolved_channel})
    result_payload = {
        "items": items, "source": "HL7", "message_control_id": parsed.get("control_id") or "",
        "sending_facility": parsed.get("sending_facility") or "",
        "observed_at": str(event_time or ""),
    }
    if resolved_channel == "PACS":
        findings = "; ".join(str(item.get("value") or "") for item in items if item.get("value"))
        result = diagnostics.ingest_hl7_result(
            patient_id=patient_id, order_id=order_id,
            specimen_barcode=specimen_barcode or None, accession_no=accession_no or specimen_barcode or None,
            result_json=None, report_json={"findings": findings, "conclusion": findings, "items": items},
            channel="PACS", message_control_id=parsed.get("control_id") or "", channel_sender="HL7",
        )
    else:
        result = diagnostics.ingest_hl7_result(
            patient_id=patient_id, order_id=order_id,
            specimen_barcode=specimen_barcode or None, accession_no=accession_no or None,
            result_json=result_payload, report_json=None,
            channel="LIS", message_control_id=parsed.get("control_id") or "", channel_sender="HL7",
        )
    report_id = result.get("report_id") or result.get("id")
    stopped = bool(order_dto and (order_dto.get("is_stopped") or
                                  order_dto.get("status") in ("DISCONTINUED", "CANCELLED")))
    late = bool(result.get("late_after_stop")) or stopped
    if late and order_id:
        orders.mark_late_result_after_stop(order_id, report_id)
    reason = "HL7_STOPPED_ORDER_LATE" if late else ""
    record_mapping(inbox, resource_type=resource_type, business_key=business_key,
                   outcome="APPLIED", target_id=report_id, target_module="diagnostics",
                   command_id=f"oru:{parsed.get("control_id") or ""}"[:128], request_digest=request_digest,
                   reason_code=reason)
    return _summary(business_key, late=late, error_code=reason or None,
                    extra={"report_id": str(report_id) if report_id else None,
                           "order_id": order_id, "encounter_id": encounter_id,
                           "channel": resolved_channel, "late_after_stop": late})


