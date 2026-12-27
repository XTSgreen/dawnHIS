"""审计/事件载荷的规范化脱敏与受控原因码工具（禁止自由文本 PII 外泄）。"""

import hashlib
import hmac
import json
import re
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from django.conf import settings

# 事件/审计快照中一律移除的自由文本与直接身份字段。
FREE_TEXT_KEYS = frozenset({
    "reason", "decision_reason", "review_reason", "reason_text", "chief_complaint",
    "name", "patient_name", "birth_date", "sex", "mrn", "vitals", "evidence", "evidence_json",
    "identifiers", "identifier", "phone", "id_card", "id_number", "passport",
    "password", "reviewer_password", "approver_password",
    "hold_token", "lease_token", "lease_token_hash", "token_hash",
    "device_fingerprint", "device_hash",
})
_TOKEN_SUFFIXES = ("_token", "_password", "_token_hash")
_REASON_CODE_RE = re.compile(r"^[A-Z0-9_]{1,64}$")


def jsonable_value(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {str(key): jsonable_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [jsonable_value(item) for item in value]
    return str(value)


def canonical_json(value):
    return json.dumps(
        jsonable_value(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False, default=str,
    )


def hash_value(value, purpose="audit-snapshot"):
    data = canonical_json(value).encode("utf-8")
    return hmac.new(
        settings.SECRET_KEY.encode(), purpose.encode() + b"\0" + data, hashlib.sha256,
    ).hexdigest()


def _should_drop(key):
    lowered = str(key).lower()
    return lowered in FREE_TEXT_KEYS or any(lowered.endswith(suffix) for suffix in _TOKEN_SUFFIXES)


def _clean(value, drop_keys):
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if lowered in drop_keys or _should_drop(lowered):
                continue
            if lowered in ("reason_code", "reason_hash"):
                result[key] = item
                continue
            result[key] = _clean(item, drop_keys)
        return result
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_clean(item, drop_keys) for item in value]
    return value


def sanitize_event_payload(payload):
    return jsonable_value(_clean(payload if isinstance(payload, dict) else {}, FREE_TEXT_KEYS))


def sanitize_snapshot(value):
    return jsonable_value(_clean(value if isinstance(value, dict) else {}, FREE_TEXT_KEYS))


def reason_metadata(reason="", reason_code=""):
    """将自由文本 reason 转为受控原因码 + 不可逆哈希，绝不返回原文。"""
    text = "" if reason is None else str(reason)
    code = "" if reason_code is None else str(reason_code).strip().upper()
    if not _REASON_CODE_RE.fullmatch(code):
        code = "RECORDED" if text.strip() else ""
    if not code and text.strip():
        code = "RECORDED"
    reason_hash = hash_value(text, purpose="reason-text") if text.strip() else ""
    return code, reason_hash
