"""零 PII 合成复现包导出器（公开 Issue 专用，严格白名单 + 包内局部重编号）。"""
from __future__ import annotations
import json
import re
from typing import Any, Iterable
from django.db.models import Q
from apps.kernel.models import AuditLog, OutboxEvent
from dawn_his.exceptions import DomainError
from .repro_constants import (
    ALLOWED_ACTIONS, ALLOWED_EVENT_TYPES, ENTITY_REF_TYPES, EVENT_KEYS, MODULE_VALUES,
    REDACTED_ACTION, SAFE_ATTRIBUTE_KEYS, SCHEMA_VERSION, SOURCE_VALUES, TOP_LEVEL_KEYS,
    UNKNOWN_EVENT, _BOOL_ATTRS, _BUCKET_ATTRS, _BUCKET_SET, _CJK_RE, _CODE_VERSION_RE,
    _EMAIL_RE, _ENUMS, _ENTITY_FIELDS, _EXPORTED_SCALAR_SOURCE_KEYS, _ID_CARD_RE,
    _INT_ATTRS, _ISO_DATE_RE, _KIND_ALIASES, _KIND_LABELS, _MRN_RE, _OFFSET_RE,
    _PHONE_RE, _PII_PATTERNS, _PREFIXES, _REF_PATTERNS, _REQUEST_REF_RE,
    _SENSITIVE_KEY_TOKENS, _UPPER_IDENT_RE, _UUID_RE,
)
class LocalEntityMapper:
    """单包内存重编号器：每次导出独立实例，映射不落盘、不跨包复用。"""
    def __init__(self) -> None:
        self._maps: dict[str, dict[str, str]] = {kind: {} for kind in _PREFIXES}
    def __getattr__(self, name: str):
        if name.startswith("map_"):
            return lambda raw_id, _kind=name[4:]: self.map(_kind, raw_id)
        raise AttributeError(name)
    def map(self, kind: str, raw_id: Any) -> str:
        key = str(kind or "").strip().lower(); normalized = _KIND_ALIASES.get(key, key)
        if normalized not in _PREFIXES: _reject(f"entity_refs.{kind}")
        text = "" if raw_id is None else str(raw_id).strip()
        if not text: return ""
        bucket = self._maps[normalized]
        if text not in bucket: bucket[text] = f"{_PREFIXES[normalized]}{len(bucket) + 1}"
        return bucket[text]
def _reject(path: str) -> None:
    raise DomainError("REPRO_UNKNOWN_FIELD_REJECTED", f"未登记白名单字段: {path}", 400)
def _looks_like_pii(text: str) -> bool:
    return any(pattern.search(text) for pattern in _PII_PATTERNS)
def _is_ident(value: Any, max_len: int = 128, pattern: re.Pattern = _UPPER_IDENT_RE) -> bool:
    return isinstance(value, str) and 0 < len(value) <= max_len and bool(pattern.match(value)) and not _looks_like_pii(value)
def _is_code_version(value: Any) -> bool:
    return isinstance(value, str) and bool(_CODE_VERSION_RE.match(value))
def _is_module(value: Any) -> bool:
    return isinstance(value, str) and value in MODULE_VALUES
def _is_action(value: Any) -> bool:
    return isinstance(value, str) and value in ALLOWED_ACTIONS
def _is_event_type(value: Any) -> bool:
    return isinstance(value, str) and value in ALLOWED_EVENT_TYPES
def _bucket_number(number: int) -> str:
    if number <= 1: return str(number)
    if number <= 5: return "2-5"
    return "6-20" if number <= 20 else "21+"
def _normalize_attr(key: str, value: Any) -> tuple[bool, Any]:
    if key in _ENUMS: return (True, value) if isinstance(value, str) and value in _ENUMS[key] else (False, None)
    if key in _BOOL_ATTRS: return (True, value) if isinstance(value, bool) else (False, None)
    if key in _INT_ATTRS:
        valid = isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 1_000_000
        return (True, value) if valid else (False, None)
    if key in _BUCKET_ATTRS:
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0: return True, _bucket_number(value)
        if isinstance(value, str):
            text = value.strip()
            if text in _BUCKET_SET: return True, text
            if text.isdigit(): return True, _bucket_number(int(text))
    return False, None
