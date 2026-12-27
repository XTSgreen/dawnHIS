from django.db import models
from django.db.models import F, Q

from .base import Entity, Versioned, states

IDENTIFIER_TYPES = ("NATIONAL_ID", "CN_ID", "PASSPORT", "PHONE", "HK_ID", "MO_ID", "TW_ID", "OTHER")
ENCOUNTER_MODES = ("OUTPATIENT", "EMERGENCY", "OBSERVATION", "INPATIENT")
ACTIVE_ENCOUNTERS = (
    "PLANNED", "ARRIVED", "IN_PROGRESS", "ACTIVE", "REGISTERED", "IN_CONSULTATION",
)


class Patient(Versioned):
    mrn = models.CharField(max_length=40, unique=True)
    name = models.CharField(max_length=120)
    birth_date = models.DateField(null=True)
    sex = models.CharField(max_length=20, blank=True)
    status = models.CharField(max_length=24, default="ACTIVE")
    department_code = models.CharField(max_length=32, blank=True)

    class Meta:
        constraints = [states("status", ("ACTIVE", "MERGED_REDIRECT"), "pr_patient_status")]


class Encounter(Versioned):
    patient = models.ForeignKey(Patient, on_delete=models.PROTECT)
    department_code = models.CharField(max_length=32)
    attending_id = models.UUIDField(null=True)
    mode = models.CharField(max_length=20, default="OUTPATIENT")
    status = models.CharField(max_length=20, default="ACTIVE")
    previous_encounter = models.ForeignKey("self", on_delete=models.PROTECT, null=True)
    started_at = models.DateTimeField(null=True)
    ended_at = models.DateTimeField(null=True)
    discharge_blocked = models.BooleanField(default=False)

    class Meta:
        constraints = [
            states("mode", ENCOUNTER_MODES, "pr_encounter_mode"),
            states("status", (*ACTIVE_ENCOUNTERS, "CLOSED", "CANCELLED", "DISCHARGED"), "pr_encounter_status"),
            models.CheckConstraint(
                condition=Q(status__in=ACTIVE_ENCOUNTERS, ended_at__isnull=True)
                | Q(status__in=("CLOSED", "CANCELLED", "DISCHARGED"),
                    ended_at__gte=F("created_at"), ended_at__isnull=False),
                name="pr_encounter_end",
            ),
        ]


class PatientIdentifier(Versioned):
    patient = models.ForeignKey(Patient, on_delete=models.PROTECT)
    id_type = models.CharField(max_length=20)
    issuer = models.CharField(max_length=24, default="")
    normalized_hash = models.BinaryField(max_length=32)
    value_enc = models.BinaryField()
    key_version = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=20, default="ACTIVE")

    class Meta:
        constraints = [
            states("id_type", IDENTIFIER_TYPES, "pr_identifier_type"),
            states("status", ("PENDING_VERIFY", "ACTIVE", "MERGED", "RETIRED", "REJECTED"), "pr_identifier_status"),
            models.UniqueConstraint(
                fields=["id_type", "issuer", "normalized_hash"], condition=Q(status="ACTIVE"),
                name="pr_identifier_active",
            ),
        ]


class EmpiMergeRequest(Versioned):
    source = models.ForeignKey(Patient, on_delete=models.PROTECT, related_name="+")
    target = models.ForeignKey(Patient, on_delete=models.PROTECT, related_name="+")
    requester_id = models.UUIDField()
    reviewer_id = models.UUIDField(null=True)
    reason = models.TextField()
    evidence_json = models.JSONField(default=dict)
    status = models.CharField(max_length=20, default="REQUESTED")

    class Meta:
        constraints = [
            models.CheckConstraint(condition=~Q(source=F("target")), name="pr_merge_distinct"),
            models.CheckConstraint(condition=~Q(requester_id=F("reviewer_id")), name="pr_merge_review"),
            states("status", ("REQUESTED", "PENDING_REVIEW", "APPROVED", "APPLIED", "REJECTED", "CANCELLED", "FAILED"),
                   "pr_merge_status"),
        ]


class PatientAlias(Entity):
    alias_mrn = models.CharField(max_length=40, unique=True)
    canonical_patient = models.ForeignKey(Patient, on_delete=models.PROTECT)
    merge = models.ForeignKey(EmpiMergeRequest, on_delete=models.PROTECT)
    merged_at = models.DateTimeField()
