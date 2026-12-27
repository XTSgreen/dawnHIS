"""药师审方、分库隔离与 FEFO 发药服务。"""

from __future__ import annotations

from datetime import datetime, time, timedelta
from decimal import Decimal
from uuid import uuid4

from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone

from apps.kernel import facade as kernel

from ..models import (
    ClinicalOrder, DrugInventoryBatch, InventoryLedger, PharmacyDispense,
    PharmacyDispenseLine, PharmacyPickupCounter, DispenseReturn,
)
from .common import (
    PHARMACISTS, SHANGHAI, canonical_json, cas_update, command, db_now, decimal_value,
    digest, encounter_dto, error, expect_version, jsonable, lock_row, patient_min,
    require_roles, row_or_404, sha256_text, text_value, today_shanghai, utc_iso,
    uuid_value,
)
from .orders import order_dto

DISPENSE_QUANT = Decimal("0.0001")


def _line_dto(line: PharmacyDispenseLine) -> dict:
    batch = line.batch
    return {
        "line_id": str(line.pk), "dispense_id": str(line.dispense_id),
        "batch_id": str(line.batch_id), "batch_no": batch.batch_no,
        "warehouse_id": line.warehouse_id, "drug_code": line.drug_code,
        "expiry_date": batch.expiry_date.isoformat(), "qty": str(line.qty),
        "fefo_rank": int(line.fefo_rank), "unit_price": str(line.unit_price),
    }


def _allocate_pickup_seq(day) -> tuple[int, str]:
    """在发药事务内按营业日计数器行原子分配持久化取药序号（兼容营业日内热升级基线）。"""
    day_start = datetime.combine(day, time.min, tzinfo=SHANGHAI)
    day_end = day_start + timedelta(days=1)
    same_day = PharmacyDispense.objects.filter(created_at__gte=day_start, created_at__lt=day_end)
    baseline = max(
        same_day.count(),
        int(same_day.aggregate(m=Max("pickup_seq"))["m"] or 0),
    )
    PharmacyPickupCounter.objects.get_or_create(business_date=day, defaults={"last_seq": baseline})
    counter = PharmacyPickupCounter.objects.select_for_update().get(business_date=day)
    seq = max(int(counter.last_seq or 0), baseline) + 1
    counter.last_seq = seq
    counter.save(update_fields=["last_seq", "updated_at"])
    return seq, f"P{seq:05d}"


def _pickup_identity(dispense: PharmacyDispense) -> tuple[str, int]:
    """优先读取持久化取药号；旧数据保留按营业日顺序的回退计算。"""
    if dispense.pickup_seq is not None:
        seq = int(dispense.pickup_seq)
        return str(dispense.pickup_no or f"P{seq:05d}"), seq
    created = dispense.created_at
    if timezone.is_naive(created):
        created = timezone.make_aware(created, SHANGHAI)
    local_day = created.astimezone(SHANGHAI).date()
    day_start = datetime.combine(local_day, time.min, tzinfo=SHANGHAI)
    day_end = day_start + timedelta(days=1)
    same_day = PharmacyDispense.objects.filter(
        created_at__gte=day_start, created_at__lt=day_end,
    )
    rank = same_day.filter(
        Q(created_at__lt=created) | Q(created_at=created, pk__lte=dispense.pk)
    ).count()
    seq = max(1, min(int(rank), 99999))
    return f"P{seq:05d}", seq


def dispense_dto(dispense: PharmacyDispense) -> dict:
    lines = list(dispense.lines.select_related("batch").order_by("fefo_rank"))
    pickup_no, display_seq = _pickup_identity(dispense)
    return {
        "dispense_id": str(dispense.pk), "dispense_no": dispense.dispense_no,
        "order_id": str(dispense.order_id), "patient_id": str(dispense.patient_id),
        "encounter_id": str(dispense.encounter_id), "warehouse_id": dispense.warehouse_id,
        "status": dispense.status, "version": int(dispense.version),
        "created_by": str(dispense.created_by), "pickup_no": pickup_no,
        "display_seq": display_seq,
        "lines": [_line_dto(item) for item in lines],
        "total_qty": str(sum((item.qty for item in lines), Decimal("0"))),
    }


