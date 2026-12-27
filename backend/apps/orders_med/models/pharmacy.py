"""药房库存、FEFO 发药、精确批次退药与批次召回模型。"""

from __future__ import annotations

from decimal import Decimal

from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from .base import Entity, Versioned, states
from .orders import ClinicalOrder, OrderExecutionPlan

BATCH_STATUSES = ("AVAILABLE", "QUARANTINE", "RECALLED", "EXPIRED", "DEPLETED")
DISPENSE_STATUSES = (
    "DRAFT", "RESERVED", "DISPENSED", "PARTIALLY_RETURNED", "RETURNED", "CANCELLED",
)
RETURN_STATUSES = (
    "REQUESTED", "RECEIVED", "RESTOCKED", "SCRAPPED", "CANCELLED", "REJECTED",
)
RECALL_STATUSES = (
    "DRAFT", "ISSUED", "NOTIFYING", "RECOVERING", "RECONCILED", "CLOSED", "CANCELLED",
)
RECALL_ACTIVE_STATUSES = ("DRAFT", "ISSUED", "NOTIFYING", "RECOVERING", "RECONCILED")
NOTICE_STATUSES = ("PENDING", "SENT", "DELIVERED", "ACKED", "FAILED")
RECEIPT_STATUSES = ("SENT", "DELIVERED", "ACKED", "FAILED")


class Warehouse(Versioned):
    code = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=128, default="")
    type = models.CharField(max_length=32, default="PHARMACY")
    status = models.CharField(max_length=16, default="ACTIVE")
    priority = models.PositiveIntegerField(default=0)

    class Meta:
        db_table = "orders_med_warehouse"


class DrugInventoryBatch(Versioned):
    drug_code = models.CharField(max_length=64, db_index=True)
    warehouse_id = models.CharField(max_length=64, db_index=True)
    batch_no = models.CharField(max_length=64)
    expiry_date = models.DateField()
    on_hand = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0"))
    reserved = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0"))
    status = models.CharField(max_length=16, default="AVAILABLE")

    class Meta:
        db_table = "orders_med_druginventorybatch"
        constraints = [
            models.UniqueConstraint(
                fields=["drug_code", "warehouse_id", "batch_no"], name="om_batch_drug_wh_no_uniq",
            ),
            models.CheckConstraint(
                condition=Q(on_hand__gte=F("reserved")) & Q(reserved__gte=0),
                name="om_batch_onhand_reserved",
            ),
            models.CheckConstraint(condition=Q(on_hand__gte=0), name="om_batch_onhand_gte0"),
            states("status", BATCH_STATUSES, "om_batch_status"),
        ]
        indexes = [
            models.Index(fields=["warehouse_id", "drug_code", "expiry_date", "batch_no"]),
        ]


class InventoryLedger(Entity):
    batch = models.ForeignKey(DrugInventoryBatch, on_delete=models.PROTECT, related_name="ledger_rows")
    warehouse_id = models.CharField(max_length=64)
    delta = models.DecimalField(max_digits=18, decimal_places=4)
    balance_after = models.DecimalField(max_digits=18, decimal_places=4)
    event_type = models.CharField(max_length=32)
    ref_type = models.CharField(max_length=32)
    ref_id = models.UUIDField()
    line_key = models.CharField(max_length=64, default="MAIN")
    occurred_at = models.DateTimeField()
    prev_hash = models.CharField(max_length=64, default="GENESIS")
    row_hash = models.CharField(max_length=64)

    class Meta:
        db_table = "orders_med_inventoryledger"
        constraints = [
            models.UniqueConstraint(
                fields=["ref_type", "ref_id", "line_key"], name="om_ledger_ref_line_uniq",
            ),
            models.CheckConstraint(condition=Q(balance_after__gte=0), name="om_ledger_balance_gte0"),
        ]
        indexes = [models.Index(fields=["batch", "occurred_at"])]


class PharmacyPickupCounter(models.Model):
    business_date = models.DateField(primary_key=True)
    last_seq = models.PositiveIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "orders_med_pharmacypickupcounter"


