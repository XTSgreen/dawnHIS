"""全链路 X-Request-Id 上下文与响应头回写中间件。"""

from __future__ import annotations

import re
from contextvars import ContextVar
from uuid import uuid4

HEADER = "X-Request-Id"
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_request_id_var: ContextVar[str] = ContextVar("dawn_request_id", default="")


def normalize_request_id(value) -> str:
    text = str(value or "").strip()
    if text and _REQUEST_ID_RE.match(text):
        return text
    return uuid4().hex


def get_request_id() -> str:
    return _request_id_var.get() or ""


def set_request_id(value="") -> str:
    rid = normalize_request_id(value) if value else uuid4().hex
    _request_id_var.set(rid)
    return rid


def reset_request_id(token) -> None:
    _request_id_var.reset(token)


def bind_request_id(value):
    """仅对合法 request_id 绑定上下文变量，返回可重置 token；非法值不绑定。"""
    text = str(value or "").strip()
    if not text or not _REQUEST_ID_RE.match(text):
        return None
    return _request_id_var.set(text)


class RequestIdMiddleware:
    """读取合法 X-Request-Id（否则生成 UUID hex），回写响应并向内核注入上下文。"""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        rid = normalize_request_id(request.META.get("HTTP_X_REQUEST_ID"))
        request.request_id = rid
        token = _request_id_var.set(rid)
        try:
            response = self.get_response(request)
            if response is not None:
                response[HEADER] = rid
            return response
        finally:
            _request_id_var.reset(token)


__all__ = [
    "HEADER",
    "RequestIdMiddleware",
    "bind_request_id",
    "get_request_id",
    "normalize_request_id",
    "reset_request_id",
    "set_request_id",
]
