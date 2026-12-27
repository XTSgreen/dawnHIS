"""费用项与就诊财务状态投影模型。"""

from __future__ import annotations

from decimal import Decimal

from django.db import models
from django.db.models import F, Q

from .base import Entity, Versioned, nonneg, states, version_gte0

SOURCE_TYPES = ("ORDER", "ORDER_LINE", "EXECUTION_PLAN", "DISPENSE_RETURN", "RECALL")
CHARGE_STATUSES = (
    "DRAFT", "UNPAID", "PENDING", "POSTED", "INVOICED", "PARTIAL", "SETTLED", "VOID",
)
FIN_STATUSES = ("UNSETTLED", "PARTIAL", "SETTLED", "OVERPAID")


class ChargeItem(Versioned):
    encounter_id = models.UUIDField(db_index=True)
    source_type = models.CharField(max_length=24)
    source_id = models.UUIDField()
    source_line_id = models.UUIDField(null=True, blank=True)
    charge_kind = models.CharField(max_length=16)
    catalog_code = models.CharField(max_length=64)
    catalog_version = models.PositiveBigIntegerField(default=1)
    qty = models.DecimalField(max_digits=18, decimal_places=4)
    unit_price = models.DecimalField(max_digits=18, decimal_places=2)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    status = models.CharField(max_length=16, default="POSTED")
    idempotency_key = models.CharField(max_length=160, unique=True)
    request_hash = models.CharField(max_length=64, blank=True, default="")
    shift_id = models.UUIDField(null=True, blank=True, db_index=True)
    created_by = models.UUIDField(null=True, blank=True)

    class Meta:
        db_table = "billing_chargeitem"
        constraints = [
            states("source_type", SOURCE_TYPES, "billing_charge_source_type_valid"),
            states("charge_kind", ("DRUG", "SERVICE", "MATERIAL", "BED", "REGISTRATION", "ADJUST"),
                   "billing_charge_kind_valid"),
            states("status", CHARGE_STATUSES, "billing_charge_status_valid"),
            models.CheckConstraint(condition=Q(qty__gt=0), name="billing_charge_qty_gt0"),
            nonneg("unit_price", "billing_charge_unit_price_gte0"),
            nonneg("amount", "billing_charge_amount_gte0"),
            version_gte0("billing_charge_version_gte0"),
            models.UniqueConstraint(
                fields=["source_type", "source_id", "charge_kind"],
                name="billing_charge_source_kind_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=["encounter_id", "status"]),
            models.Index(fields=["encounter_id", "source_type", "source_id", "charge_kind"],
                         name="billing_charge_gate_idx"),
        ]


class EncounterFinancialState(Versioned):
    encounter_id = models.UUIDField(unique=True)
    total_charge = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    total_refund = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    total_settled_insurance = models.DecimalField(
        max_digits=18, decimal_places=2, default=Decimal("0.00")
    )
    deposit_balance = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    patient_payable = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    outstanding = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    has_refunded_drug_items = models.BooleanField(default=False)
    status = models.CharField(max_length=16, default="UNSETTLED")
    calc_version = models.BigIntegerField(default=0)
    source_watermark = models.BigIntegerField(default=0)
    last_trigger_event_id = models.CharField(max_length=128, blank=True, default="")

    class Meta:
        db_table = "billing_encounterfinancialstate"
        constraints = [
            states("status", FIN_STATUSES, "billing_fin_status_valid"),
            nonneg("total_charge", "billing_fin_total_charge_gte0"),
            nonneg("total_refund", "billing_fin_total_refund_gte0"),
            nonneg("total_settled_insurance", "billing_fin_settled_gte0"),
            nonneg("deposit_balance", "billing_fin_deposit_gte0"),
            version_gte0("billing_fin_version_gte0"),
            models.CheckConstraint(
                condition=Q(calc_version__gte=0) & Q(source_watermark__gte=0),
                name="billing_fin_calc_gte0",
            ),
        ]

    @property
    def total_settled(self):
        return self.total_settled_insurance

    @property
    def total_refunded(self):
        return self.total_refund


class EncounterFinancialStateHistory(Entity):
    encounter_id = models.UUIDField(db_index=True)
    calc_version = models.BigIntegerField()
    result_snapshot = models.JSONField(default=dict)
    source_watermark = models.BigIntegerField(default=0)
    trigger_event_id = models.CharField(max_length=128, blank=True, default="")
    calculated_at = models.DateTimeField()

    class Meta:
        db_table = "billing_encounterfinancialstatehistory"
        constraints = [
            models.UniqueConstraint(
                fields=["encounter_id", "calc_version"],
                name="billing_fin_history_enc_ver_uniq",
            ),
            models.CheckConstraint(
                condition=Q(calc_version__gte=0), name="billing_fin_history_ver_gte0"
            ),
        ]