class PharmacyDispense(Versioned):
    order = models.ForeignKey(ClinicalOrder, on_delete=models.PROTECT, related_name="dispenses")
    dispense_no = models.CharField(max_length=64)
    patient_id = models.UUIDField()
    encounter_id = models.UUIDField()
    warehouse_id = models.CharField(max_length=64)
    status = models.CharField(max_length=24, default="DISPENSED")
    idempotency_key = models.CharField(max_length=128, unique=True)
    created_by = models.UUIDField()
    pickup_seq = models.PositiveIntegerField(null=True, blank=True)
    pickup_no = models.CharField(max_length=32, blank=True, default="")

    class Meta:
        db_table = "orders_med_pharmacydispense"
        constraints = [
            models.UniqueConstraint(fields=["order", "dispense_no"], name="om_dispense_order_no_uniq"),
            states("status", DISPENSE_STATUSES, "om_dispense_status"),
        ]


class PharmacyDispenseLine(Entity):
    dispense = models.ForeignKey(PharmacyDispense, on_delete=models.PROTECT, related_name="lines")
    batch = models.ForeignKey(DrugInventoryBatch, on_delete=models.PROTECT, related_name="dispense_lines")
    warehouse_id = models.CharField(max_length=64)
    drug_code = models.CharField(max_length=64)
    qty = models.DecimalField(max_digits=18, decimal_places=4)
    fefo_rank = models.PositiveIntegerField()
    unit_price = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))

    class Meta:
        db_table = "orders_med_pharmacydispenseline"
        constraints = [
            models.UniqueConstraint(fields=["dispense", "batch"], name="om_dispense_line_batch_uniq"),
            models.UniqueConstraint(fields=["dispense", "fefo_rank"], name="om_dispense_line_rank_uniq"),
            models.CheckConstraint(condition=Q(qty__gt=0), name="om_dispense_line_qty_gt0"),
            models.CheckConstraint(condition=Q(fefo_rank__gte=1), name="om_dispense_line_rank_gte1"),
        ]


class DispenseReservation(Versioned):
    order = models.ForeignKey(ClinicalOrder, on_delete=models.PROTECT, related_name="reservations")
    batch = models.ForeignKey(DrugInventoryBatch, on_delete=models.PROTECT, related_name="reservations")
    qty = models.DecimalField(max_digits=18, decimal_places=4)
    status = models.CharField(max_length=16, default="ACTIVE")
    expires_at = models.DateTimeField()
    idempotency_key = models.CharField(max_length=128, unique=True)

    class Meta:
        db_table = "orders_med_dispensereservation"
        constraints = [
            models.CheckConstraint(condition=Q(qty__gt=0), name="om_reservation_qty_gt0"),
            states("status", ("ACTIVE", "CONSUMED", "RELEASED", "EXPIRED"), "om_reservation_status"),
        ]


class DispenseReturn(Versioned):
    dispense_line = models.ForeignKey(
        PharmacyDispenseLine, on_delete=models.PROTECT, related_name="returns",
    )
    dispense = models.ForeignKey(PharmacyDispense, on_delete=models.PROTECT, related_name="returns")
    order = models.ForeignKey(ClinicalOrder, on_delete=models.PROTECT, related_name="returns")
    patient_id = models.UUIDField()
    batch = models.ForeignKey(DrugInventoryBatch, on_delete=models.PROTECT, related_name="returns")
    warehouse_id = models.CharField(max_length=64)
    drug_code = models.CharField(max_length=64)
    requested_qty = models.DecimalField(max_digits=18, decimal_places=4)
    received_qty = models.DecimalField(max_digits=18, decimal_places=4, null=True, blank=True)
    reason_code = models.CharField(max_length=64, default="PATIENT_REFUSED")
    description = models.TextField(blank=True, default="")
    status = models.CharField(max_length=16, default="REQUESTED")
    idempotency_key = models.CharField(max_length=128, unique=True)

    class Meta:
        db_table = "orders_med_dispensereturn"
        constraints = [
            models.CheckConstraint(condition=Q(requested_qty__gt=0), name="om_return_qty_gt0"),
            models.CheckConstraint(
                condition=Q(received_qty__isnull=True)
                | (Q(received_qty__gt=0) & Q(received_qty__lte=F("requested_qty"))),
                name="om_return_received_range",
            ),
            states("status", RETURN_STATUSES, "om_return_status"),
        ]


class ReturnReceipt(Entity):
    return_row = models.OneToOneField(DispenseReturn, on_delete=models.PROTECT, related_name="receipt")
    received_qty = models.DecimalField(max_digits=18, decimal_places=4)
    quality_disposition = models.CharField(max_length=16)
    inspected_by = models.UUIDField()
    discrepancy_json = models.JSONField(default=dict)
    received_at = models.DateTimeField()

    class Meta:
        db_table = "orders_med_returnreceipt"
        constraints = [
            models.CheckConstraint(condition=Q(received_qty__gt=0), name="om_receipt_qty_gt0"),
            states("quality_disposition", ("RESTOCKABLE", "SCRAP"), "om_receipt_disposition"),
        ]