def _append_ledger(batch: DrugInventoryBatch, *, delta: Decimal, balance_after: Decimal,
                   event_type: str, ref_type: str, ref_id, line_key: str, now) -> InventoryLedger:
    previous = (
        InventoryLedger.objects.filter(batch=batch)
        .order_by("-occurred_at", "-created_at", "-id").first()
    )
    prev_hash = previous.row_hash if previous else "GENESIS"
    payload = {
        "batch_id": str(batch.pk), "warehouse_id": batch.warehouse_id,
        "delta": str(delta), "balance_after": str(balance_after),
        "event_type": event_type, "ref_type": ref_type, "ref_id": str(ref_id),
        "line_key": line_key, "occurred_at": utc_iso(now),
    }
    row_hash = sha256_text(prev_hash + "|" + canonical_json(payload))
    return InventoryLedger.objects.create(
        batch=batch, warehouse_id=batch.warehouse_id, delta=delta, balance_after=balance_after,
        event_type=event_type, ref_type=ref_type, ref_id=uuid_value(ref_id),
        line_key=line_key, occurred_at=now, prev_hash=prev_hash, row_hash=row_hash,
        created_at=now,
    )


def net_dispensed_qty(order: ClinicalOrder) -> Decimal:
    lines = list(
        PharmacyDispenseLine.objects.filter(dispense__order=order)
        .exclude(dispense__status="CANCELLED").values_list("id", "qty")
    )
    total = sum((qty for _id, qty in lines), Decimal("0"))
    if not lines:
        return total
    returned = DispenseReturn.objects.filter(
        dispense_line_id__in=[line_id for line_id, _qty in lines],
        status__in=("RECEIVED", "RESTOCKED", "SCRAPPED"),
    ).values_list("received_qty", flat=True)
    total_returned = sum((qty or Decimal("0") for qty in returned), Decimal("0"))
    return total - total_returned


def get_order_dispense_remaining_qty(order_id) -> str:
    """只读查询医嘱当前待发数量，供资金闸门与发药编排统一数量口径。"""
    key = uuid_value(order_id, code="ORDER_NOT_FOUND_404", status=404)
    order = ClinicalOrder.objects.filter(pk=key).first()
    if order is None:
        error("ORDER_NOT_FOUND_404", "医嘱不存在", 404)
    remaining = order.authorized_qty - net_dispensed_qty(order)
    if remaining < Decimal("0"):
        remaining = Decimal("0")
    return str(remaining.quantize(DISPENSE_QUANT))


def _required_warehouse(encounter: dict) -> str:
    mode = str(encounter.get("mode") or "OUTPATIENT").upper()
    return "IPD_PHARM" if mode in {"INPATIENT", "OBSERVATION"} else "OPD_PHARM"


@command
def review_order(ctx, order_id, decision, opinion="", expected_version=None):
    require_roles(ctx, PHARMACISTS, code="REVIEW_FORBIDDEN_403")
    order = lock_row(ClinicalOrder, order_id)
    if order.status not in ("VERIFIED", "ACTIVE"):
        error("ORDER_NOT_VERIFIABLE_409", "医嘱当前状态不可审方", 409)
    expect_version(order, expected_version, code="ORDER_STALE_409")
    if order.review_status != "PENDING":
        error("REVIEW_ALREADY_DONE_409", "该医嘱已完成审方", 409)
    value = kernel.registry.vocabularies.normalize_review_decision(decision)
    if value not in ("APPROVED", "REJECTED"):
        error("REVIEW_DECISION_INVALID_422", "审方决定无效", 422)
    now = db_now()
    cas_update(order, expected_version=expected_version, code="ORDER_STALE_409",
               review_status=value, reviewed_by=ctx.actor_id, reviewed_at=now,
               review_opinion=str(opinion or ""))
    ctx.emit("clinical_order", order.pk, "OrderReviewed", order_id=order.pk,
             decision=value, version=int(order.version))
    ctx.commit("REVIEW_ORDER", resource_type="clinical_order", resource_id=order.pk,
               detail={"decision": value, "version": int(order.version)})
    result = order_dto(order)
    result["review_decision"] = value
    return result


