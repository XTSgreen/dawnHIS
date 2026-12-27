from django.db import models
from django.db.models import F, Q

from .base import Entity, Versioned, states

GREEN_SCOPES = ("registration", "lab", "imaging", "pharmacy", "bed_reserve")
GREEN_LIVE = ("REQUESTED", "APPROVED", "ACTIVE")
GREEN_TERMINAL = ("CONSUMED", "EXPIRED", "REVOKED", "REJECTED", "CANCELLED")


class TriageRecord(Versioned):
    encounter = models.ForeignKey("Encounter", on_delete=models.PROTECT)
    patient = models.ForeignKey("Patient", on_delete=models.PROTECT)
    level = models.PositiveSmallIntegerField()
    vitals = models.JSONField()
    chief_complaint = models.TextField(blank=True)
    reason = models.TextField(blank=True)
    created_by = models.UUIDField()
    reviewed_by = models.UUIDField(null=True)
    previous = models.ForeignKey("self", on_delete=models.PROTECT, null=True)
    rule_version = models.CharField(max_length=24, default="RULE_ONLY:v1")
    status = models.CharField(max_length=12, default="TRIAGED")

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(level__gte=1, level__lte=5), name="pr_triage_level"),
            models.UniqueConstraint(fields=["encounter"], condition=Q(status="TRIAGED"), name="pr_triage_active"),
            states("status", ("DRAFT", "TRIAGED", "RE_TRIAGED", "COMPLETED", "CANCELLED"), "pr_triage_status"),
        ]


class GreenChannelApproval(Versioned):
    encounter = models.ForeignKey("Encounter", on_delete=models.PROTECT)
    patient = models.ForeignKey("Patient", on_delete=models.PROTECT)
    requested_by = models.UUIDField()
    approved_by = models.UUIDField(null=True)
    approver_role = models.CharField(max_length=40, blank=True)
    scope = models.JSONField()
    reason = models.TextField()
    decision_reason = models.TextField(blank=True)
    valid_until = models.DateTimeField(db_index=True)
    status = models.CharField(max_length=12, default="REQUESTED")

    class Meta:
        constraints = [
            models.CheckConstraint(condition=~Q(approved_by=F("requested_by")), name="pr_green_distinct_reviewer"),
            models.CheckConstraint(condition=Q(valid_until__gt=F("created_at")), name="pr_green_window"),
            models.UniqueConstraint(fields=["encounter"], condition=Q(status__in=GREEN_LIVE), name="pr_green_active"),
            states("status", (*GREEN_LIVE, *GREEN_TERMINAL), "pr_green_status"),
        ]


class GreenChannelGrant(Versioned):
    approval = models.OneToOneField(GreenChannelApproval, on_delete=models.PROTECT)
    encounter = models.ForeignKey("Encounter", on_delete=models.PROTECT)
    scope = models.JSONField()
    granted_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    status = models.CharField(max_length=12, default="ACTIVE")

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(expires_at__gt=F("granted_at")), name="pr_grant_window"),
            states("status", ("ACTIVE", "CONSUMED", "EXPIRED", "REVOKED"), "pr_grant_status"),
        ]


class GreenChannelUsage(Entity):
    grant = models.ForeignKey(GreenChannelGrant, on_delete=models.PROTECT)
    target_type = models.CharField(max_length=20)
    target_id = models.UUIDField()
    consumed_by = models.UUIDField(null=True)
    consumed_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["grant", "target_type", "target_id"], name="pr_green_usage_once"),
            states("target_type", GREEN_SCOPES, "pr_green_usage_scope"),
        ]
