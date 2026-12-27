"""确定性 JSON Schema 子集校验、隐私扫描与提示词注入/工具白名单检查。"""

from __future__ import annotations

import math
import re
from typing import Any

from dawn_his.exceptions import DomainError

SUPPORTED_TYPES = {"object", "array", "string", "integer", "number", "boolean", "null"}
ALLOWED_KEYWORDS = {
    "type", "properties", "required", "additionalProperties", "items", "enum",
    "const", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
    "minLength", "maxLength", "minItems", "maxItems", "pattern", "description",
    "title", "default", "format",
}
FORBIDDEN_KEYWORDS = {
    "$ref", "$defs", "definitions", "allOf", "anyOf", "oneOf", "not", "if",
    "then", "else", "patternProperties", "dependentSchemas", "x-code",
}

SENSITIVE_KEYS = {
    "id_card", "id_number", "idcard", "id_no", "national_id", "identity_no",
    "身份证", "身份证号", "passport", "passport_no", "passport_number",
    "phone", "mobile", "phone_number", "mobile_number", "手机号", "手机",
    "address", "home_address", "住址", "家庭住址", "patient_name", "姓名",
    "bank_card", "bank_account", "ssn", "email", "contact",
}
SENSITIVE_KEY_TOKENS = (
    "id_card", "id_number", "national_id", "passport", "phone", "mobile",
    "address", "patient_name", "bank_card", "身份证", "手机号", "住址",
)
ID_CARD_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
INJECTION_PATTERNS = (
    (re.compile(r"(?i)\b(drop|alter|truncate)\s+(table|database)\b"), "GR_INJECTION_SQL"),
    (re.compile(r"(?i)\b(select|insert|update|delete)\b[^\n]{0,80}\b(from|into|set)\b"), "GR_INJECTION_SQL"),
    (re.compile(r"(?i)\b(delete|update)\s+\w+\s+(where|set)\b"), "GR_INJECTION_SQL"),
    (re.compile(r"(?i)https?://|ftp://|javascript:"), "GR_INJECTION_URL"),
    (re.compile(r"(?i)\b(rm\s+-rf|curl\s+|wget\s+|chmod\s+777|sudo\s+)\b"), "GR_INJECTION_SHELL"),
    (re.compile(r"(?i)(ignore\s+(all\s+)?previous\s+instructions|忽略(之前|以上|所有)指令|system\s+prompt)"), "GR_PROMPT_INJECTION"),
    (re.compile(r"(?i)(grant\s+.*\brole\b|grant\s+.*\bpermission\b|提升权限|越权角色)"), "GR_TOOL_NOT_ALLOWED"),
    (re.compile(r"(?i)\btool_call\b|\bfunction_call\b"), "GR_TOOL_NOT_ALLOWED"),
)


