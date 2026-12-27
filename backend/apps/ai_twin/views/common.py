"""模块 08 REST 视图公共解析与认证工具。"""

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
    return str(
        request.headers.get("Idempotency-Key")
        or data.get("idempotency_key")
        or data.get("idempotency")
        or ""
    )


def require_user(request):
    user = getattr(request, "user", None)
    if not user or not getattr(user, "is_authenticated", False):
        raise DomainError("AUTH_REQUIRED", "需要有效员工身份", 401)
    return user


def merged_params(request):
    data = {}
    params = getattr(request, "query_params", request.GET)
    for key in params.keys():
        if hasattr(params, "getlist"):
            values = params.getlist(key)
            data[key] = values if len(values) > 1 else values[0]
        else:
            data[key] = params.get(key)
    if request.method not in ("GET", "HEAD"):
        data.update(body(request))
    return data


def int_param(value, default, *, field="参数"):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise DomainError("INVALID_REQUEST_422", f"{field}无效", 422)
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise DomainError("INVALID_REQUEST_422", f"{field}无效", 422) from exc


def optional_int(value, *, field="参数"):
    if value is None or value == "":
        return None
    return int_param(value, None, field=field)
