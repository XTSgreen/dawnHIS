"""发药 + 财务闸门同事务编排（彻底无环落实退费禁发药）。"""

from __future__ import annotations

from typing import Any

from django.db import transaction

from apps.billing import facade as billing
from apps.orders_med import facade as orders
from dawn_his.exceptions import DomainError


def dispense_with_billing_gate(
    actor: Any,
    order_id: Any,
    *,
    warehouse_id: str | None = None,
    idempotency_key: str = "",
    qty: Any = None,
    drug_lines: Any = None,
    lines: Any = None,
    encounter_id: Any = None,
    partial: bool = False,
    allow_partial: bool = True,
    reason: str = "",
    **kwargs: Any,
) -> dict[str, Any]:
    """同一事务内先执行财务发药闸门，再调用医嘱药房 FEFO 发药。

    任一步失败（包括闸门 409 拒绝）均回滚整个事务，保证库存零扣减、无发药记录。
    只通过 07/05 的公开 facade 编排，不直接触碰对方模型或内部服务。
    """
    key = str(idempotency_key or "").strip()
    if not key:
        raise DomainError("IDEMPOTENCY_KEY_REQUIRED_422", "发药命令需要 Idempotency-Key", 422)
    if order_id in (None, ""):
        raise DomainError("INVALID_REQUEST_422", "缺少医嘱标识", 422)

    gate_kwargs: dict[str, Any] = {"actor": actor}
    if drug_lines is not None:
        gate_kwargs["drug_lines"] = drug_lines
    if lines is not None:
        gate_kwargs["lines"] = lines
    if encounter_id is not None:
        gate_kwargs["encounter_id"] = encounter_id
    # 透传扩展的闸门上下文（如部分发药明细），但不吞掉未知参数。
    for extra_name in ("refund_idempotency_key", "dispense_qty"):
        if extra_name in kwargs and kwargs[extra_name] is not None:
            gate_kwargs[extra_name] = kwargs[extra_name]
    pharmacy_qty = qty if qty is not None else kwargs.get("dispense_qty")
    effective_qty = pharmacy_qty
    if effective_qty in (None, ""):
        # 全量发药省略 qty 时，按医嘱待发数量作为本次拟发量进入资金闸门。
        effective_qty = orders.get_order_dispense_remaining_qty(order_id)
    gate_kwargs["dispense_qty"] = effective_qty

    with transaction.atomic():
        eligibility = billing.assert_order_dispense_billing_eligible(
            order_id, **gate_kwargs
        )
        if partial:
            dispense = orders.partial_dispense(
                order_id, qty=pharmacy_qty, warehouse_id=warehouse_id,
                allow_partial=bool(allow_partial), reason=str(reason or ""),
                actor=actor, idempotency_key=key,
            )
        else:
            dispense = orders.dispense_order(
                order_id, qty=pharmacy_qty, warehouse_id=warehouse_id,
                actor=actor, idempotency_key=key,
            )
    if isinstance(dispense, dict):
        result = dict(dispense)
        result["billing_gate"] = eligibility
        return result
    return {"dispense": dispense, "billing_gate": eligibility}


__all__ = ["dispense_with_billing_gate"]
