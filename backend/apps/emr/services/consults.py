"""会诊服务兼容导出（实现拆分于 consult_* 模块）。"""

from .consult_commands import request_consult, respond_consult, revise_consult_note
from .consult_core import DURATIONS, TERMINAL, _authorize_write_grant, _lock_chain
from .consult_lifecycle import (
    cancel_consult, complete_consult, expire_consult_timeouts, expire_consultations,
    expire_consults,
)
from .consult_query import authorize_consult_write, get_consult, has_active_consult_grant

__all__ = [
    "authorize_consult_write", "cancel_consult", "complete_consult", "expire_consult_timeouts",
    "expire_consultations", "expire_consults", "get_consult", "has_active_consult_grant",
    "request_consult", "respond_consult", "revise_consult_note",
]
