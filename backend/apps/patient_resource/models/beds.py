from django.db import models
from django.db.models import F, Q

from .base import Entity, Versioned, states

BED_STATUSES = ("AVAILABLE", "RESERVED", "OCCUPIED", "CLEANING", "MAINTENANCE", "RETIRED")
RECALL_LIVE = ("OPEN", "ACCEPTED")


class Bed(Versioned):
    ward_id = models.UUIDField()
    department_code = models.CharField(max_length=32)
    code = models.CharField(max_length=32)
    bed_type = models.CharField(max_length=24, default="STANDARD")
    status = models.CharField(max_length=12, default="AVAILABLE")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["ward_id", "code"], name="pr_bed_ward_code"),
            states("status", BED_STATUSES, "pr_bed_status"),
        ]


class ActiveBedOccupancy(Versioned):
    patient = models.OneToOneField("Patient", on_delete=models.PROTECT)
    encounter = models.OneToOneField("Encounter", on_delete=models.PROTECT)
    bed = models.OneToOneField(Bed, on_delete=models.PROTECT)
    status = models.CharField(max_length=12, default="RESERVED")
    reserved_by = models.UUIDField(null=True)
    reserved_at = models.DateTimeField()
    occupied_at = models.DateTimeField(null=True)
    expires_at = models.DateTimeField(null=True, db_index=True)
    admission_ref = models.CharField(max_length=120, blank=True)

    class Meta:
        constraints = [states("status", ("RESERVED", "OCCUPIED"), "pr_occupancy_active")]


class BedOccupancyHistory(Entity):
    occupancy_id = models.UUIDField()
    patient = models.ForeignKey("Patient", on_delete=models.PROTECT)
    encounter = models.ForeignKey("Encounter", on_delete=models.PROTECT)
    bed = models.ForeignKey(Bed, on_delete=models.PROTECT)
    from_status = models.CharField(max_length=12, blank=True)
    to_status = models.CharField(max_length=12)
    event_type = models.CharField(max_length=24)
    actor_id = models.UUIDField(null=True)
    occurred_at = models.DateTimeField()
    reason = models.TextField(blank=True)
    snapshot = models.JSONField()
    payload_hash = models.CharField(max_length=64)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["occupancy_id", "event_type", "occurred_at"], name="pr_bed_history_event"),
        ]


class BedTransfer(Versioned):
    source_occupancy_id = models.UUIDField(unique=True)
    target_occupancy_id = models.UUIDField()
    patient = models.ForeignKey("Patient", on_delete=models.PROTECT)
    encounter = models.ForeignKey("Encounter", on_delete=models.PROTECT)
    reason = models.TextField()
    operator_id = models.UUIDField(null=True)
    idempotency_key = models.CharField(max_length=64, unique=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=~Q(source_occupancy_id=F("target_occupancy_id")), name="pr_transfer_distinct"),
        ]


class DischargeRecord(Entity):
    occupancy_id = models.UUIDField(unique=True)
    encounter = models.OneToOneField("Encounter", on_delete=models.PROTECT)
    disposition = models.CharField(max_length=32)
    discharged_at = models.DateTimeField()
    operator_id = models.UUIDField(null=True)


class DischargeRecall(Versioned):
    source_encounter = models.ForeignKey("Encounter", on_delete=models.PROTECT, related_name="+")
    new_encounter = models.OneToOneField("Encounter", on_delete=models.PROTECT, related_name="+", null=True)
    patient = models.ForeignKey("Patient", on_delete=models.PROTECT)
    department_code = models.CharField(max_length=32)
    recall_type = models.CharField(max_length=32)
    reason = models.TextField()
    due_at = models.DateTimeField(db_index=True)
    status = models.CharField(max_length=12, default="OPEN")

    class Meta:
        constraints = [
            models.CheckConstraint(condition=~Q(source_encounter=F("new_encounter")), name="pr_recall_distinct"),
            models.UniqueConstraint(fields=["patient", "source_encounter"], condition=Q(status__in=RECALL_LIVE),
                                    name="pr_recall_active"),
            states("status", (*RECALL_LIVE, "ADMITTED", "CLOSED", "CANCELLED", "EXPIRED"), "pr_recall_status"),
        ]
