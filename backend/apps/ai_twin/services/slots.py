"""AI 插槽注册/路由/人工确认服务统一导出。"""

from .human import confirm_human, evaluate, get_invocation, list_invocations
from .slots_register import get_slot, list_slots, register_slot, set_slot_enabled
from .slots_invoke import invoke_slot

__all__ = [
    "confirm_human", "evaluate", "get_invocation", "get_slot", "invoke_slot",
    "list_invocations", "list_slots", "register_slot", "set_slot_enabled",
]