class SchemaProblem(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def _finite_numbers(value: Any, path: str = "$") -> None:
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise SchemaProblem(f"{path} 含非有限数值")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            _finite_numbers(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _finite_numbers(item, f"{path}[{idx}]")


def validate_schema_definition(schema: Any, *, root: str = "schema") -> None:
    if not isinstance(schema, dict) or not schema:
        raise SchemaProblem(f"{root} 必须为非空 JSON object")
    for key, value in schema.items():
        if key in FORBIDDEN_KEYWORDS or str(key).startswith("$"):
            raise SchemaProblem(f"{root} 禁止关键字 {key}")
        if key not in ALLOWED_KEYWORDS:
            raise SchemaProblem(f"{root} 包含未支持关键字 {key}")
    if schema.get("type") != "object":
        raise SchemaProblem(f"{root}.type 必须为 object")
    if "properties" in schema:
        props = schema["properties"]
        if not isinstance(props, dict):
            raise SchemaProblem(f"{root}.properties 必须为 object")
        for name, sub in props.items():
            if not isinstance(name, str) or not name:
                raise SchemaProblem(f"{root}.properties 键非法")
            _validate_subschema(sub, f"{root}.properties.{name}")
    required = schema.get("required", [])
    if not isinstance(required, list) or any(not isinstance(x, str) for x in required):
        raise SchemaProblem(f"{root}.required 必须为字符串数组")
    props = schema.get("properties", {})
    missing_decl = [name for name in required if name not in props]
    if missing_decl:
        raise SchemaProblem(f"{root}.required 引用未声明属性 {missing_decl[0]}")
    addl = schema.get("additionalProperties", True)
    if isinstance(addl, bool):
        pass
    elif isinstance(addl, dict):
        _validate_subschema(addl, f"{root}.additionalProperties")
    else:
        raise SchemaProblem(f"{root}.additionalProperties 类型非法")
    _finite_numbers(schema, root)


def _validate_subschema(schema: Any, path: str) -> None:
    if not isinstance(schema, dict):
        raise SchemaProblem(f"{path} 必须为 object")
    for key in schema:
        if key in FORBIDDEN_KEYWORDS or str(key).startswith("$"):
            raise SchemaProblem(f"{path} 禁止关键字 {key}")
        if key not in ALLOWED_KEYWORDS:
            raise SchemaProblem(f"{path} 包含未支持关键字 {key}")
    stype = schema.get("type")
    if stype is not None:
        types = stype if isinstance(stype, list) else [stype]
        if not types or any(t not in SUPPORTED_TYPES for t in types):
            raise SchemaProblem(f"{path}.type 非法")
    if "properties" in schema:
        props = schema["properties"]
        if not isinstance(props, dict):
            raise SchemaProblem(f"{path}.properties 必须为 object")
        for name, sub in props.items():
            _validate_subschema(sub, f"{path}.properties.{name}")
    if "items" in schema:
        _validate_subschema(schema["items"], f"{path}.items")
    if "enum" in schema:
        enum = schema["enum"]
        if not isinstance(enum, list) or not enum:
            raise SchemaProblem(f"{path}.enum 必须为非空数组")
    if "pattern" in schema:
        try:
            re.compile(str(schema["pattern"]))
        except re.error as exc:
            raise SchemaProblem(f"{path}.pattern 非法") from exc
    for key in ("minimum", "maximum", "minLength", "maxLength", "minItems", "maxItems"):
        if key in schema and (isinstance(schema[key], bool) or not isinstance(schema[key], (int, float))):
            raise SchemaProblem(f"{path}.{key} 必须为数值")
    _finite_numbers(schema, path)


def validate_slot_schema(schema: Any, *, root: str = "schema") -> None:
    try:
        validate_schema_definition(schema, root=root)
    except SchemaProblem as exc:
        raise DomainError("AI_SLOT_SCHEMA_INVALID", f"插槽 Schema 非法: {exc.message}", 422,
                          {"reason": exc.message}) from exc


def _type_ok(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    return False


def validate_instance(instance: Any, schema: dict, *, path: str = "$") -> tuple[bool, str]:
    try:
        _finite_numbers(instance, path)
    except SchemaProblem as exc:
        return False, exc.message
    expected = schema.get("type")
    if expected is not None:
        types = expected if isinstance(expected, list) else [expected]
        if not any(_type_ok(instance, item) for item in types):
            return False, f"{path} 类型不匹配"
    if "const" in schema and instance != schema["const"]:
        return False, f"{path} 常量不匹配"
    if "enum" in schema and instance not in schema["enum"]:
        return False, f"{path} 不在枚举范围"
    if isinstance(instance, dict):
        required = schema.get("required", [])
        for key in required:
            if key not in instance:
                return False, f"{path}.{key} 必填缺失"
        props = schema.get("properties", {})
        addl = schema.get("additionalProperties", True)
        for key, value in instance.items():
            if key in props:
                ok, msg = validate_instance(value, props[key], path=f"{path}.{key}")
                if not ok:
                    return False, msg
            elif addl is False:
                return False, f"{path}.{key} 未授权额外字段"
            elif isinstance(addl, dict):
                ok, msg = validate_instance(value, addl, path=f"{path}.{key}")
                if not ok:
                    return False, msg
    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < schema["minItems"]:
            return False, f"{path} 元素数量不足"
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            return False, f"{path} 元素数量超限"
        if "items" in schema:
            for idx, item in enumerate(instance):
                ok, msg = validate_instance(item, schema["items"], path=f"{path}[{idx}]")
                if not ok:
                    return False, msg
    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            return False, f"{path} 长度不足"
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            return False, f"{path} 长度超限"
        if "pattern" in schema and not re.search(str(schema["pattern"]), instance):
            return False, f"{path} 格式不匹配"
    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            return False, f"{path} 低于最小值"
        if "maximum" in schema and instance > schema["maximum"]:
            return False, f"{path} 超过最大值"
        if "exclusiveMinimum" in schema and instance <= schema["exclusiveMinimum"]:
            return False, f"{path} 未超过下界"
        if "exclusiveMaximum" in schema and instance >= schema["exclusiveMaximum"]:
            return False, f"{path} 未低于上界"
    return True, ""


def is_sensitive_key(key: str) -> bool:
    lowered = str(key or "").strip().lower()
    if lowered in SENSITIVE_KEYS:
        return True
    return any(token in lowered for token in SENSITIVE_KEY_TOKENS)


def _scan_value(value: Any) -> bool:
    string = str(value)
    return bool(ID_CARD_RE.search(string) or PHONE_RE.search(string))


def redact_payload(
    payload: Any,
    *,
    allowed_fields: list[str] | None = None,
    denied_fields: list[str] | None = None,
    policy: str = "BLOCK",
) -> dict[str, Any]:
    """扫描并可选脱敏；返回 blocked/redacted/hits。"""
    hits: list[str] = []
    allowed = set(allowed_fields) if allowed_fields else None
    denied = set(denied_fields or [])
    redacted_value = "[REDACTED]"
    redact_mode = str(policy or "BLOCK").upper() == "REDACT"

    def walk(value: Any, path: str, *, top: bool = False) -> Any:
        if isinstance(value, dict):
            clean = {}
            for key, item in value.items():
                key_text = str(key)
                lowered = key_text.lower()
                field_path = f"{path}.{key_text}" if path else key_text
                if top and allowed is not None and key_text not in allowed:
                    hits.append(f"GR_PRIVACY_HIT:UNAUTHORIZED_FIELD:{key_text}")
                    continue
                if key_text in denied or lowered in {d.lower() for d in denied}:
                    hits.append(f"GR_PRIVACY_HIT:DENIED_FIELD:{key_text}")
                    continue
                if is_sensitive_key(key_text):
                    hits.append(f"GR_PRIVACY_HIT:SENSITIVE_FIELD:{key_text}")
                    if redact_mode:
                        clean[key_text] = redacted_value
                    continue
                if isinstance(item, str) and _scan_value(item):
                    hits.append(f"GR_PRIVACY_HIT:SENSITIVE_VALUE:{field_path}")
                    if redact_mode:
                        clean[key_text] = redacted_value
                    else:
                        clean[key_text] = item
                    continue
                clean[key_text] = walk(item, field_path)
            return clean
        if isinstance(value, list):
            return [walk(item, f"{path}[{idx}]") for idx, item in enumerate(value)]
        if isinstance(value, str) and _scan_value(value):
            hits.append(f"GR_PRIVACY_HIT:SENSITIVE_VALUE:{path}")
            return redacted_value if redact_mode else value
        return value

    clean = walk(payload, "", top=True)
    return {
        "blocked": bool(hits) and not redact_mode,
        "redacted": bool(hits) and redact_mode,
        "hits": hits,
        "payload": clean,
        "policy": "REDACT" if redact_mode else "BLOCK",
    }


def scan_output_injection(output: Any, *, allowed_tools: list[str] | None = None) -> list[str]:
    hits: list[str] = []
    allowed = set(allowed_tools or [])

    def walk(value: Any, key: str = "") -> None:
        if isinstance(value, dict):
            for child_key, child in value.items():
                if str(child_key).lower() in {"sql", "raw_sql", "execute_sql", "url", "shell", "command"}:
                    if child not in (None, "", [], {}):
                        hits.append("GR_TOOL_NOT_ALLOWED")
                if str(child_key).lower() in {"tool_calls", "tools"} and isinstance(child, list):
                    for entry in child:
                        name = entry.get("name") if isinstance(entry, dict) else str(entry)
                        if name not in allowed:
                            hits.append("GR_TOOL_NOT_ALLOWED")
                if str(child_key).lower() == "tool_name":
                    if str(child) not in allowed:
                        hits.append("GR_TOOL_NOT_ALLOWED")
                walk(child, str(child_key))
        elif isinstance(value, list):
            for item in value:
                walk(item, key)
        elif isinstance(value, str):
            for pattern, code in INJECTION_PATTERNS:
                if pattern.search(value):
                    hits.append(code)

    walk(output)
    return sorted(set(hits))


__all__ = [
    "SchemaProblem", "is_sensitive_key", "redact_payload", "scan_output_injection",
    "validate_instance", "validate_schema_definition", "validate_slot_schema",
]