def _validate_safe_attributes(value: Any, path: str) -> None:
    if not isinstance(value, dict): _reject(path)
    for key, item in value.items():
        if key not in SAFE_ATTRIBUTE_KEYS or not _normalize_attr(key, item)[0]: _reject(f"{path}.{key}")
def _validate_entity_refs(value: Any, path: str) -> None:
    if not isinstance(value, dict): _reject(path)
    for kind, refs in value.items():
        if kind not in ENTITY_REF_TYPES: _reject(f"{path}.{kind}")
        items = [refs] if isinstance(refs, str) else refs
        if not isinstance(items, (list, tuple)) or any(
                not isinstance(ref, str) or not _REF_PATTERNS[kind].match(ref) for ref in items):
            _reject(f"{path}.{kind}")
def _validate_event(event: Any, path: str) -> None:
    if not isinstance(event, dict):
        _reject(path)
    for key in event:
        if key not in EVENT_KEYS:
            _reject(f"{path}.{key}")
    if "seq" in event:
        seq = event["seq"]
        if isinstance(seq, bool) or not isinstance(seq, int) or seq <= 0:
            _reject(f"{path}.seq")
    if "rel_offset_sec" in event:
        offset = event["rel_offset_sec"]
        if not isinstance(offset, str) or not _OFFSET_RE.match(offset):
            _reject(f"{path}.rel_offset_sec")
    if "source" in event and event["source"] not in SOURCE_VALUES:
        _reject(f"{path}.source")
    for key in ("module", "event_type", "action", "result"):
        if key in event:
            value = event[key]
            if key == "module":
                valid = _is_module(value)
            elif key == "event_type":
                valid = _is_event_type(value)
            elif key == "action":
                valid = _is_action(value)
            else:
                valid = _is_ident(value)
            if not valid:
                _reject(f"{path}.{key}")
    if "error_code" in event and event["error_code"] is not None:
        if not _is_ident(event["error_code"], 64):
            _reject(f"{path}.error_code")
    if "http_status" in event and event["http_status"] is not None:
        status = event["http_status"]
        if isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599:
            _reject(f"{path}.http_status")
    if "safe_attributes" in event:
        _validate_safe_attributes(event["safe_attributes"], f"{path}.safe_attributes")
    if "entity_refs" in event:
        _validate_entity_refs(event["entity_refs"], f"{path}.entity_refs")
def _validate_top(bundle: dict[str, Any]) -> None:
    for key in bundle:
        if key not in TOP_LEVEL_KEYS:
            _reject(key)
    if "schema_version" in bundle and bundle["schema_version"] != SCHEMA_VERSION:
        _reject("schema_version")
    if "code_version" in bundle and not _is_code_version(bundle["code_version"]):
        _reject("code_version")
    if "request_ref" in bundle:
        ref = bundle["request_ref"]
        if not isinstance(ref, str) or not _REQUEST_REF_RE.match(ref):
            _reject("request_ref")
    timeline = bundle.get("timeline")
    if timeline is not None:
        if not isinstance(timeline, list):
            _reject("timeline")
        for index, event in enumerate(timeline):
            _validate_event(event, f"timeline[{index}]")
def validate_repro_whitelist(
    bundle_or_extra: Any, *, strict: bool = True,
    strict_unknown_fields: bool | None = None,
) -> bool:
    """递归校验复现包结构/额外诊断上下文；未知字段/容器硬拒绝（默认抛 400）。"""
    strict_mode = strict if strict_unknown_fields is None else bool(strict_unknown_fields)
    try:
        if isinstance(bundle_or_extra, list):
            for index, event in enumerate(bundle_or_extra):
                _validate_event(event, f"timeline[{index}]")
        elif not isinstance(bundle_or_extra, dict):
            _reject("$")
        elif any(key in bundle_or_extra for key in TOP_LEVEL_KEYS):
            _validate_top(bundle_or_extra)
        elif "seq" in bundle_or_extra:
            _validate_event(bundle_or_extra, "event")
        else:
            for key, value in bundle_or_extra.items():
                if key == "safe_attributes":
                    _validate_safe_attributes(value, "extra_context.safe_attributes")
                elif key not in SAFE_ATTRIBUTE_KEYS or not _normalize_attr(key, value)[0]:
                    _reject(f"extra_context.{key}")
        return True
    except DomainError:
        if strict_mode:
            raise
        return False