class DrugRecallOrder(Versioned):
    recall_no = models.CharField(max_length=64, unique=True)
    drug_code = models.CharField(max_length=64)
    batch = models.ForeignKey(DrugInventoryBatch, on_delete=models.PROTECT, related_name="recalls")
    recall_level = models.CharField(max_length=16, default="LEVEL_1")
    reason_code = models.CharField(max_length=64, default="QUALITY_DEFECT")
    source_ref = models.CharField(max_length=128, blank=True, default="")
    status = models.CharField(max_length=16, default="DRAFT")
    coverage_total = models.PositiveIntegerField(default=0)
    coverage_done = models.PositiveIntegerField(default=0)
    issued_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "orders_med_drugrecallorder"
        constraints = [
            states("status", RECALL_STATUSES, "om_recall_status"),
            models.CheckConstraint(
                condition=Q(coverage_done__gte=0) & Q(coverage_done__lte=F("coverage_total")),
                name="om_recall_coverage_range",
            ),
            models.UniqueConstraint(
                fields=["batch"], condition=Q(status__in=RECALL_ACTIVE_STATUSES),
                name="om_recall_active_batch_uniq",
            ),
        ]


class DrugRecallBatchScope(Versioned):
    recall = models.ForeignKey(DrugRecallOrder, on_delete=models.PROTECT, related_name="batch_scopes")
    batch = models.ForeignKey(DrugInventoryBatch, on_delete=models.PROTECT, related_name="recall_scopes")
    warehouse_id = models.CharField(max_length=64)
    status_snapshot = models.CharField(max_length=16)
    on_hand_snapshot = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0"))
    reserved_snapshot = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0"))
    affected_qty = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0"))
    disposition = models.CharField(max_length=16, default="QUARANTINE")

    class Meta:
        db_table = "orders_med_drugrecallbatchscope"
        constraints = [
            models.UniqueConstraint(fields=["recall", "batch"], name="om_recall_scope_batch_uniq"),
            models.CheckConstraint(condition=Q(affected_qty__gte=0), name="om_recall_scope_qty_gte0"),
        ]


class DrugRecallAffectedDispense(Versioned):
    recall = models.ForeignKey(DrugRecallOrder, on_delete=models.PROTECT, related_name="affected_dispenses")
    dispense = models.ForeignKey(
        PharmacyDispense, on_delete=models.PROTECT, related_name="recall_affected_rows",
    )
    dispense_line = models.ForeignKey(
        PharmacyDispenseLine, on_delete=models.PROTECT, related_name="recall_affected_rows",
    )
    order = models.ForeignKey(ClinicalOrder, on_delete=models.PROTECT, related_name="recall_affected_rows")
    plan = models.ForeignKey(
        OrderExecutionPlan, on_delete=models.PROTECT, null=True, blank=True,
        related_name="recall_affected_rows",
    )
    encounter_id = models.UUIDField()
    patient_id = models.UUIDField()
    dispensed_qty = models.DecimalField(max_digits=18, decimal_places=4)
    returned_qty = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0"))
    administered_qty = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0"))
    disposition = models.CharField(max_length=16, default="PENDING")
    status = models.CharField(max_length=16, default="OPEN")

    class Meta:
        db_table = "orders_med_drugrecallaffecteddispense"
        constraints = [
            models.UniqueConstraint(
                fields=["recall", "dispense_line"], name="om_recall_affected_line_uniq",
            ),
            models.CheckConstraint(
                condition=Q(returned_qty__gte=0) & Q(administered_qty__gte=0)
                & Q(dispensed_qty__gte=F("returned_qty") + F("administered_qty")),
                name="om_recall_affected_qty_range",
            ),
            states("status", ("OPEN", "RETURNING", "RETURNED", "DISPOSED"), "om_recall_affected_status"),
        ]


