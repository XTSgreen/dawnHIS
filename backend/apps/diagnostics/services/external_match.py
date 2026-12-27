"""LIS/PACS 入站内容解析、空结果判定、三元组匹配与停嘱状态判断。"""

from __future__ import annotations

from django.db.models import Q

from apps.orders_med import facade as orders
from apps.patient_resource import facade as pr
from dawn_his.exceptions import DomainError

from ..models import Specimen, StopPropagation
from .common import error

META_KEYS = {
    "sender_code", "sender_type", "msg_no", "msg_type", "message_version", "version",
    "order_no", "local_order_no", "patient_no", "specimen_barcode", "barcode",
    "accession_no", "stop_version", "signature", "timestamp", "channel", "report_type",
    "issued_at", "result_version", "payload_hash", "idempotency_key", "trace_id",
    "study_uid", "device", "modality", "tenant_id",
}

LIS_LIST_KEYS = ("observations", "items", "results", "tests", "lab_items", "critical_items")
PACS_KEYS = ("findings", "impression", "conclusion", "summary", "text", "description",
             "image_refs", "series", "study", "report_text", "diagnosis")
RESULT_KEYS = (
    *LIS_LIST_KEYS, *PACS_KEYS, "result_json", "report_json", "result", "report",
    "conclusion_text", "measurements", "values",
)


def _nonblank(value) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, set)):
        return any(_nonblank(item) for item in value)
    if isinstance(value, dict):
        return any(_nonblank(item) for item in value.values())
    return True


def detect_empty_result(channel: str, content, payload: dict) -> bool:
    """空观测项/空结论/解析后无任何有效结果字段一律判定为空。"""
    if not isinstance(content, dict) or not content:
        return True
    list_keys = LIS_LIST_KEYS if channel == "LIS" else (*LIS_LIST_KEYS, "image_refs", "series")
    present_lists = [key for key in list_keys if key in content]
    for key in present_lists:
        value = content.get(key)
        if not isinstance(value, (list, tuple)):
            if not _nonblank(value):
                return True
            continue
        if len(value) == 0:
            return True
        if not any(isinstance(item, dict) and _nonblank(item) or _nonblank(item) for item in value):
            return True
    for key in ("conclusion", "impression", "summary", "findings", "text", "report_text"):
        if key in content and key not in list_keys and not _nonblank(content.get(key)):
            if not any(key2 in content for key2 in present_lists):
                pass
    has_content = False
    for key, value in content.items():
        if key in META_KEYS or key in ("payload", "payload_json"):
            continue
        if key in present_lists:
            has_content = True
            continue
        if key in RESULT_KEYS or key not in META_KEYS:
            if _nonblank(value):
                has_content = True
    if not has_content:
        return True
    if channel == "PACS":
        if present_lists or any(key in content for key in PACS_KEYS):
            return False
        return True
    return False


def _order_not_found(detail: str) -> dict:
    return {
        "ok": False, "reason_code": "ORDER_MISMATCH",
        "error_code": "EXT_ORDER_MISMATCH", "http_status": 409,
        "detail": {"field": "order_no", "reason": detail},
    }