def scan_for_pii_leakage(
    serialized_json: str, *, forbidden_literals: Iterable[str] = (),
) -> list[str]:
    """全量扫描最终序列化 JSON，返回全部命中的泄露规则列表。"""
    text = str(serialized_json or "")
    leaks = [rule for rule, pattern in (
        ("UUID", _UUID_RE), ("ID_CARD", _ID_CARD_RE), ("PHONE", _PHONE_RE),
        ("EMAIL", _EMAIL_RE), ("MRN", _MRN_RE), ("ISO_DATE", _ISO_DATE_RE),
    ) if pattern.search(text)]
    if any(str(x or "").strip() in text for x in forbidden_literals if len(str(x or "").strip()) >= 2):
        leaks.append("FORBIDDEN_LITERAL")
    return leaks
def assert_zero_pii_leakage(
    serialized_json: str, *, forbidden_literals: Iterable[str] = (),
) -> None:
    leaks = scan_for_pii_leakage(serialized_json, forbidden_literals=forbidden_literals)
    if leaks:
        raise DomainError("REPRO_PII_LEAK_BLOCKED",
                          f"复现包命中泄露扫描规则: {', '.join(leaks)}", 422)
def _safe_token(value: Any, default: str = "", pattern: re.Pattern = _UPPER_IDENT_RE) -> str:
    if not isinstance(value, str):
        return default
    text = value.strip()
    return text if _is_ident(text, 64, pattern) else default
