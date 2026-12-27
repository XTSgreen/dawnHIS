"""模块 04 REST 视图公共请求解析与鉴权工具。"""

from __future__ import annotations

from dawn_his.exceptions import DomainError


def body(request):
    data = getattr(request, "data", None)
    return data if data is not None else {}


def idem_key(request):
    data = body(request)
    return str(request.headers.get("Idempotency-Key") or data.get("idempotency_key") or "")


def if_match(request, data=None):
    data = data if data is not None else body(request)
    raw = request.headers.get("If-Match")
    if raw is None:
        raw = data.get("expected_version")
    if raw is None or raw == "":
        return None
    text = str(raw).strip()
    if text.startswith("W/"):
        raise DomainError("IF_MATCH_WEAK_422", "不接受弱 ETag If-Match", 422)
    if len(text) >= 2 and text[0] == text[-1] == '"':
        text = text[1:-1]
    try:
        value = int(text)
    except (TypeError, ValueError) as exc:
        raise DomainError("INVALID_REQUEST_422", "If-Match 版本格式无效", 422) from exc
    if value < 0:
        raise DomainError("INVALID_REQUEST_422", "If-Match 版本格式无效", 422)
    return value


def require_user(request):
    user = getattr(request, "user", None)
    if not user or not getattr(user, "is_authenticated", False):
        raise DomainError("AUTH_REQUIRED_401", "需要有效员工身份", 401)
    return user


def reauth_password(request, data=None):
    data = data if data is not None else body(request)
    for name in ("password", "reauth_password", "auth_password", "sign_password"):
        if data.get(name) is not None:
            return str(data.get(name))
    for header in ("X-Reauth-Password", "X-Sign-Password"):
        value = request.headers.get(header)
        if value:
            return str(value)
    return None


def query_merged(request):
    data = {}
    params = getattr(request, "query_params", request.GET)
    for key in params.keys():
        if hasattr(params, "getlist"):
            values = params.getlist(key)
            data[key] = values if len(values) > 1 else values[0]
        else:
            data[key] = params.get(key)
    payload = body(request) if request.method not in ("GET", "HEAD") else {}
    if isinstance(payload, dict):
        data.update(payload)
    return data


def int_value(value, default=None, *, field="数值"):
    if value is None or value == "":
        if default is None:
            raise DomainError("INVALID_REQUEST_422", f"{field}无效", 422)
        return default
    if isinstance(value, bool):
        raise DomainError("INVALID_REQUEST_422", f"{field}无效", 422)
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise DomainError("INVALID_REQUEST_422", f"{field}无效", 422) from exc


def content_value(data):
    if "content_json" in data:
        return data.get("content_json")
    if "content_jsonb" in data:
        return data.get("content_jsonb")
    return data.get("content")


def metrics_value(data):
    value = data.get("metrics")
    if value is not None:
        return value
    if data.get("metric_codes") is not None:
        return data.get("metric_codes")
    if data.get("metric") is not None:
        return data.get("metric")
    return data.get("metric_code")
