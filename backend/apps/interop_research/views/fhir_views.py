"""FHIR R4 受控适配 REST 视图（/fhir/r4/）：OperationOutcome 与统一策略入口。"""

from __future__ import annotations

from rest_framework.response import Response
from rest_framework.views import APIView

from dawn_his.exceptions import DomainError

from .common import body, fhir_error_response, params
from .. import facade


def _actor(request):
    try:
        user = getattr(request, "user", None)
        if user is not None and getattr(user, "is_authenticated", False):
            return user
    except Exception:
        return None
    return None


def _search_params(request):
    query = getattr(request, "query_params", None)
    if query is None:
        query = getattr(request, "GET", {})
    data = {}
    for key in query.keys():
        if hasattr(query, "getlist"):
            values = query.getlist(key)
            if key in ("_include", "_revinclude"):
                data[key] = values
            else:
                data[key] = values[-1] if values else ""
        else:
            data[key] = query.get(key)
    return data


def _safe_call(func, *args, **kwargs):
    try:
        return func(*args, **kwargs), None
    except DomainError as exc:
        return None, fhir_error_response(exc)
    except Exception:
        outcome = facade.fhir_outcome("transient", "FHIR 适配服务暂不可用", code="FHIR_DEPENDENCY_UNAVAILABLE")
        outcome["issue"][0]["code"] = "transient"
        return None, Response({**outcome, "code": "FHIR_DEPENDENCY_UNAVAILABLE",
                               "message": "FHIR 适配服务暂不可用",
                               "detail": outcome}, status=503)


class _FhirBase(APIView):
    authentication_classes = []
    permission_classes = []

    def handle_exception(self, exc):
        if isinstance(exc, DomainError):
            return fhir_error_response(exc)
        outcome = facade.fhir_outcome("not-supported", "不支持的 FHIR 交互", code="FHIR_UNSUPPORTED_RESOURCE")
        outcome["issue"][0]["code"] = "not-supported"
        response = Response({**outcome, "code": "FHIR_UNSUPPORTED_RESOURCE",
                             "message": "不支持的 FHIR 交互", "detail": outcome}, status=405)
        return response

    def http_method_not_allowed(self, request, *args, **kwargs):
        return self.handle_exception(DomainError("FHIR_UNSUPPORTED_RESOURCE", "不支持的 FHIR 交互", 405,
                                                 facade.fhir_outcome("not-supported", "不支持的 FHIR 交互",
                                                                     code="FHIR_UNSUPPORTED_RESOURCE")))


def _common_kwargs(request):
    query = params(request) if request.method not in ("GET", "HEAD") else {}
    return {
        "request": request,
        "actor": _actor(request),
        "purpose": query.get("purpose") or request.headers.get("X-Purpose"),
        "tenant_id": query.get("tenant_id") or request.headers.get("X-Tenant-Id"),
        "assigned_scope": query.get("scope"),
    }


class FhirSearchView(_FhirBase):
    def get(self, request, resource_type):
        query = _search_params(request)
        kwargs = {"request": request, "actor": _actor(request)}
        result, error = _safe_call(facade.fhir_search, resource_type, query, **kwargs)
        if error is not None:
            return error
        return Response(result, status=200)


class FhirCreateView(_FhirBase):
    def post(self, request, resource_type):
        return self._write(request, resource_type, None, "create")

    def _write(self, request, resource_type, resource_id, operation):
        data = body(request)
        payload = data
        for key in ("resource", "payload", "body"):
            if isinstance(data.get(key), dict):
                payload = data[key]
                break
        kwargs = {
            "request": request, "actor": _actor(request),
            "resource_id": resource_id or data.get("resource_id") or payload.get("id"),
            "patient_id": data.get("patient_id") if not isinstance(payload, dict) else
            (data.get("patient_id") or payload.get("patient_id")),
            "encounter_id": data.get("encounter_id") if not isinstance(payload, dict) else
            (data.get("encounter_id") or payload.get("encounter_id")),
            "idempotency_key": (request.headers.get("Idempotency-Key") or data.get("idempotency_key")
                                or (payload.get("idempotency_key") if isinstance(payload, dict) else None)),
            "tenant_id": data.get("tenant_id") or request.headers.get("X-Tenant-Id"),
            "purpose": data.get("purpose") or request.headers.get("X-Purpose"),
        }
        result, error = _safe_call(facade.fhir_write, resource_type, operation, payload, **kwargs)
        if error is not None:
            return error
        return Response(result.get("resource", result), status=201 if operation == "create" else 200)


class FhirResourceView(FhirCreateView):
    def get(self, request, resource_type, resource_id):
        result, error = _safe_call(
            facade.fhir_read, resource_type, resource_id,
            request=request, actor=_actor(request),
        )
        if error is not None:
            return error
        return Response(result, status=200)

    def put(self, request, resource_type, resource_id):
        return self._write(request, resource_type, resource_id, "update")

    def post(self, request, resource_type, resource_id):
        return self._write(request, resource_type, resource_id, "update")

    def patch(self, request, resource_type, resource_id):
        raise DomainError("FHIR_WRITE_FORBIDDEN", "不允许任意字段覆盖或补丁写入", 403,
                          facade.fhir_outcome("forbidden", "不允许任意字段覆盖或补丁写入",
                                              code="FHIR_WRITE_FORBIDDEN"))

    def delete(self, request, resource_type, resource_id):
        raise DomainError("FHIR_WRITE_FORBIDDEN", "FHIR 删除交互不在白名单", 403,
                          facade.fhir_outcome("forbidden", "FHIR 删除交互不在白名单",
                                              code="FHIR_WRITE_FORBIDDEN"))


class FhirEverythingView(_FhirBase):
    def get(self, request, resource_type, resource_id):
        if str(resource_type) != "Patient":
            return fhir_error_response(DomainError(
                "FHIR_UNSUPPORTED_RESOURCE", "$everything 仅支持 Patient", 404,
                facade.fhir_outcome("not-supported", "$everything 仅支持 Patient",
                                    code="FHIR_UNSUPPORTED_RESOURCE")))
        query = _search_params(request)
        result, error = _safe_call(
            facade.fhir_everything, resource_id, request=request, actor=_actor(request),
            params=query,
        )
        if error is not None:
            return error
        return Response(result, status=200)


class FhirActionView(_FhirBase):
    def get(self, request, resource_type, resource_id, action):
        if action == "$everything":
            return FhirEverythingView().get(request, resource_type, resource_id)
        return self.handle_exception(DomainError(
            "FHIR_UNSUPPORTED_RESOURCE", "不支持的 FHIR 操作", 404,
            facade.fhir_outcome("not-supported", "不支持的 FHIR 操作",
                                code="FHIR_UNSUPPORTED_RESOURCE")))