def _camel_to_upper(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or not re.match(r"^[A-Za-z0-9_.:-]+$", text):
        return None
    if "_" not in text and not text.isupper() and re.search(r"[a-z]", text):
        text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", text)
    return text.replace(".", "_").replace(":", "_").upper()
def _module_from(value: Any) -> str:
    text = value.strip() if isinstance(value, str) else ""
    return text if _is_module(text) else "unknown"
def _action_from(value: Any, default: str = REDACTED_ACTION) -> str:
    text = _camel_to_upper(value)
    return text if text and _is_action(text) else default
def _event_type_from(value: Any, default: str = UNKNOWN_EVENT) -> str:
    candidate = value.strip() if isinstance(value, str) else ""
    if _is_event_type(candidate):
        return candidate
    text = _camel_to_upper(value)
    return text if text and _is_event_type(text) else default
def _safe_http_status(value: Any) -> int | None:
    if isinstance(value, str) and value.isdigit(): value = int(value)
    valid = isinstance(value, int) and not isinstance(value, bool)
    return value if valid and 100 <= value <= 599 else None
def _bind_any(bucket: set[str] | None, value: Any) -> None:
    if bucket is None: return
    if isinstance(value, str): _bind_forbidden(bucket, value)
    elif isinstance(value, dict):
        for key, item in value.items(): _bind_any(bucket, key); _bind_any(bucket, item)
    elif isinstance(value, (list, tuple, set)):
        for item in value: _bind_any(bucket, item)
def _extract_safe_attributes(
    data: dict[str, Any], *, strict_source: bool = False,
    forbidden_bucket: set[str] | None = None,
) -> dict[str, Any]:
    attrs: dict[str, Any] = {}
    if not isinstance(data, dict):
        return attrs
    for key in sorted(SAFE_ATTRIBUTE_KEYS):
        if key not in data:
            continue
        ok, normalized = _normalize_attr(key, data[key])
        if ok:
            attrs[key] = normalized
        elif strict_source:
            _reject(f"source.{key}")
        else:
            _bind_any(forbidden_bucket, data[key])
    for key, value in data.items():
        if key not in SAFE_ATTRIBUTE_KEYS and key not in _EXPORTED_SCALAR_SOURCE_KEYS:
            if strict_source:
                _reject(f"source.{key}")
            _bind_any(forbidden_bucket, value)
    return attrs
def _kind_from_label(label: Any) -> str:
    text = str(label or "").lower()
    return next((k for k, toks in _KIND_LABELS if any(t in text for t in toks)), "")
def _extract_entity_refs(
    data: dict[str, Any], mapper: LocalEntityMapper, *, actor_id: Any = None,
    resource_type: Any = None, resource_id: Any = None,
    aggregate_type: Any = None, aggregate_id: Any = None,
) -> dict[str, list[str]]:
    refs: dict[str, list[str]] = {}
    def add(kind: str, raw: Any) -> None:
        ref = mapper.map(kind, raw)
        if ref and ref not in refs.setdefault(kind, []):
            refs[kind].append(ref)
    for kind, fields in _ENTITY_FIELDS:
        for field in fields:
            value = data.get(field)
            if isinstance(value, (str, int)) and not isinstance(value, bool):
                add(kind, value)
    if actor_id not in (None, ""):
        add("staff", actor_id)
    for label, raw in ((resource_type, resource_id), (aggregate_type, aggregate_id)):
        if raw not in (None, "") and (kind := _kind_from_label(label)):
            add(kind, raw)
    return refs
def _event_dict(
    source: str, data: dict[str, Any], mapper: LocalEntityMapper, *,
    module_default: str, event_type_default: str, result: Any, forbidden_bucket: set[str] | None = None,
    **ref_kwargs: Any,
) -> dict[str, Any]:
    return {"source": source,
            "module": _module_from(data.get("module") or module_default),
            "event_type": _event_type_from(data.get("event_type") or event_type_default),
            "action": _action_from(data.get("action") or event_type_default),
            "http_status": _safe_http_status(data.get("http_status", data.get("status_code"))),
            "error_code": _safe_token(data.get("error_code"), "") or None,
            "result": _safe_token(result, "UNKNOWN"),
            "entity_refs": _extract_entity_refs(data, mapper, **ref_kwargs),
            "safe_attributes": _extract_safe_attributes(data, strict_source=False,
                                                        forbidden_bucket=forbidden_bucket)
            }
def _audit_event(row: AuditLog, mapper: LocalEntityMapper,
                 forbidden_bucket: set[str] | None = None) -> dict[str, Any]:
    detail = row.detail_json if isinstance(row.detail_json, dict) else {}
    event = _event_dict("audit", detail, mapper, module_default=row.resource_type,
        event_type_default=row.action, result=row.result, forbidden_bucket=forbidden_bucket,
        actor_id=row.actor_id, resource_type=row.resource_type, resource_id=row.resource_id)
    if row.break_glass:
        event["safe_attributes"]["break_glass"] = True
    return event
def _outbox_event(row: OutboxEvent, mapper: LocalEntityMapper,
                  forbidden_bucket: set[str] | None = None) -> dict[str, Any]:
    payload = row.payload_json if isinstance(row.payload_json, dict) else {}
    event = _event_dict("outbox", payload, mapper, module_default=row.aggregate_type,
        event_type_default=payload.get("event_type") or row.topic,
        result=payload.get("result") or row.status, forbidden_bucket=forbidden_bucket,
        aggregate_type=row.aggregate_type, aggregate_id=row.aggregate_id)
    event["action"] = _action_from(payload.get("action") or row.topic)
    if isinstance(row.retry_count, int) and not isinstance(row.retry_count, bool):
        event["safe_attributes"].setdefault("retry_count", max(0, int(row.retry_count)))
    return event
def _bind_forbidden(bucket: set[str], value: str) -> None:
    text = str(value or "").strip()
    if len(text) >= 2:
        bucket.add(text)
        for pattern in (_UUID_RE, _PHONE_RE, _ID_CARD_RE, _EMAIL_RE, _MRN_RE, _ISO_DATE_RE):
            bucket.update(m.group(0).strip() for m in pattern.finditer(text)
                          if len(m.group(0).strip()) >= 2)
def _walk_forbidden(value: Any, key_hint: str, bucket: set[str]) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            _walk_forbidden(item, str(key).lower(), bucket)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            _walk_forbidden(item, key_hint, bucket)
    elif isinstance(value, str):
        sensitive = any(token in key_hint for token in _SENSITIVE_KEY_TOKENS)
        free_text = (bool(_CJK_RE.search(value)) or len(value) > 80
                     or (len(value) >= 8 and any(ch.isspace() for ch in value)))
        if sensitive or free_text or _looks_like_pii(value):
            _bind_forbidden(bucket, value)
def _collect_forbidden_literals(
    audit_rows: list[AuditLog], outbox_rows: list[OutboxEvent], request_id: str,
    pre_bucket: set[str] | None = None,
) -> list[str]:
    bucket: set[str] = set(pre_bucket or ())
    _bind_forbidden(bucket, request_id)
    for row in audit_rows:
        for attr in ("actor_id", "actor_name", "break_glass_reason",
                     "resource_id", "purpose_of_use", "ip_address"):
            _bind_forbidden(bucket, getattr(row, attr, "") or "")
        _walk_forbidden(row.detail_json, "", bucket)
    for row in outbox_rows:
        _bind_forbidden(bucket, str(row.id))
        _bind_forbidden(bucket, row.aggregate_id or "")
        _walk_forbidden(row.payload_json, "", bucket)
    return sorted(bucket)
def _normalize_extra_context(extra_context: dict | None) -> dict[str, Any]:
    if extra_context is None:
        return {}
    if not isinstance(extra_context, dict):
        _reject("extra_context")
    validate_repro_whitelist(extra_context, strict=True, strict_unknown_fields=True)
    normalized: dict[str, Any] = {}
    for key, value in extra_context.items():
        if key == "safe_attributes":
            for attr_key, attr_value in value.items():
                ok, norm = _normalize_attr(attr_key, attr_value)
                if not ok:
                    _reject(f"extra_context.safe_attributes.{attr_key}")
                normalized[attr_key] = norm
        else:
            ok, norm = _normalize_attr(key, value)
            if not ok:
                _reject(f"extra_context.{key}")
            normalized[key] = norm
    return normalized
def export_repro_bundle(
    *, request_id: str, extra_context: dict | None = None,
    code_version: str = "3.1.0", strict_unknown_fields: bool = True,
) -> dict[str, Any]:
    extra_attrs = _normalize_extra_context(extra_context)
    if not _is_code_version(code_version):
        _reject("code_version")
    rid = str(request_id or "").strip()
    if not rid:
        raise DomainError("REPRO_REQUEST_NOT_FOUND", "缺少 request_id", 404)
    audit_rows = list(AuditLog.objects.filter(
        Q(detail_json__request_id=rid) | Q(detail_json__correlation_id=rid)).order_by("created_at", "id"))
    outbox_rows = list(OutboxEvent.objects.filter(
        Q(payload_json__request_id=rid) | Q(payload_json__correlation_id=rid)).order_by("created_at", "id"))
    if not audit_rows and not outbox_rows:
        raise DomainError("REPRO_REQUEST_NOT_FOUND",
                          "未找到 request_id 关联的审计或 Outbox 记录", 404)
    records = [(row.created_at, 0, str(row.pk), "audit", row) for row in audit_rows]
    records += [(row.created_at, 1, str(row.pk), "outbox", row) for row in outbox_rows]
    records.sort(key=lambda item: (item[0], item[1], item[2]))
    t0, mapper, timeline, forbidden_bucket = records[0][0], LocalEntityMapper(), [], set()
    for index, (created_at, _order, _pk, source, row) in enumerate(records, start=1):
        delta = max(0.0, (created_at - t0).total_seconds())
        event = (_audit_event(row, mapper, forbidden_bucket) if source == "audit"
                 else _outbox_event(row, mapper, forbidden_bucket))
        if index == 1 and extra_attrs:
            event["safe_attributes"].update(extra_attrs)
        event["seq"] = index
        event["rel_offset_sec"] = f"+{delta:.3f}s"
        timeline.append(event)
    bundle = {"schema_version": SCHEMA_VERSION, "code_version": code_version,
              "request_ref": "REQ-1", "timeline": timeline}
    validate_repro_whitelist(bundle, strict=True)
    forbidden = _collect_forbidden_literals(audit_rows, outbox_rows, rid, forbidden_bucket)
    serialized = json.dumps(bundle, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert_zero_pii_leakage(serialized, forbidden_literals=forbidden)
    return bundle
__all__ = ["LocalEntityMapper", "validate_repro_whitelist", "scan_for_pii_leakage",
           "assert_zero_pii_leakage", "export_repro_bundle"]
