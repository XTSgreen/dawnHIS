"""渠道退款与冻结占用模型。"""

from __future__ import annotations

from decimal import Decimal

from django.db import models
from django.db.models import Q

from .base import Entity, Versioned, nonneg, states, version_gte0

REFUND_STATUSES = ("REQUESTED", "SUBMITTED", "SUCCESS", "FAILED", "UNKNOWN", "RECONCILING")


class RefundTransaction(Versioned):
    charge_item_id = models.UUIDField(null=True, blank=True, db_index=True)
    settlement_id = models.UUIDField(null=True, blank=True, db_index=True)
    encounter_id = models.UUIDField(null=True, blank=True, db_index=True)
    original_txn_no = models.CharField(max_length=160)
    original_type = models.CharField(max_length=32, default="CHARGE")
    refund_request_no = models.CharField(max_length=160, unique=True)
    refund_idempotency_key = models.CharField(max_length=160, unique=True)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    qty = models.DecimalField(max_digits=18, decimal_places=4, default=Decimal("0"))
    breakdown = models.JSONField(default=dict)
    reason = models.TextField(blank=True, default="")
    status = models.CharField(max_length=16, default="REQUESTED")
    channel = models.CharField(max_length=64, blank=True, default="")
    channel_refund_no = models.CharField(max_length=160, null=True, blank=True)
    channel_voucher_hash = models.CharField(max_length=64, blank=True, default="")
    provider_status = models.CharField(max_length=64, blank=True, default="")
    provider_voucher_kind = models.CharField(max_length=32, blank=True, default="")
    request_hash = models.CharField(max_length=64, blank=True, default="")
    shift_id = models.UUIDField(null=True, blank=True, db_index=True)
    requested_by = models.UUIDField(null=True, blank=True)
    last_query_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "billing_refundtransaction"
        constraints = [
            states("status", REFUND_STATUSES, "billing_refund_status_valid"),
            models.CheckConstraint(condition=Q(amount__gt=0), name="billing_refund_amount_gt0"),
            nonneg("qty", "billing_refund_qty_gte0"),
            version_gte0("billing_refund_version_gte0"),
            models.CheckConstraint(
                condition=~Q(provider_voucher_kind="LOCAL-REF"),
                name="billing_refund_no_local_kind",
            ),
            models.CheckConstraint(
                condition=Q(channel_refund_no__isnull=True)
                | ~Q(channel_refund_no__startswith="LOCAL-REF"),
                name="billing_refund_no_local_ref",
            ),
            models.UniqueConstraint(
                fields=["channel", "channel_refund_no"],
                condition=Q(channel_refund_no__isnull=False) & ~Q(channel_refund_no=""),
                name="billing_refund_channel_no_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=["charge_item_id", "status"]),
            models.Index(fields=["settlement_id", "status"]),
            models.Index(fields=["original_txn_no", "status"]),
        ]


class RefundFreeze(Entity):
    original_txn_no = models.CharField(max_length=160, db_index=True)
    charge_item_id = models.UUIDField(null=True, blank=True, db_index=True)
    settlement_id = models.UUIDField(null=True, blank=True, db_index=True)
    refund = models.OneToOneField(
        RefundTransaction, on_delete=models.PROTECT, related_name="freeze"
    )
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    status = models.CharField(max_length=16, default="FROZEN")
    version = models.PositiveBigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "billing_refundfreeze"
        constraints = [
            states("status", ("FROZEN", "CAPTURED", "RELEASED"), "billing_freeze_status_valid"),
            models.CheckConstraint(condition=Q(amount__gt=0), name="billing_freeze_amount_gt0"),
        ]
        indexes = [models.Index(fields=["original_txn_no", "status"])]
