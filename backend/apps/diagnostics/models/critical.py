"""危急值递送、确认与尝试记录模型。"""

from __future__ import annotations

from django.db import models
from django.db.models import Q

from .base import Entity, Versioned, states, version_gte0

CRITICAL_STATUSES = ("PENDING", "DELIVERED", "ACKED", "ESCALATED", "CLOSED")
CREDENTIAL_METHODS = ("PASSWORD_REAUTH", "MFA", "BADGE_PIN")


class CriticalValueDelivery(Versioned):
    report = models.ForeignKey(
        "diagnostics.LabReport",
        on_delete=models.PROTECT,
        related_name="critical_deliveries",
    )
    report_version = models.PositiveBigIntegerField()
    item_code = models.CharField(max_length=64)
    value_hash = models.CharField(max_length=64, blank=True, default="")
    value_snapshot = models.JSONField(default=dict)
    rule_version = models.CharField(max_length=64, default="CRITICAL_RULES:v1")
    target_doctor_id = models.UUIDField(null=True, blank=True)
    patient_id = models.UUIDField(db_index=True)
    encounter_id = models.UUIDField(db_index=True)
    status = models.CharField(max_length=16, default="PENDING")
    delivered_at = models.DateTimeField(null=True, blank=True)
    acked_at = models.DateTimeField(null=True, blank=True)
    acked_by = models.UUIDField(null=True, blank=True)
    escalated_at = models.DateTimeField(null=True, blank=True)
    escalation_level = models.PositiveIntegerField(default=0)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "diagnostics_criticalvaluedelivery"
        constraints = [
            models.UniqueConstraint(
                fields=["report", "report_version", "item_code"],
                name="diag_crit_delivery_report_ver_item_uniq",
            ),
            states("status", CRITICAL_STATUSES, "diag_crit_delivery_status"),
            version_gte0("diag_crit_delivery_version_gte0"),
        ]
        indexes = [models.Index(fields=["patient_id", "status"])]


class CriticalValueAck(Entity):
    delivery = models.OneToOneField(
        CriticalValueDelivery,
        on_delete=models.PROTECT,
        related_name="ack",
    )
    acked_by = models.UUIDField()
    credential_method = models.CharField(max_length=24)
    opinion = models.TextField()
    acked_at = models.DateTimeField()
    evidence = models.JSONField(default=dict)

    class Meta:
        db_table = "diagnostics_criticalvalueack"
        constraints = [
            states("credential_method", CREDENTIAL_METHODS, "diag_crit_ack_method"),
            models.CheckConstraint(
                condition=~Q(opinion__regex=r"^\s*$"),
                name="diag_crit_ack_opinion_nonempty",
            ),
        ]


class CriticalValueAttempt(Entity):
    delivery = models.ForeignKey(
        CriticalValueDelivery,
        on_delete=models.PROTECT,
        related_name="attempts",
    )
    channel = models.CharField(max_length=32)
    target = models.CharField(max_length=128, blank=True, default="")
    sent_at = models.DateTimeField()
    ack_ref = models.CharField(max_length=128, blank=True, default="")
    result = models.CharField(max_length=32)
    detail = models.JSONField(default=dict)

    class Meta:
        db_table = "diagnostics_criticalvalueattempt"
        indexes = [models.Index(fields=["delivery", "sent_at"])]
