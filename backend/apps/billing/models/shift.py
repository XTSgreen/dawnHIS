"""收费员班次、封账快照、迟到归属与日结快照模型。"""

from __future__ import annotations

import uuid
from decimal import Decimal

from django.db import models
from django.db.models import F, Q

from .base import Entity, Versioned, nonneg, states, version_gte0

SHIFT_STATUSES = ("OPEN", "CLOSING", "CLOSED", "RECONCILED")


def _default_key() -> str:
    return f"shift-{uuid.uuid4().hex}"


class CashierShift(Versioned):
    cashier_id = models.UUIDField(db_index=True)
    status = models.CharField(max_length=16, default="OPEN")
    opening_float = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    counted_cash = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    channel_totals = models.JSONField(default=dict)
    totals = models.JSONField(default=dict)
    variance_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    variance_reason = models.TextField(blank=True, default="")
    checksum = models.CharField(max_length=64, blank=True, default="")
    opened_at = models.DateTimeField()
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.UUIDField(null=True, blank=True)
    reconciled_at = models.DateTimeField(null=True, blank=True)
    reconciled_by = models.UUIDField(null=True, blank=True)
    idempotency_key = models.CharField(max_length=160, unique=True, default=_default_key)
    request_hash = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        db_table = "billing_cashiershift"
        constraints = [
            states("status", SHIFT_STATUSES, "billing_shift_status_valid"),
            nonneg("opening_float", "billing_shift_opening_gte0"),
            nonneg("counted_cash", "billing_shift_counted_gte0"),
            version_gte0("billing_shift_version_gte0"),
            models.CheckConstraint(
                condition=Q(closed_at__isnull=True) | Q(closed_at__gt=F("opened_at")),
                name="billing_shift_closed_after_open",
            ),
            models.UniqueConstraint(
                fields=["cashier_id"],
                condition=Q(status__in=["OPEN", "CLOSING"]),
                name="billing_shift_one_open_user",
            ),
        ]
        indexes = [models.Index(fields=["cashier_id", "status"])]


class ShiftCloseSnapshot(Entity):
    shift = models.OneToOneField(
        CashierShift, on_delete=models.PROTECT, related_name="close_snapshot"
    )
    business_date = models.DateField(db_index=True)
    totals = models.JSONField(default=dict)
    channel_totals = models.JSONField(default=dict)
    checksum = models.CharField(max_length=64)
    sealed_at = models.DateTimeField()
    operator_id = models.UUIDField(null=True, blank=True)
    idempotency_key = models.CharField(max_length=160, null=True, blank=True, unique=True)

    class Meta:
        db_table = "billing_shiftclosesnapshot"


class TransactionAttribution(Entity):
    txn_type = models.CharField(max_length=32)
    txn_id = models.CharField(max_length=128)
    shift_id = models.UUIDField(null=True, blank=True, db_index=True)
    business_date = models.DateField()
    accounting_period = models.CharField(max_length=64)
    attribution_kind = models.CharField(max_length=32, default="IN_SHIFT")
    original_period = models.CharField(max_length=64, blank=True, default="")
    recognized_period = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        db_table = "billing_transactionattribution"
        constraints = [
            states(
                "attribution_kind",
                ("IN_SHIFT", "FIRST_INFLIGHT_CROSS_CLOSE", "LATE_RECONCILIATION", "ADJUSTMENT"),
                "billing_attribution_kind_valid",
            ),
            models.UniqueConstraint(
                fields=["txn_type", "txn_id", "accounting_period"],
                name="billing_attribution_txn_period_uniq",
            ),
        ]


class LateAccountingAdjustment(Entity):
    txn_type = models.CharField(max_length=32)
    txn_id = models.CharField(max_length=128)
    original_period = models.CharField(max_length=64)
    recognized_period = models.CharField(max_length=64)
    accounting_period = models.CharField(max_length=64)
    late_flag = models.BooleanField(default=True)
    original_shift_id = models.UUIDField(null=True, blank=True, db_index=True)
    shift_id = models.UUIDField(null=True, blank=True, db_index=True)
    amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    reason_code = models.CharField(max_length=64, default="FIRST_INFLIGHT_CROSS_CLOSE")
    reason = models.TextField(blank=True, default="")
    idempotency_key = models.CharField(max_length=160, unique=True)
    created_by = models.UUIDField(null=True, blank=True)

    class Meta:
        db_table = "billing_lateaccountingadjustment"
        constraints = [
            states(
                "reason_code",
                ("FIRST_INFLIGHT_CROSS_CLOSE", "LATE_RECONCILIATION", "CHANNEL_LATE_CALLBACK"),
                "billing_late_reason_valid",
            ),
            models.CheckConstraint(condition=Q(late_flag=True), name="billing_late_flag_true"),
        ]
        indexes = [models.Index(fields=["txn_type", "txn_id", "recognized_period"])]


class ShiftAdjustment(Entity):
    shift_id = models.UUIDField(null=True, blank=True, db_index=True)
    accounting_period = models.CharField(max_length=64)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    reason = models.TextField()
    ref_txn_type = models.CharField(max_length=32, blank=True, default="")
    ref_txn_id = models.CharField(max_length=128, blank=True, default="")
    idempotency_key = models.CharField(max_length=160, unique=True)
    created_by = models.UUIDField(null=True, blank=True)

    class Meta:
        db_table = "billing_shiftadjustment"
        constraints = [
            models.CheckConstraint(condition=~Q(amount=0), name="billing_adjust_amount_nonzero"),
            models.CheckConstraint(condition=~Q(reason=""), name="billing_adjust_reason_required"),
        ]
        indexes = [models.Index(fields=["shift_id", "accounting_period"])]


class DailyCloseSnapshot(Entity):
    institution_id = models.CharField(max_length=64, default="DEFAULT")
    business_date = models.DateField(unique=True)
    snapshot = models.JSONField(default=dict)
    checksum = models.CharField(max_length=64)
    sealed_at = models.DateTimeField()
    created_by = models.UUIDField(null=True, blank=True)
    version = models.PositiveBigIntegerField(default=0)

    class Meta:
        db_table = "billing_dailyclosesnapshot"
        constraints = [version_gte0("billing_daily_version_gte0")]
