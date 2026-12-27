"""医保结算、回调去重与严格对账记录模型。"""

from __future__ import annotations

from decimal import Decimal

from django.db import models
from django.db.models import Q

from .base import Entity, Versioned, nonneg, states, version_gte0

SETTLE_STATUSES = ("DRAFT", "SUBMITTED", "ACCEPTED", "RECONCILED", "FAILED", "CANCELLED")


class InsuranceSettlement(Versioned):
    encounter_id = models.UUIDField(db_index=True)
    patient_id = models.UUIDField(null=True, blank=True, db_index=True)
    settle_no = models.CharField(max_length=128, unique=True)
    external_request_no = models.CharField(max_length=128, unique=True)
    status = models.CharField(max_length=16, default="DRAFT")
    total_amount = models.DecimalField(max_digits=18, decimal_places=2)
    fund_pay = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    personal_account_pay = models.DecimalField(
        max_digits=18, decimal_places=2, default=Decimal("0.00")
    )
    self_pay = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    other_pay = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    breakdown = models.JSONField(default=dict)
    channel_version = models.BigIntegerField(default=0)
    channel_trade_no = models.CharField(max_length=160, blank=True, default="")
    shift_id = models.UUIDField(null=True, blank=True, db_index=True)
    request_hash = models.CharField(max_length=64, blank=True, default="")
    submitted_at = models.DateTimeField(null=True, blank=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    reconciled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "billing_insurancesettlement"
        constraints = [
            states("status", SETTLE_STATUSES, "billing_settle_status_valid"),
            models.CheckConstraint(
                condition=Q(total_amount__gt=0), name="billing_settle_total_gt0"
            ),
            nonneg("fund_pay", "billing_settle_fund_gte0"),
            nonneg("personal_account_pay", "billing_settle_account_gte0"),
            nonneg("self_pay", "billing_settle_self_gte0"),
            nonneg("other_pay", "billing_settle_other_gte0"),
            version_gte0("billing_settle_version_gte0"),
        ]
        indexes = [models.Index(fields=["encounter_id", "status"])]

    @property
    def amount(self):
        return self.total_amount

    @property
    def fund_amount(self):
        return self.fund_pay

    @property
    def account_amount(self):
        return self.personal_account_pay

    @property
    def cash_amount(self):
        return self.self_pay

    @property
    def other_amount(self):
        return self.other_pay


class InsuranceSettlementCallback(Entity):
    settle_no = models.CharField(max_length=128, db_index=True)
    callback_no = models.CharField(max_length=160, unique=True)
    payload_hash = models.CharField(max_length=64, default="")
    channel_status = models.CharField(max_length=32, blank=True, default="")
    channel_trade_no = models.CharField(max_length=160, blank=True, default="")
    channel_amounts = models.JSONField(default=dict)
    signature_verified = models.BooleanField(default=False)
    applied = models.BooleanField(default=False)
    stale = models.BooleanField(default=False)
    received_at = models.DateTimeField()

    class Meta:
        db_table = "billing_insurancesettlementcallback"
        indexes = [models.Index(fields=["settle_no", "received_at"])]


class SettlementReconciliation(Entity):
    batch_no = models.CharField(max_length=128)
    settle_no = models.CharField(max_length=128)
    expected_amount = models.DecimalField(max_digits=18, decimal_places=2)
    actual_amount = models.DecimalField(max_digits=18, decimal_places=2)
    variance_amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    result = models.CharField(max_length=16, default="UNRESOLVED")

    class Meta:
        db_table = "billing_settlementreconciliation"
        constraints = [
            states("result", ("MATCH", "VARIANCE", "UNRESOLVED"), "billing_recon_result_valid"),
            models.UniqueConstraint(
                fields=["batch_no", "settle_no"],
                name="billing_recon_batch_settle_uniq",
            ),
        ]
