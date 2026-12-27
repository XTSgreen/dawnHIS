"""模块 05 REST 视图公共请求解析、认证与字段守卫。"""

from __future__ import annotations

from dawn_his.exceptions import DomainError


def body(request):
    data = getattr(request, "data", None)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise DomainError("INVALID_REQUEST_422", "请求体必须为 JSON object", 422)
    return data


def idem_key(request, data=None):
    data = data if data is not None else body(request)
    return str(request.headers.get("Idempotency-Key") or data.get("idempotency_key") or "")


def if_match(request, data=None):
    data = data if data is not None else body(request)
    raw = request.headers.get("If-Match")
    if raw is None:
        raw = request.headers.get("If-Match".lower())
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
        raise DomainError("AUTH_REQUIRED", "需要有效员工身份", 401)
    return user


def reauth_password(request, data=None):
    data = data if data is not None else body(request)
    for name in ("password", "reauth_password", "auth_password", "reviewer_password"):
        if data.get(name) is not None:
            return str(data.get(name))
    for header in ("X-Reauth-Password", "X-Sign-Password"):
        value = request.headers.get(header)
        if value:
            return str(value)
    return None


def session_id(request, data=None):
    data = data if data is not None else body(request)
    return str(
        request.headers.get("X-Session-Id")
        or request.headers.get("X-Workstation-Session")
        or data.get("session_id")
        or ""
    )


def query_merged(request):
    data = {}
    params = getattr(request, "query_params", request.GET)
    for key in params.keys():
        if hasattr(params, "getlist"):
            values = params.getlist(key)
            data[key] = values if len(values) > 1 else values[0]
        else:
            data[key] = params.get(key)
    if request.method not in ("GET", "HEAD"):
        payload = body(request)
        data.update(payload)
    return data


def reject_fields(data, fields, code="TIME_FIELD_FORBIDDEN_422", status=422):
    forbidden = sorted(field for field in fields if field in data)
    if forbidden:
        raise DomainError(code, "请求包含服务端或禁止字段", status, {"fields": forbidden})


def require_value(data, key, code="INVALID_REQUEST_422"):
    value = data.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        raise DomainError(code, f"缺少字段 {key}", 422)
    return value
