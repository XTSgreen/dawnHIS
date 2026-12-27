"""响应式数据流财务侧系统入口：待缴草稿自动物化与停嘱反向作废。"""

from __future__ import annotations

from decimal import Decimal

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.kernel import facade as kernel
from apps.orders_med import facade as orders
from dawn_his.exceptions import DomainError

from ..models import ChargeItem, FeeCatalogItem
from .charge import VALID_KINDS, charge_dto
from .common import (
    MONEY, actor_id, db_now, decimal_value, digest, error, uuid_value,
)
from .recompute import recalculate_encounter_financial_state

DRAFT_STATUSES = ("DRAFT", "UNPAID", "PENDING")
KEPT_STATUSES = ("POSTED", "INVOICED", "PARTIAL", "SETTLED")


def find_fee_catalog(catalog_code) -> dict | None:
    code = str(catalog_code or "").strip()
    if not code:
        return None
    row = FeeCatalogItem.objects.filter(code=code).first()
    if row is None or not row.is_active:
        return None
    now = timezone.now()
    if row.effective_from is not None and row.effective_from > now:
        return None
    if row.effective_to is not None and row.effective_to <= now:
        return None
    return {
        "catalog_code": row.code, "code": row.code, "name": row.name,
        "charge_kind": row.charge_kind, "unit": row.unit or "",
        "unit_price": str(row.unit_price), "version": int(row.version or 1),
    }


def _resolve_encounter_id(encounter_id, order_id) -> str:
    if encounter_id not in (None, ""):
        return str(uuid_value(encounter_id))
    order = orders.get_order_for_diagnostics(order_id)
    if order and order.get("encounter_id"):
        return str(uuid_value(order["encounter_id"]))
    error("INVALID_REQUEST_422", "缺少就诊标识", 422)


def ensure_order_draft_charge(
    order_id,
    encounter_id=None,
    catalog_code=None,
    qty="1",
    *,
    charge_kind=None,
    idempotency_key="",
    source_type="ORDER",
    actor=None,
) -> dict:
    """按医嘱幂等物化 DRAFT 待缴费收费单，失败/缺目录由上层隔离。"""
    order_key = uuid_value(order_id)
    enc_key = uuid_value(_resolve_encounter_id(encounter_id, order_key))
    catalog = find_fee_catalog(catalog_code)
    if catalog is None:
        error("BILL_CATALOG_NOT_FOUND", "目录项不存在或未生效", 422)
    kind = str(catalog["charge_kind"] or charge_kind or "").strip().upper()
    if kind not in VALID_KINDS:
        kind = str(charge_kind or "").strip().upper()
    if kind not in VALID_KINDS:
        error("INVALID_REQUEST_422", "费用类型无效", 422)
    amount_qty = decimal_value(qty, "0.0001", field="数量", positive=True)
    unit_price = Decimal(str(catalog["unit_price"]))
    amount = (unit_price * amount_qty).quantize(MONEY)
    source = str(source_type or "ORDER").strip().upper() or "ORDER"
    key = str(idempotency_key or f"dataflow:charge:{order_key}").strip()[:128]
    request_hash = digest({
        "order_id": str(order_key), "encounter_id": str(enc_key),
        "source_type": source, "charge_kind": kind,
        "catalog_code": catalog["catalog_code"], "qty": str(amount_qty),
    }, purpose="billing-dataflow-charge")

    def run():
        with transaction.atomic():
            existing = ChargeItem.objects.filter(idempotency_key=key).first()
            if existing is not None:
                return {**charge_dto(existing), "replayed": True, "dataflow": True}
            existing_src = ChargeItem.objects.filter(
                source_type=source, source_id=order_key, charge_kind=kind,
            ).first()
            if existing_src is not None:
                return {**charge_dto(existing_src), "replayed": True, "dataflow": True}
            now = db_now()
            try:
                with transaction.atomic():
                    row = ChargeItem.objects.create(
                        encounter_id=enc_key, source_type=source, source_id=order_key,
                        charge_kind=kind, catalog_code=catalog["catalog_code"],
                        catalog_version=int(catalog["version"]), qty=amount_qty,
                        unit_price=unit_price, amount=amount, status="DRAFT",
                        idempotency_key=key, request_hash=request_hash, shift_id=None,
                        created_by=actor_id(actor), version=1, created_at=now, updated_at=now,
                    )
            except IntegrityError:
                again = ChargeItem.objects.filter(idempotency_key=key).first()
                if again is not None:
                    return {**charge_dto(again), "replayed": True, "dataflow": True}
                error("BILL_DUPLICATE_CHARGE", "同来源同类型费用项已存在", 409)
            kernel.enqueue_outbox(
                "ChargeItemCreated",
                {
                    "charge_item_id": str(row.pk), "encounter_id": str(enc_key),
                    "order_id": str(order_key), "catalog_code": row.catalog_code,
                    "charge_kind": row.charge_kind, "amount": str(row.amount),
                    "qty": str(row.qty), "status": row.status,
                },
                idempotency_key=f"dataflow:charge-event:{order_key}",
            )
            return {**charge_dto(row), "replayed": False, "dataflow": True}

    return kernel.run_idempotent(key, request_hash, run)


def void_unsettled_charges_for_order(
    order_id, reason="", idempotency_key="", *, actor=None,
) -> dict:
    """停嘱/作废时反向作废未结算草稿；已结算/已过账账单保留退费闭环。"""
    order_key = uuid_value(order_id)
    key_source = str(idempotency_key or f"dataflow:void-charge:{order_key}").strip()
    key = key_source[:128]
    request_hash = digest(
        ["void_unsettled_charges", str(order_key), str(reason or "")],
        purpose="billing-dataflow-void",
    )

    def run():
        with transaction.atomic():
            rows = list(
                ChargeItem.objects.select_for_update().filter(
                    source_type__in=("ORDER", "ORDER_LINE"), source_id=order_key,
                    status__in=DRAFT_STATUSES,
                ).order_by("pk")
            )
            kept = ChargeItem.objects.filter(
                source_type__in=("ORDER", "ORDER_LINE"), source_id=order_key,
                status__in=KEPT_STATUSES,
            ).count()
            touched_encounters = set()
            voided_ids = []
            for row in rows:
                row.status = "VOID"
                row.version = int(row.version or 0) + 1
                row.updated_at = db_now()
                row.save(update_fields=["status", "version", "updated_at"])
                touched_encounters.add(row.encounter_id)
                voided_ids.append(str(row.pk))
                kernel.enqueue_outbox(
                    "ChargeVoided",
                    {
                        "charge_item_id": str(row.pk), "order_id": str(order_key),
                        "encounter_id": str(row.encounter_id),
                        "reason": str(reason or "ORDER_STOPPED"),
                    },
                    idempotency_key=f"{key}:{row.pk}",
                )
            for enc_id in touched_encounters:
                recalculate_encounter_financial_state(
                    enc_id, trigger_event_id=f"dataflow:{order_key}", actor=None, emit=False,
                )
            return {
                "order_id": str(order_key), "voided_ids": voided_ids,
                "void_count": len(voided_ids), "preserved_settled_count": kept,
            }

    return kernel.run_idempotent(key, request_hash, run)


__all__ = [
    "DRAFT_STATUSES",
    "ensure_order_draft_charge",
    "find_fee_catalog",
    "void_unsettled_charges_for_order",
]
