"""标本全生命周期、交接与绑定审计模型。"""

from __future__ import annotations

from django.db import models
from django.db.models import Q

from .base import Entity, Versioned, states, version_gte0

SPECIMEN_STATUSES = (
    "REQUESTED",
    "APPLIED",
    "COLLECTED",
    "IN_TRANSIT",
    "RECEIVED",
    "CONSUMED",
    "DISPOSED",
    "REJECTED",
    "CANCELLED",
)


class Specimen(Versioned):
    barcode = models.CharField(max_length=128, unique=True)
    order_id = models.UUIDField(db_index=True)
    patient_id = models.UUIDField(db_index=True)
    encounter_id = models.UUIDField(db_index=True)
    status = models.CharField(max_length=16, default="APPLIED")
    replaced_specimen = models.OneToOneField(
        "self",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="replacement",
    )
    recollect_seq = models.PositiveIntegerField(default=0)
    item_codes = models.JSONField(default=list)
    container_type = models.CharField(max_length=64, blank=True, default="")
    collector_id = models.UUIDField(null=True, blank=True)
    receiver_id = models.UUIDField(null=True, blank=True)
    collected_at = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField(null=True, blank=True)
    disposed_at = models.DateTimeField(null=True, blank=True)
    reject_reason_code = models.CharField(max_length=64, blank=True, default="")
    reject_reason_text = models.TextField(blank=True, default="")

    class Meta:
        db_table = "diagnostics_specimen"
        constraints = [
            states("status", SPECIMEN_STATUSES, "diag_specimen_status"),
            version_gte0("diag_specimen_version_gte0"),
            models.CheckConstraint(
                condition=~Q(status="REJECTED") | ~Q(reject_reason_code=""),
                name="diag_specimen_reject_reason_required",
            ),
            models.CheckConstraint(
                condition=Q(recollect_seq__gte=0),
                name="diag_specimen_recollect_seq_gte0",
            ),
        ]
        indexes = [
            models.Index(fields=["order_id", "status"]),
            models.Index(fields=["patient_id", "encounter_id"]),
            models.Index(
                fields=["status"],
                name="diag_specimen_active_idx",
                condition=~Q(status__in=("DISPOSED", "CANCELLED", "REJECTED")),
            ),
        ]


class SpecimenHandover(Versioned):
    specimen = models.ForeignKey(
        Specimen, on_delete=models.PROTECT, related_name="handovers"
    )
    from_user_id = models.UUIDField(null=True, blank=True)
    to_user_id = models.UUIDField(null=True, blank=True)
    at = models.DateTimeField()
    transport_note = models.TextField(blank=True, default="")

    class Meta:
        db_table = "diagnostics_specimenhandover"
        constraints = [version_gte0("diag_handover_version_gte0")]
        indexes = [models.Index(fields=["specimen", "at"])]


class SpecimenBindingAudit(Entity):
    specimen = models.ForeignKey(
        Specimen, on_delete=models.PROTECT, related_name="binding_audits"
    )
    action = models.CharField(max_length=64)
    actor_id = models.UUIDField()
    payload_hash = models.CharField(max_length=64)
    detail = models.JSONField(default=dict)
    at = models.DateTimeField()

    class Meta:
        db_table = "diagnostics_specimenbindingaudit"
        indexes = [models.Index(fields=["specimen", "at"])]
