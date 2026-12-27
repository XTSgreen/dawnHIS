"""REST 视图公共解析工具。"""

from __future__ import annotations

from dawn_his.exceptions import DomainError
from rest_framework.response import Response

from ..services.common import actor_from_request
from ..services.fhir_common import outcome as fhir_outcome


def body(request):
    data = getattr(request, "data", None)
    if data is None:
        return {}
    if isinstance(data, dict):
        return data
    raise DomainError("INVALID_REQUEST_422", "请求体必须为 JSON object", 422)


def params(request):
    data = {}
    query = getattr(request, "query_params", None)
    if query is None:
        query = getattr(request, "GET", {})
    for key in query.keys():
        if hasattr(query, "getlist"):
            values = query.getlist(key)
            data[key] = values if len(values) > 1 else values[0]
        else:
            data[key] = query.get(key)
    if getattr(request, "method", "GET") not in ("GET", "HEAD", "DELETE"):
        try:
            payload = body(request)
        except DomainError:
            payload = {}
        for key, value in payload.items():
            data[key] = value
    return data


def actor_of(request):
    return actor_from_request(request, required=True)


def reauth_password(request, data=None):
    data = data or {}
    for name in ("password", "reauth_password", "auth_password", "sign_password"):
        if data.get(name) is not None:
            return str(data[name])
    for header in ("X-Reauth-Password", "X-Sign-Password"):
        value = request.headers.get(header) if hasattr(request, "headers") else None
        if value:
            return str(value)
    return None


def fhir_error_response(exc):
    detail = exc.detail
    if isinstance(detail, dict) and detail.get("resourceType") == "OperationOutcome":
        outcome = detail
    else:
        status = int(exc.status_code or 500)
        issue = {401: "login", 403: "forbidden", 404: "not-found", 409: "conflict",
                 429: "throttled", 503: "transient"}.get(status, "invalid")
        outcome = fhir_outcome(issue, exc.message, code=exc.code)
        outcome["issue"][0]["code"] = issue
    data = {**outcome, "code": exc.code, "message": exc.message, "detail": outcome}
    response = Response(data, status=int(exc.status_code or 500))
    if int(exc.status_code or 0) == 401:
        response["WWW-Authenticate"] = 'Bearer realm="dawn-his"'
    if int(exc.status_code or 0) == 429:
        response["Retry-After"] = "60"
    return response
