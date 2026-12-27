"""预交金账户、不可变流水与渠道通知去重模型。"""

from __future__ import annotations

from decimal import Decimal

from django.db import models
from django.db.models import Q

from .base import Entity, Versioned, nonneg, states, version_gte0

LEDGER_DIRECTIONS = ("CREDIT", "DEBIT", "REFUND", "ADJUST")
ACCOUNT_STATUSES = ("ACTIVE", "FROZEN", "CLOSED")


class DepositAccount(Versioned):
    patient_id = models.UUIDField(db_index=True)
    encounter_id = models.UUIDField(null=True, blank=True, db_index=True)
    balance = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    last_seq = models.BigIntegerField(default=0)
    status = models.CharField(max_length=16, default="ACTIVE")
    currency = models.CharField(max_length=8, default="CNY")

    class Meta:
        db_table = "billing_depositaccount"
        constraints = [
            states("status", ACCOUNT_STATUSES, "billing_account_status_valid"),
            nonneg("balance", "billing_account_balance_gte0"),
            models.CheckConstraint(
                condition=Q(last_seq__gte=0), name="billing_account_last_seq_gte0"
            ),
            version_gte0("billing_account_version_gte0"),
            models.UniqueConstraint(
                fields=["patient_id"],
                condition=Q(encounter_id__isnull=True),
                name="billing_account_patient_level_uniq",
            ),
            models.UniqueConstraint(
                fields=["patient_id", "encounter_id"],
                condition=Q(encounter_id__isnull=False),
                name="billing_account_patient_enc_uniq",
            ),
        ]
        indexes = [models.Index(fields=["patient_id", "status"])]


class DepositLedger(Entity):
    account = models.ForeignKey(
        DepositAccount, on_delete=models.PROTECT, related_name="ledger_rows"
    )
    seq = models.BigIntegerField()
    direction = models.CharField(max_length=16)
    amount = models.DecimalField(max_digits=18, decimal_places=2)
    balance_after = models.DecimalField(max_digits=18, decimal_places=2)
    idempotency_key = models.CharField(max_length=160, unique=True)
    request_hash = models.CharField(max_length=64, blank=True, default="")
    channel = models.CharField(max_length=64, blank=True, default="")
    channel_txn_no = models.CharField(max_length=160, null=True, blank=True)
    encounter_id = models.UUIDField(null=True, blank=True, db_index=True)
    shift_id = models.UUIDField(null=True, blank=True, db_index=True)
    reversal_of = models.UUIDField(null=True, blank=True)
    note = models.TextField(blank=True, default="")
    created_by = models.UUIDField(null=True, blank=True)

    class Meta:
        db_table = "billing_depositledger"
        constraints = [
            states("direction", LEDGER_DIRECTIONS, "billing_ledger_direction_valid"),
            models.CheckConstraint(condition=~Q(amount=0), name="billing_ledger_amount_nonzero"),
            models.CheckConstraint(
                condition=Q(balance_after__gte=0), name="billing_ledger_balance_after_gte0"
            ),
            models.CheckConstraint(condition=Q(seq__gt=0), name="billing_ledger_seq_gt0"),
            models.UniqueConstraint(
                fields=["account", "seq"], name="billing_ledger_account_seq_uniq"
            ),
            models.UniqueConstraint(
                fields=["channel", "channel_txn_no"],
                condition=Q(channel_txn_no__isnull=False) & ~Q(channel_txn_no=""),
                name="billing_ledger_channel_txn_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=["account", "seq"]),
            models.Index(fields=["encounter_id", "direction"]),
        ]


class DepositChannelNotify(Entity):
    channel = models.CharField(max_length=64)
    channel_txn_no = models.CharField(max_length=160)
    payload_hash = models.CharField(max_length=64, blank=True, default="")
    signature_verified = models.BooleanField(default=False)
    processed = models.BooleanField(default=False)
    amount = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    result_json = models.JSONField(default=dict)
    received_at = models.DateTimeField()

    class Meta:
        db_table = "billing_depositchannelnotify"
        constraints = [
            models.UniqueConstraint(
                fields=["channel", "channel_txn_no"],
                name="billing_channel_notify_uniq",
            )
        ]