def _do_dispense(ctx, order_id, qty=None, warehouse_id=None, *, partial=False):
    require_roles(ctx, PHARMACISTS, code="DISPENSE_FORBIDDEN_403")
    order = lock_row(ClinicalOrder, order_id)
    if order.status == "DISCONTINUED":
        error("ORDER_DISCONTINUED_409", "已停嘱医嘱禁止发药", 409)
    if order.status != "ACTIVE":
        error("ORDER_NOT_ACTIVE_409", "仅生效医嘱可发药", 409)
    if order.review_status != "APPROVED":
        error("ORDER_NOT_REVIEWED_409", "医嘱未通过药师审方，禁止发药", 409)
    encounter = encounter_dto(order.encounter_id)
    if encounter.get("patient_id") and str(encounter["patient_id"]) != str(order.patient_id):
        error("ENCOUNTER_PATIENT_MISMATCH_409", "医嘱患者归属不一致", 409)
    required_wh = _required_warehouse(encounter)
    if warehouse_id is not None and str(warehouse_id) != required_wh:
        error("WAREHOUSE_SCOPE_DENIED_403", "越权跨库房发药", 403)
    assigned = ctx.staff.get("assigned_store_codes") or []
    if assigned and required_wh not in assigned:
        error("WAREHOUSE_SCOPE_DENIED_403", "药师未授权该库房", 403)
    remaining = order.authorized_qty - net_dispensed_qty(order)
    if remaining < Decimal("0"):
        remaining = Decimal("0")
    requested = decimal_value(qty if qty is not None else remaining,
                              field="发药数量", places="0.0001")
    if requested <= 0:
        error("DISPENSE_QTY_INVALID_422", "发药数量必须大于 0", 422)
    if requested > remaining:
        error("DISPENSE_EXCEEDS_ORDER_409", "累计发药量不得超过医嘱授权量", 409)
    now = db_now()
    today = today_shanghai(now)
    candidate_ids = list(
        DrugInventoryBatch.objects.filter(
            drug_code=order.drug_code, warehouse_id=required_wh, status="AVAILABLE",
            expiry_date__gte=today,
        ).order_by("pk").values_list("id", flat=True)
    )
    if not candidate_ids:
        expired = DrugInventoryBatch.objects.filter(
            drug_code=order.drug_code, warehouse_id=required_wh,
            expiry_date__lt=today, status__in=("AVAILABLE", "EXPIRED"),
        ).exists()
        if expired:
            error("BATCH_EXPIRED_409", "库存批次已过期，禁止发药", 409)
        error("OUT_OF_STOCK_409", "可用库存不足", 409)
    locked = kernel.lock_rows(DrugInventoryBatch, candidate_ids)
    ordered = sorted(locked, key=lambda row: (row.expiry_date, row.batch_no, str(row.pk)))
    allocations: list[tuple[DrugInventoryBatch, Decimal]] = []
    need = requested
    for batch in ordered:
        if batch.status != "AVAILABLE" or batch.expiry_date < today:
            continue
        available = batch.on_hand - batch.reserved
        if available <= 0:
            continue
        take = min(need, available)
        allocations.append((batch, take))
        need -= take
        if need <= 0:
            break
    if need > 0 or not allocations:
        error("OUT_OF_STOCK_409", "可用库存不足", 409)
    pickup_seq, pickup_no = _allocate_pickup_seq(today)
    dispense = PharmacyDispense.objects.create(
        order=order, dispense_no=f"DSP-{uuid4().hex[:12].upper()}", patient_id=order.patient_id,
        encounter_id=order.encounter_id, warehouse_id=required_wh, status="DISPENSED",
        idempotency_key=ctx.key[:128], created_by=ctx.actor_id,
        pickup_seq=pickup_seq, pickup_no=pickup_no,
    )
    line_rows = []
    for rank, (batch, take) in enumerate(allocations, start=1):
        line = PharmacyDispenseLine.objects.create(
            dispense=dispense, batch=batch, warehouse_id=required_wh,
            drug_code=order.drug_code, qty=take, fefo_rank=rank, unit_price=Decimal("0.00"),
        )
        new_on_hand = batch.on_hand - take
        new_status = "DEPLETED" if new_on_hand == 0 else batch.status
        cas_update(batch, code="BATCH_CONFLICT_409", on_hand=new_on_hand, status=new_status)
        ledger = _append_ledger(
            batch, delta=-take, balance_after=new_on_hand, event_type="DISPENSE",
            ref_type="PHARMACY_DISPENSE", ref_id=dispense.pk, line_key=str(line.pk), now=now,
        )
        line_rows.append({
            "line_id": str(line.pk), "batch_id": str(batch.pk), "batch_no": batch.batch_no,
            "warehouse_id": required_wh, "expiry_date": batch.expiry_date.isoformat(),
            "qty": str(take), "fefo_rank": rank, "ledger_id": str(ledger.pk),
        })
    pickup_no, display_seq = _pickup_identity(dispense)
    ctx.emit("pharmacy_dispense", dispense.pk, "MedicationDispensed",
             dispense_id=dispense.pk, order_id=order.pk, drug_code=order.drug_code,
             patient_id=order.patient_id, encounter_id=order.encounter_id,
             department_code=encounter.get("department_code") or "",
             pickup_no=pickup_no, display_seq=display_seq,
             warehouse_id=required_wh, lines=[
                 {"batch_id": row["batch_id"], "batch_no": row["batch_no"],
                  "qty": row["qty"], "fefo_rank": row["fefo_rank"]} for row in line_rows
             ])
    ctx.commit("DISPENSE_ORDER", resource_type="pharmacy_dispense", resource_id=dispense.pk,
               detail={"order_id": str(order.pk), "warehouse_id": required_wh,
                       "qty": str(requested), "partial": bool(partial)})
    result = dispense_dto(dispense)
    result["fefo_lines"] = line_rows
    return result


