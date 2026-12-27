"""公共大屏白名单脱敏器（fail-closed，零 PII 不变量）。"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Set
from datetime import datetime
from typing import Any

from apps.kernel import facade
from dawn_his.exceptions import DomainError

QUEUE_PUBLIC_FIELDS = (
    "ticket_no",
    "masked_name",
    "department_code",
    "room_code",
    "room_or_window",
    "status",
    "called_at",
    "display_seq",
)
PHARMACY_PUBLIC_FIELDS = (
    "pickup_no",
    "masked_name",
    "department_code",
    "window_code",
    "room_or_window",
    "status",
    "called_at",
    "display_seq",
)
PUBLIC_ALLOWED_EVENTS = frozenset(
    {
        "REGISTRATION_CREATED",
        "QUEUE_WAITING",
        "QUEUE_CALLED",
        "QUEUE_SKIPPED",
        "CONSULT_STARTED",
        "PHARMACY_CALLED",
        "MEDICATION_DISPENSED",
    }
)
PHARMACY_EVENTS = frozenset({"PHARMACY_CALLED", "MEDICATION_DISPENSED"})
QUEUE_EVENTS = PUBLIC_ALLOWED_EVENTS - PHARMACY_EVENTS
PUBLIC_FORBIDDEN_FIELDS = frozenset(
    {
        "patient_name",
        "patientname",
        "photo",
        "patient_no",
        "patientno",
        "encounter_no",
        "encounterno",
        "id_card",
        "idcard",
        "phone",
        "mobile",
        "tel",
        "diagnosis",
        "allergies",
        "allergy",
        "chief_complaint",
        "item_name",
        "medication_name",
        "drug_name",
        "fee",
        "address",
        "birth_date",
        "lab_result",
        "result",
        "medical_record_no",
    }
)
FORBIDDEN_EVENT_FIELDS = PUBLIC_FORBIDDEN_FIELDS - {"patient_name", "patientname"}
STATUS_DEFAULT_MAP = {
    "REGISTRATION_CREATED": "WAITING",
    "QUEUE_WAITING": "WAITING",
    "QUEUE_CALLED": "CALLED",
    "QUEUE_SKIPPED": "SKIPPED",
    "CONSULT_STARTED": "CONSULTING",
    "PHARMACY_CALLED": "CALLED",
    "MEDICATION_DISPENSED": "DISPENSED",
}
PUBLIC_STATUSES = frozenset(STATUS_DEFAULT_MAP.values()) | {
    "CALLING", "PREPARING", "READY", "PASSED",
}
_TICKET_RE = re.compile(r"[A-Z]{0,6}\-?[0-9]{1,8}[A-Z0-9\-]{0,2}")
_DEPARTMENT_RE = re.compile(r"[A-Z][A-Z0-9_\-]{0,31}")
_ROOM_RE = re.compile(
    r"(?:[A-Z]|ROOM|WIN|WINDOW|OPD|IPD)?-?[0-9]{1,4}[A-Z]?"
    r"|(?:诊室|窗口|取药窗|收费窗|柜台)[A-Z]?[0-9]{1,4}"
    r"|[A-Z]?[0-9]{1,4}(?:号)?(?:诊室|房|窗(?:口)?|柜台)"
    r"|[0-9]{1,4}号",
    re.IGNORECASE | re.ASCII,
)
_SENSITIVE_CODE_RE = re.compile(
    r"\d{9,}|PATIENT|DIAGNOS|PHONE|MOBILE|ID[_-]?CARD|ALLERG|HYPERTENSION|DIABETES",
    re.IGNORECASE | re.ASCII,
)
_NAME_RE = re.compile(r"[^\W\d_]+(?:[· '\-][^\W\d_]+)*|[^\W\d_]?\*+[^\W\d_]?")


def mask_patient_name(name: str | None) -> str:
    """规范脱敏并保持幂等：空->""，1字->"*"，2字->"张*"，其余保留首尾。"""
    text = str(name or "").strip()
    if not text:
        return ""
    if len(text) == 1:
        return "*"
    if len(text) == 2:
        return text[0] + "*"
    return text[0] + "*" * (len(text) - 2) + text[-1]


# 兼容别名（规格书命名 mask_name）
mask_name = mask_patient_name


def _normalized_text(value: Any) -> str:
    return unicodedata.normalize("NFKC", value) if isinstance(value, str) else ""


def _clean_code(value: Any, pattern: re.Pattern, max_len: int) -> str:
    text = _normalized_text(value)
    if len(text) <= max_len and pattern.fullmatch(text) and not _SENSITIVE_CODE_RE.search(text):
        return text
    return ""


def _clean_status(value: Any, event_type: str) -> str:
    if value is None or value == "":
        return STATUS_DEFAULT_MAP.get(event_type, "WAITING")
    text = _normalized_text(value).upper()
    return text if text in PUBLIC_STATUSES else "WAITING"


def is_valid_public_display_seq(value: Any) -> bool:
    return type(value) is int and 0 <= value <= 99999


def clean_board_fields(
    *, ticket_no: Any, department_code: Any, room_or_window: Any,
    status: Any, masked_name: Any, event_type: str = "",
) -> dict[str, str]:
    name = _normalized_text(masked_name).strip()
    return {
        "ticket_no": _clean_code(ticket_no, _TICKET_RE, 16),
        "department_code": _clean_code(department_code, _DEPARTMENT_RE, 32),
        "room_or_window": _clean_code(room_or_window, _ROOM_RE, 12),
        "status": _clean_status(status, event_type),
        "masked_name": mask_patient_name(name) if len(name) <= 64 and _NAME_RE.fullmatch(name) else "",
    }


def _clean_called_at(value: Any) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    if not isinstance(value, str) or len(value) > 40 or "T" not in value:
        return None
    try:
        return datetime.fromisoformat(value).isoformat()
    except ValueError:
        return None


def scan_forbidden_fields(payload: Any, path: str = "") -> list[str]:
    """深度递归扫描禁入字段与非法嵌套结构，返回命中路径列表。"""
    hits: list[str] = []
    if isinstance(payload, dict):
        for key, value in payload.items():
            lowered = str(key).strip().lower().replace("-", "_")
            current = f"{path}.{key}" if path else str(key)
            if lowered in FORBIDDEN_EVENT_FIELDS:
                hits.append(current)
            if isinstance(value, (dict, list, tuple, set)):
                hits.extend(scan_forbidden_fields(value, current))
    elif isinstance(payload, (list, tuple, set)):
        for idx, item in enumerate(payload):
            if isinstance(item, (dict, list, tuple, set)):
                hits.extend(scan_forbidden_fields(item, f"{path}[{idx}]"))
    return hits


def assert_public_payload_clean(event_type: str, payload: dict[str, Any]) -> None:
    """递归禁字段校验 + 姓名脱敏断言；失败即 fail-closed 抛错。"""
    if not isinstance(payload, dict):
        raise DomainError("PUBLIC_PII_POLICY_VIOLATION", "公共载荷必须为对象", 500)
    hits = scan_forbidden_fields(payload)
    if hits:
        raise DomainError(
            "PUBLIC_PII_POLICY_VIOLATION",
            "公共载荷包含禁入字段",
            500,
            {"event_type": event_type, "fields": sorted(set(hits))},
        )
    allowed = PHARMACY_PUBLIC_FIELDS if event_type in PHARMACY_EVENTS else QUEUE_PUBLIC_FIELDS
    extra = [key for key in payload if key not in allowed]
    if extra:
        raise DomainError(
            "PUBLIC_PII_POLICY_VIOLATION",
            "公共载荷包含白名单外字段",
            500,
            {"event_type": event_type, "fields": sorted(extra)},
        )
    codes = {
        "ticket_no": (_TICKET_RE, 16), "pickup_no": (_TICKET_RE, 16),
        "department_code": (_DEPARTMENT_RE, 32), "room_code": (_ROOM_RE, 12),
        "window_code": (_ROOM_RE, 12), "room_or_window": (_ROOM_RE, 12),
    }
    invalid = [key for key, (pattern, limit) in codes.items()
               if key in payload and _clean_code(payload[key], pattern, limit) != payload[key]]
    if "status" in payload and _clean_status(payload["status"], event_type) != payload["status"]:
        invalid.append("status")
    if "called_at" in payload and _clean_called_at(payload["called_at"]) != payload["called_at"]:
        invalid.append("called_at")
    if "display_seq" in payload and not is_valid_public_display_seq(payload["display_seq"]):
        invalid.append("display_seq")
    masked = payload.get("masked_name", "")
    if masked and (not isinstance(masked, str) or "*" not in masked or not _NAME_RE.fullmatch(masked)):
        invalid.append("masked_name")
    if invalid:
        raise DomainError("PUBLIC_PII_POLICY_VIOLATION", "公共载荷字段值非法", 500,
                          {"event_type": event_type, "fields": invalid})


def _extract_raw_name(src: dict[str, Any]) -> str:
    for key in ("patient_name", "patientName", "name", "raw_name", "masked_name"):
        value = src.get(key)
        if isinstance(value, str) and value.strip():
            return value
    inner = src.get("patient")
    if isinstance(inner, dict):
        for key in ("name", "patient_name"):
            value = inner.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return ""


def sanitize_public_payload(
    event_type: str, raw_payload: dict[str, Any] | None,
    *, active_department_codes: Set[str] | None = None,
) -> dict[str, Any] | None:
    """未知事件返回 None 拒绝投递；已知事件仅输出白名单键与脱敏姓名。"""
    normalized = str(event_type or "").strip().upper()
    if normalized not in PUBLIC_ALLOWED_EVENTS:
        return None
    src = raw_payload if isinstance(raw_payload, dict) else {}
    is_pharmacy = normalized in PHARMACY_EVENTS
    ticket_key = "pickup_no" if is_pharmacy else "ticket_no"
    room_key = "window_code" if is_pharmacy else "room_code"
    department_code = src.get("department_code")
    if isinstance(department_code, str) and department_code:
        if active_department_codes is None:
            active_department_codes = facade.list_active_department_codes()
        if department_code not in active_department_codes:
            department_code = ""
    fields = clean_board_fields(
        ticket_no=src.get(ticket_key) or src.get("ticket_no"),
        department_code=department_code,
        room_or_window=src.get("room_or_window") or src.get(room_key),
        status=src.get("status"), masked_name=_extract_raw_name(src), event_type=normalized,
    )
    called_at = _clean_called_at(src.get("called_at"))
    display_seq = src.get("display_seq")
    clean = {
        ticket_key: fields.pop("ticket_no"),
        room_key: fields["room_or_window"],
        "called_at": called_at,
        "display_seq": display_seq if is_valid_public_display_seq(display_seq) else 0,
        **fields,
    }
    assert_public_payload_clean(normalized, clean)
    return clean


def validate_public_event_type(event_type: str) -> bool:
    return str(event_type or "").strip().upper() in PUBLIC_ALLOWED_EVENTS