class DrugRecallNotice(Versioned):
    recall = models.ForeignKey(DrugRecallOrder, on_delete=models.PROTECT, related_name="notices")
    notice_no = models.CharField(max_length=64, unique=True)
    recipient_type = models.CharField(max_length=32)
    recipient_ref = models.CharField(max_length=128)
    channel = models.CharField(max_length=32, default="IN_APP")
    status = models.CharField(max_length=16, default="PENDING")
    ack_token_hash = models.CharField(max_length=64, blank=True, default="")
    sent_at = models.DateTimeField(null=True, blank=True)
    acked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "orders_med_drugrecallnotice"
        constraints = [
            models.UniqueConstraint(
                fields=["recall", "recipient_type", "recipient_ref", "channel"],
                name="om_recall_notice_target_uniq",
            ),
            states("status", NOTICE_STATUSES, "om_recall_notice_status"),
        ]


class RecallNoticeReceipt(Entity):
    notice = models.ForeignKey(DrugRecallNotice, on_delete=models.PROTECT, related_name="receipts")
    recipient_ref = models.CharField(max_length=128)
    receipt_status = models.CharField(max_length=16)
    ack_token_hash = models.CharField(max_length=64, default="")
    payload_hash = models.CharField(max_length=64, default="")
    received_at = models.DateTimeField()

    class Meta:
        db_table = "orders_med_recallnoticereceipt"
        constraints = [
            models.UniqueConstraint(
                fields=["notice", "recipient_ref", "receipt_status"],
                name="om_recall_receipt_target_status_uniq",
            ),
            states("receipt_status", RECEIPT_STATUSES, "om_recall_receipt_status"),
        ]


class RecallInventoryAction(Entity):
    recall = models.ForeignKey(DrugRecallOrder, on_delete=models.PROTECT, related_name="inventory_actions")
    batch = models.ForeignKey(DrugInventoryBatch, on_delete=models.PROTECT, related_name="recall_actions")
    warehouse_id = models.CharField(max_length=64)
    action_type = models.CharField(max_length=24)
    qty = models.DecimalField(max_digits=18, decimal_places=4)
    status = models.CharField(max_length=16, default="DONE")
    operator_id = models.UUIDField()
    performed_at = models.DateTimeField()

    class Meta:
        db_table = "orders_med_recallinventoryaction"
        constraints = [
            models.CheckConstraint(condition=Q(qty__gt=0), name="om_recall_action_qty_gt0"),
            states("action_type", ("QUARANTINE", "RELEASE_SCRAP", "DISPOSE"), "om_recall_action_type"),
        ]


class RecallReturnTask(Versioned):
    recall = models.ForeignKey(DrugRecallOrder, on_delete=models.PROTECT, related_name="return_tasks")
    affected_dispense = models.ForeignKey(
        DrugRecallAffectedDispense, on_delete=models.PROTECT, related_name="return_tasks",
    )
    dispense_line = models.ForeignKey(
        PharmacyDispenseLine, on_delete=models.PROTECT, related_name="recall_return_tasks",
    )
    qty = models.DecimalField(max_digits=18, decimal_places=4)
    status = models.CharField(max_length=16, default="PENDING")
    dispense_return = models.ForeignKey(
        DispenseReturn, on_delete=models.PROTECT, null=True, blank=True,
        related_name="recall_return_tasks",
    )
    idempotency_key = models.CharField(max_length=128, unique=True)

    class Meta:
        db_table = "orders_med_recallreturntask"
        constraints = [
            models.UniqueConstraint(fields=["recall", "dispense_line"], name="om_recall_task_line_uniq"),
            models.CheckConstraint(condition=Q(qty__gt=0), name="om_recall_task_qty_gt0"),
            states("status", ("PENDING", "RECEIVED", "QUARANTINED", "SCRAPPED"), "om_recall_task_status"),
        ]


class RecallFeeAdjustmentRequest(Versioned):
    recall = models.ForeignKey(DrugRecallOrder, on_delete=models.PROTECT, related_name="fee_adjustments")
    affected_refs = models.JSONField(default=list)
    requested_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0"))
    status = models.CharField(max_length=16, default="REQUESTED")
    idempotency_key = models.CharField(max_length=128, unique=True)
    outbox_event_id = models.UUIDField(null=True, blank=True)
    ack_ref = models.CharField(max_length=128, blank=True, default="")

    class Meta:
        db_table = "orders_med_recallfeeadjustmentrequest"
        constraints = [
            models.CheckConstraint(condition=Q(requested_amount__gte=0), name="om_recall_fee_amount_gte0"),
            states("status", ("REQUESTED", "SENT", "ACKED", "FAILED"), "om_recall_fee_status"),
        ]