@command
def dispense_order(ctx, order_id, qty=None, warehouse_id=None):
    return _do_dispense(ctx, order_id, qty=qty, warehouse_id=warehouse_id, partial=False)


@command
def partial_dispense(ctx, order_id, qty, warehouse_id=None, allow_partial=True, reason=""):
    if not allow_partial:
        error("PARTIAL_NOT_ALLOWED_409", "不允许部分发药", 409)
    return _do_dispense(ctx, order_id, qty=qty, warehouse_id=warehouse_id, partial=True)


def get_dispense(dispense_id, actor=None):
    from .common import staff_snapshot
    staff = staff_snapshot(actor)
    if staff["role"] not in PHARMACISTS | {"sys_admin", "ops_director", "sec_auditor",
                                           "outpatient_doc", "inpatient_doc", "nurse"}:
        error("FORBIDDEN_403", "无权查看发药单", 403)
    dispense = row_or_404(PharmacyDispense, dispense_id, code="DISPENSE_NOT_FOUND_404",
                          message="发药单不存在")
    return dispense_dto(dispense)


def list_dispenses(order_id, actor=None):
    from .common import staff_snapshot
    staff = staff_snapshot(actor)
    if staff["role"] not in PHARMACISTS | {"sys_admin", "ops_director", "sec_auditor",
                                           "outpatient_doc", "inpatient_doc", "nurse"}:
        error("FORBIDDEN_403", "无权查看发药单", 403)
    order = row_or_404(ClinicalOrder, order_id, code="ORDER_NOT_FOUND_404", message="医嘱不存在")
    rows = PharmacyDispense.objects.filter(order=order).order_by("created_at")
    return {"order_id": str(order.pk), "count": rows.count(),
            "dispenses": [dispense_dto(item) for item in rows]}
