"""收费目录计价、费用项入账/作废与结清服务。"""

from __future__ import annotations

from decimal import Decimal

from django.db import IntegrityError, transaction
from django.db.models import Q

from apps.kernel import facade as kernel
from apps.orders_med import facade as orders
from dawn_his.exceptions import DomainError

from ..models import CashierShift, ChargeItem, FeeCatalogItem
from .common import (
    ADMIN_ROLES, CHARGE_ROLES, MONEY, QTY, assert_encounter_access, actor_id, db_now,
    decimal_value, digest, emit_event, error, require_roles, text_value,
    uuid_or_none, uuid_value,
)
from .recompute import recalculate_encounter_financial_state

VALID_SOURCES = ("ORDER", "ORDER_LINE", "EXECUTION_PLAN", "DISPENSE_RETURN", "RECALL")
VALID_KINDS = ("DRUG", "SERVICE", "MATERIAL", "BED", "REGISTRATION", "ADJUST")


def charge_dto(row: ChargeItem) -> dict:
    return {
        "charge_item_id": str(row.pk),
        "id": str(row.pk),
        "encounter_id": str(row.encounter_id),
        "source_type": row.source_type,
        "source_id": str(row.source_id),
        "source_line_id": str(row.source_line_id) if row.source_line_id else None,
        "charge_kind": row.charge_kind,
        "catalog_code": row.catalog_code,
        "catalog_version": int(row.catalog_version or 1),
        "qty": str(row.qty),
        "unit_price": str(row.unit_price),
        "amount": str(row.amount),
        "status": row.status,
        "shift_id": str(row.shift_id) if row.shift_id else None,
        "idempotency_key": row.idempotency_key,
        "version": int(row.version or 0),
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


def _data(cmd, kwargs) -> dict:
    if isinstance(cmd, dict):
        merged = dict(cmd)
        merged.update(kwargs)
        return merged
    if cmd is not None:
        merged = {"value": cmd}
        merged.update(kwargs)
        return merged
    return dict(kwargs)


def _catalog(catalog_code) -> FeeCatalogItem:
    code = text_value(catalog_code, field="目录编码", code="BILL_CATALOG_NOT_FOUND")
    item = FeeCatalogItem.objects.filter(code=code).first()
    if item is None or not item.is_active:
        error("BILL_CATALOG_NOT_FOUND", "目录项不存在或未生效", 422)
    now = db_now()
    if item.effective_from is not None and item.effective_from > now:
        error("BILL_CATALOG_NOT_FOUND", "目录项尚未生效", 422)
    if item.effective_to is not None and item.effective_to <= now:
        error("BILL_CATALOG_NOT_FOUND", "目录项已过期", 422)
    return item


def price(cmd=None, **kwargs) -> dict:
    data = _data(cmd, kwargs)
    code = data.get("catalog_code") or data.get("code")
    qty = decimal_value(data.get("qty", "1"), "0.0001", field="数量",
                        positive=True, code="INVALID_REQUEST_422")
    item = _catalog(code)
    client_price = data.get("unit_price", data.get("price"))
    if client_price is not None and str(client_price).strip() != "":
        supplied = decimal_value(client_price, "0.01", field="客户端单价",
                                 code="BILL_CATALOG_PRICE_CONFLICT")
        if supplied != item.unit_price:
            error("BILL_CATALOG_PRICE_CONFLICT", "客户端自报单价与目录价冲突", 409,
                  {"catalog_unit_price": str(item.unit_price)})
    amount = (item.unit_price * qty).quantize(MONEY)
    return {
        "catalog_code": item.code,
        "catalog_version": int(item.version or 1),
        "unit_price": str(item.unit_price),
        "qty": str(qty),
        "amount": str(amount),
        "breakdown": {
            "unit_price": str(item.unit_price),
            "qty": str(qty),
            "amount": str(amount),
        },
    }


def _resolve_charge_inputs(data: dict) -> dict:
    source_type = str(data.get("source_type") or "").strip().upper()
    source_id = data.get("source_id") or data.get("order_id")
    source_line_id = data.get("source_line_id") or data.get("order_line_id")
    if not source_type:
        source_type = "ORDER_LINE" if source_line_id else "ORDER"
    if source_type not in VALID_SOURCES:
        error("INVALID_REQUEST_422", "费用来源类型无效", 422)
    if source_id is None:
        error("INVALID_REQUEST_422", "缺少来源标识", 422)
    source_uuid = uuid_value(source_id)
    line_uuid = uuid_or_none(source_line_id)
    charge_kind = str(data.get("charge_kind") or "").strip().upper()
    catalog_code = data.get("catalog_code") or data.get("code")
    catalog_item = _catalog(catalog_code)
    catalog_kind = str(catalog_item.charge_kind or "SERVICE").strip().upper()
    if charge_kind and charge_kind != catalog_kind:
        error("BILL_CHARGE_KIND_MISMATCH", "费用类型与目录类别不一致", 422,
              {"charge_kind": charge_kind, "catalog_charge_kind": catalog_kind})
    if not charge_kind:
        charge_kind = catalog_kind
    if charge_kind not in VALID_KINDS:
        error("INVALID_REQUEST_422", "费用类型无效", 422)
    encounter_id = uuid_or_none(data.get("encounter_id"))
    if encounter_id is None:
        if source_type in ("ORDER", "ORDER_LINE") and data.get("encounter_id") is None:
            order_dto = orders.get_order_for_diagnostics(source_uuid)
            if order_dto is not None:
                encounter_id = uuid_value(order_dto["encounter_id"])
        if encounter_id is None:
            error("INVALID_REQUEST_422", "缺少就诊标识", 422)
    qty = decimal_value(data.get("qty", "1"), "0.0001", field="数量",
                        positive=True, code="INVALID_REQUEST_422")
    return {
        "source_type": source_type,
        "source_id": source_uuid,
        "source_line_id": line_uuid,
        "charge_kind": charge_kind,
        "catalog_item": catalog_item,
        "encounter_id": encounter_id,
        "qty": qty,
    }


def _resolve_charge_shift_id(actor, explicit=None, *, require_open_shift=None):
    role = actor.get("role") if isinstance(actor, dict) else getattr(actor, "role", "")
    if require_open_shift is None:
        require_open_shift = str(role) == "front_desk"
    if explicit not in (None, ""):
        shift_id = uuid_or_none(explicit)
        if shift_id is None:
            error("INVALID_REQUEST_422", "班次标识无效", 422)
        row = CashierShift.objects.select_for_update().filter(pk=shift_id).first()
        if row is None:
            error("BILL_SHIFT_NOT_FOUND", "班次不存在", 404)
        if row.status != "OPEN":
            error("BILL_SHIFT_NOT_OPEN", "班次不在可入账状态", 409)
        if (
            actor is not None and str(role) not in ADMIN_ROLES
            and row.cashier_id != actor_id(actor)
        ):
            error("BILL_SHIFT_SCOPE_DENIED", "不可使用他人班次入账", 403)
        return row.pk
    cashier_id = actor_id(actor)
    if cashier_id is None:
        if require_open_shift:
            error("BILL_SHIFT_REQUIRED", "收费员无开放班次，禁止无班次入账", 409)
        return None
    row = CashierShift.objects.select_for_update().filter(
        cashier_id=cashier_id, status="OPEN",
    ).order_by("-opened_at").first()
    if row is None:
        if require_open_shift:
            error("BILL_SHIFT_REQUIRED", "收费员无开放班次，禁止无班次入账", 409)
        return None
    return row.pk


def post_charge(cmd=None, **kwargs) -> dict:
    data = _data(cmd, kwargs)
    actor = data.get("actor")
    require_roles(actor, CHARGE_ROLES)
    prepared = _resolve_charge_inputs(data)
    encounter_id = prepared["encounter_id"]
    assert_encounter_access(encounter_id, actor)
    catalog_item = prepared["catalog_item"]
    key = str(data.get("idempotency_key") or "").strip()
    if not key:
        key = f"charge:{prepared['source_type']}:{prepared['source_id']}:{prepared['charge_kind']}"
    key = key[:160]
    client_price = data.get("unit_price", data.get("price"))
    if client_price is not None and str(client_price).strip() != "":
        supplied = decimal_value(client_price, "0.01", field="客户端单价",
                                 code="BILL_CATALOG_PRICE_CONFLICT")
        if supplied != catalog_item.unit_price:
            error("BILL_CATALOG_PRICE_CONFLICT", "客户端自报单价与目录价冲突", 409)
    amount = (catalog_item.unit_price * prepared["qty"]).quantize(MONEY)
    request_hash = digest({
        "source_type": prepared["source_type"],
        "source_id": str(prepared["source_id"]),
        "source_line_id": str(prepared["source_line_id"] or ""),
        "charge_kind": prepared["charge_kind"],
        "catalog_code": catalog_item.code,
        "qty": str(prepared["qty"]),
        "encounter_id": str(encounter_id),
    }, purpose="billing-charge")

    def _replay_or_conflict(existing: ChargeItem):
        if existing.request_hash and existing.request_hash != request_hash:
            error("BILL_DUPLICATE_CHARGE", "幂等键已用于不同收费请求", 409,
                  {"existing_id": str(existing.pk)})
        if existing.request_hash == "":
            # 兼容直接 ORM 建行：按关键字段比对
            if (
                str(existing.source_id) != str(prepared["source_id"])
                or existing.charge_kind != prepared["charge_kind"]
                or str(existing.amount) != str(amount)
            ):
                error("BILL_DUPLICATE_CHARGE", "幂等键已用于不同收费请求", 409)
        result = charge_dto(existing)
        result["replayed"] = True
        return result

    existing = ChargeItem.objects.filter(idempotency_key=key).first()
    if existing is not None:
        return _replay_or_conflict(existing)
    existing_src = ChargeItem.objects.filter(
        source_type=prepared["source_type"],
        source_id=prepared["source_id"],
        charge_kind=prepared["charge_kind"],
    ).first()
    if existing_src is not None:
        error("BILL_DUPLICATE_CHARGE", "同来源同类型费用项已存在", 409,
              {"existing_id": str(existing_src.pk)})

    try:
        with transaction.atomic():
            shift_id = _resolve_charge_shift_id(actor, data.get("shift_id"))
            row = ChargeItem.objects.create(
                encounter_id=encounter_id,
                source_type=prepared["source_type"],
                source_id=prepared["source_id"],
                source_line_id=prepared["source_line_id"],
                charge_kind=prepared["charge_kind"],
                catalog_code=catalog_item.code,
                catalog_version=int(catalog_item.version or 1),
                qty=prepared["qty"],
                unit_price=catalog_item.unit_price,
                amount=amount,
                status="POSTED",
                idempotency_key=key,
                request_hash=request_hash,
                shift_id=shift_id,
                created_by=actor_id(actor),
                version=1,
                created_at=db_now(),
                updated_at=db_now(),
            )
            state = recalculate_encounter_financial_state(
                encounter_id, trigger_event_id=row.pk, actor=None, emit=False,
            )
            emit_event(
                actor,
                stream_type="encounter",
                stream_id=str(encounter_id),
                event_type="ChargePosted",
                payload={
                    "charge_item_id": str(row.pk),
                    "encounter_id": str(encounter_id),
                    "charge_kind": row.charge_kind,
                    "amount": str(row.amount),
                    "status": row.status,
                    "state_version": state.get("calc_version"),
                },
                action="BILLING_CHARGE_POSTED",
                resource_type="charge_item",
                resource_id=str(row.pk),
                detail={"amount": str(row.amount), "kind": row.charge_kind},
            )
            result = charge_dto(row)
            result["state"] = state
            result["replayed"] = False
            return result
    except IntegrityError:
        existing = ChargeItem.objects.filter(idempotency_key=key).first()
        if existing is not None:
            return _replay_or_conflict(existing)
        error("BILL_DUPLICATE_CHARGE", "同来源同类型费用项已存在", 409)


def void_charge(charge_item_id, reason: str = "", idempotency_key: str = "",
                actor=None, **kwargs) -> dict:
    if isinstance(charge_item_id, dict):
        data = dict(charge_item_id)
        data.update(kwargs)
        charge_item_id = data.get("charge_item_id") or data.get("id")
        reason = data.get("reason", reason)
        idempotency_key = data.get("idempotency_key", idempotency_key)
        actor = data.get("actor", actor)
    require_roles(actor, CHARGE_ROLES)
    key = uuid_value(charge_item_id, code="NOT_FOUND_404", status=404)
    with transaction.atomic():
        row = kernel.lock_one(ChargeItem, key)
        if row.status == "VOID":
            error("BILL_ITEM_ALREADY_VOID", "费用项已作废", 409)
        if row.status not in ("DRAFT", "UNPAID", "PENDING"):
            error("BILL_VOID_FORBIDDEN", "已过账/已开票/已结清费用不可直接作废", 409,
                  {"status": row.status})
        row.status = "VOID"
        row.version = int(row.version or 0) + 1
        row.updated_at = db_now()
        row.save(update_fields=["status", "version", "updated_at"])
        state = recalculate_encounter_financial_state(
            row.encounter_id, trigger_event_id=row.pk, actor=None, emit=False,
        )
        emit_event(
            actor,
            stream_type="encounter",
            stream_id=str(row.encounter_id),
            event_type="ChargeVoided",
            payload={
                "charge_item_id": str(row.pk),
                "encounter_id": str(row.encounter_id),
                "reason": reason or "",
            },
            action="BILLING_CHARGE_VOIDED",
            resource_type="charge_item",
            resource_id=str(row.pk),
            detail={"reason": reason or "", "state_version": state.get("calc_version")},
        )
        result = charge_dto(row)
        result["state"] = state
        return result


def settle_charge(charge_item_id, *, actor=None, idempotency_key: str = "", shift_id=None) -> dict:
    require_roles(actor, CHARGE_ROLES)
    key = uuid_value(charge_item_id, code="NOT_FOUND_404", status=404)

    def run():
        with transaction.atomic():
            row = kernel.lock_one(ChargeItem, key)
            if row.status not in ("DRAFT", "UNPAID", "PENDING", "POSTED", "INVOICED", "SETTLED"):
                error("INVALID_REQUEST_422", "费用项状态不可结清", 409)
            from .shift import lock_settlement_shift_id
            target_shift = lock_settlement_shift_id(
                actor=actor, explicit_shift_id=shift_id, current_shift_id=row.shift_id,
            )
            if shift_id not in (None, "") and row.shift_id is not None and target_shift != row.shift_id:
                error("BILL_SHIFT_SCOPE_DENIED", "费用项已归属其他班次", 409)
            changed = False
            if row.status != "SETTLED":
                row.status = "SETTLED"
                changed = True
            if row.shift_id is None and target_shift is not None:
                row.shift_id = target_shift
                changed = True
            if changed:
                row.version = int(row.version or 0) + 1
                row.updated_at = db_now()
                row.save(update_fields=["status", "version", "updated_at", "shift_id"])
            state = recalculate_encounter_financial_state(
                row.encounter_id, trigger_event_id=row.pk, actor=None, emit=False,
            )
            emit_event(
                actor,
                stream_type="encounter",
                stream_id=str(row.encounter_id),
                event_type="ChargeSettled",
                payload={
                    "charge_item_id": str(row.pk), "status": row.status,
                    "shift_id": str(row.shift_id) if row.shift_id else None,
                    "amount": str(row.amount), "outstanding": state.get("outstanding"),
                },
                action="BILLING_CHARGE_SETTLED",
                resource_type="charge_item",
                resource_id=str(row.pk),
                detail={"status": row.status, "shift_id": str(row.shift_id) if row.shift_id else None},
            )
            result = charge_dto(row)
            result["state"] = state
            return result

    idem = str(idempotency_key or "").strip()[:128]
    if not idem:
        return run()
    request_hash = digest({"charge_item_id": str(key), "actor": str(actor_id(actor) or "")},
                          purpose="billing-charge-settle")
    return kernel.run_idempotent(idem, request_hash, run)


def get_charge(charge_item_id, *, actor=None) -> dict:
    key = uuid_value(charge_item_id, code="NOT_FOUND_404", status=404)
    row = ChargeItem.objects.filter(pk=key).first()
    if row is None:
        error("NOT_FOUND_404", "费用项不存在", 404)
    if actor is not None:
        assert_encounter_access(row.encounter_id, actor)
    return charge_dto(row)


def create_catalog_item(cmd=None, **kwargs) -> dict:
    data = _data(cmd, kwargs)
    actor = data.get("actor")
    require_roles(actor, {"sys_admin", "ops_director"})
    code = text_value(data.get("code") or data.get("catalog_code"), field="目录编码",
                      max_length=64)
    kind = str(data.get("charge_kind") or "SERVICE").strip().upper()
    if kind not in VALID_KINDS:
        error("INVALID_REQUEST_422", "目录费用类型无效", 422)
    price_value = decimal_value(data.get("unit_price", "0"), "0.01", field="目录单价")
    row, created = FeeCatalogItem.objects.get_or_create(
        code=code,
        defaults={
            "name": str(data.get("name") or code),
            "charge_kind": kind,
            "unit": str(data.get("unit") or ""),
            "unit_price": price_value,
            "is_active": bool(data.get("is_active", True)),
        },
    )
    if not created:
        row.name = str(data.get("name", row.name) or row.name)
        row.charge_kind = kind
        row.unit_price = price_value
        row.is_active = bool(data.get("is_active", row.is_active))
        row.version = int(row.version or 0) + 1
        row.updated_at = db_now()
        row.save()
    return {
        "catalog_code": row.code, "code": row.code, "name": row.name,
        "charge_kind": row.charge_kind, "unit_price": str(row.unit_price),
        "is_active": row.is_active, "version": int(row.version),
    }


# 兼容规格书命名
price_item = price
post = post_charge
void = void_charge