def match_external_identity(
    channel: str,
    *,
    order_no,
    patient_no,
    specimen_barcode=None,
    accession_no=None,
) -> dict:
    order_text = str(order_no or "").strip()
    if not order_text:
        return _order_not_found("缺少 order_no")
    matches = orders.find_orders_by_order_no(order_text)
    if len(matches) > 1:
        return {
            "ok": False, "reason_code": "ORDER_MISMATCH",
            "error_code": "EXT_AMBIGUOUS_ORDER", "http_status": 409,
            "detail": {"field": "order_no", "reason": "一号多单"},
        }
    if not matches:
        return _order_not_found("本地申请号不存在")
    order = matches[0]
    patient_text = str(patient_no or "").strip()
    if not patient_text:
        return {
            "ok": False, "reason_code": "PATIENT_MISMATCH",
            "error_code": "EXT_PATIENT_MISMATCH", "http_status": 409,
            "detail": {"field": "patient_no"},
        }
    try:
        patient = pr.get_patient_min(order["patient_id"])
    except DomainError:
        patient = {}
    valid_patient_refs = {str(patient.get("mrn") or "").strip(), str(order["patient_id"])}
    if patient_text not in valid_patient_refs:
        return {
            "ok": False, "reason_code": "PATIENT_MISMATCH",
            "error_code": "EXT_PATIENT_MISMATCH", "http_status": 409,
            "detail": {"field": "patient_no"},
        }
    specimen = None
    if channel == "LIS":
        barcode = str(specimen_barcode or "").strip()
        if not barcode:
            return {
                "ok": False, "reason_code": "BARCODE_MISMATCH",
                "error_code": "EXT_BARCODE_MISMATCH", "http_status": 409,
                "detail": {"field": "specimen_barcode"},
            }
        specimen = Specimen.objects.filter(barcode=barcode).first()
        if (
            specimen is None
            or str(specimen.order_id) != str(order["order_id"])
            or str(specimen.patient_id) != str(order["patient_id"])
            or str(specimen.encounter_id) != str(order["encounter_id"])
        ):
            return {
                "ok": False, "reason_code": "BARCODE_MISMATCH",
                "error_code": "EXT_BARCODE_MISMATCH", "http_status": 409,
                "detail": {"field": "specimen_barcode"},
            }
    else:
        acc = str(accession_no or "").strip()
        barcode = str(specimen_barcode or "").strip()
        if barcode:
            specimen = Specimen.objects.filter(barcode=barcode).first()
            if (
                specimen is None
                or str(specimen.order_id) != str(order["order_id"])
                or str(specimen.patient_id) != str(order["patient_id"])
            ):
                return {
                    "ok": False, "reason_code": "BARCODE_MISMATCH",
                    "error_code": "EXT_BARCODE_MISMATCH", "http_status": 409,
                    "detail": {"field": "specimen_barcode"},
                }
        if not acc:
            return {
                "ok": False, "reason_code": "BARCODE_MISMATCH",
                "error_code": "EXT_BARCODE_MISMATCH", "http_status": 409,
                "detail": {"field": "accession_no"},
            }
        local_specimens = list(Specimen.objects.filter(order_id=order["order_id"]))
        if local_specimens:
            matched = next((s for s in local_specimens if s.barcode == acc), None)
            if matched is None and acc != order["order_no"]:
                return {
                    "ok": False, "reason_code": "BARCODE_MISMATCH",
                    "error_code": "EXT_BARCODE_MISMATCH", "http_status": 409,
                    "detail": {"field": "accession_no"},
                }
            specimen = specimen or matched
    return {"ok": True, "order": order, "specimen": specimen}


def is_late_after_stop(order: dict, channel: str, msg_stop_version) -> dict:
    try:
        message_version = int(msg_stop_version or 0)
    except (TypeError, ValueError):
        message_version = 0
    local_stop = int(order.get("stop_version") or 0)
    rows = list(
        StopPropagation.objects.filter(order_id=order["order_id"])
        .filter(Q(channel=channel) | Q(channel=""))
    )
    max_prop = max([int(row.stop_version) for row in rows] or [0])
    active_prop = any(row.status in ("PENDING", "SENT", "ACKED") for row in rows)
    stopped = order.get("status") == "DISCONTINUED" or local_stop > 0
    stale = message_version < local_stop or message_version < max_prop
    late = stopped or active_prop or stale
    return {
        "late": bool(late),
        "stopped": bool(stopped),
        "in_flight": bool(active_prop),
        "stale": bool(stale),
        "local_stop_version": max(local_stop, max_prop),
        "message_stop_version": message_version,
    }


def quarantine_error(result: dict) -> DomainError:
    return DomainError(
        result["error_code"],
        "外部消息身份三元组不匹配，已进入隔离",
        int(result.get("http_status", 409)),
        result.get("detail") or {},
    )
