"""Dawn HIS v3.0 统一异常信封。

将 DomainError(code, message, status_code) 稳定映射为：
    {"code": ..., "message": ..., "detail": ...}
"""

from __future__ import annotations

from typing import Any

from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler

_STATUS_CODES = {
    400: "VALIDATION_ERROR",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    422: "UNPROCESSABLE_ENTITY",
    429: "TOO_MANY_REQUESTS",
    500: "INTERNAL_ERROR",
    503: "SERVICE_UNAVAILABLE",
}


class DomainError(Exception):
    """领域异常：携带稳定错误码、中文摘要、HTTP 状态与明细。"""

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 400,
        detail: Any | None = None,
    ) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.status_code = int(status_code)
        self.detail = {} if detail is None else detail


def _envelope(code: str, message: str, detail: Any) -> dict[str, Any]:
    return {"code": code, "message": message, "detail": detail}


def exception_handler(exc: Exception, context: dict[str, Any]) -> Response | None:
    """DRF 全局异常处理入口。"""
    if isinstance(exc, DomainError):
        return Response(
            _envelope(exc.code, exc.message, exc.detail), status=exc.status_code
        )

    response = drf_exception_handler(exc, context)
    if response is None:
        return None

    data = response.data
    if isinstance(data, dict) and "code" in data and "message" in data:
        return response

    code = (
        getattr(exc, "default_code", None)
        or getattr(exc, "code", None)
        or _STATUS_CODES.get(response.status_code, "API_ERROR")
    )
    code = str(code).upper()
    if code in {"INVALID", "ERROR", "OAuth2_ERROR"}:
        code = _STATUS_CODES.get(response.status_code, "API_ERROR")

    if isinstance(data, dict) and "detail" in data:
        detail = data
        message = str(data["detail"])
    else:
        detail = data
        message = str(data) if data else code

    response.data = _envelope(code, message, detail)
    return response


# 兼容命名别名
unified_exception_handler = exception_handler
