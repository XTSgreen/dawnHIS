"""会诊申请、邀请、协作授权与参与人模型。"""

from __future__ import annotations

from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from .base import Entity, Versioned, states

CONSULT_STATUSES = ("INVITED", "ACCEPTED", "COMPLETED", "REJECTED", "EXPIRED", "CANCELLED")
INVITE_STATUSES = ("PENDING", "ACCEPTED", "REJECTED", "EXPIRED", "CANCELLED")
GRANT_STATUSES = ("ACTIVE", "REVOKED", "EXPIRED")
TERMINAL_CONSULT_STATUSES = ("COMPLETED", "REJECTED", "EXPIRED", "CANCELLED")


class ConsultationRecord(Versioned):
    request_no = models.CharField(max_length=64, unique=True)
    encounter_id = models.UUIDField(db_index=True)
    patient_id = models.UUIDField()
    requester_id = models.UUIDField()
    consult_type = models.CharField(max_length=32, default="GENERAL")
    status = models.CharField(max_length=16, default="INVITED")
    reason = models.TextField(blank=True, default="")
    conclusion = models.TextField(blank=True, default="")
    due_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            states("status", CONSULT_STATUSES, "emr_consult_status"),
            models.CheckConstraint(condition=Q(due_at__gt=F("created_at")), name="emr_consult_due"),
            models.UniqueConstraint(
                fields=["encounter_id", "consult_type"],
                condition=Q(status__in=("INVITED", "ACCEPTED")),
                name="emr_consult_active_uniq",
            ),
        ]


class ConsultInvite(Versioned):
    consult = models.ForeignKey(
        ConsultationRecord, on_delete=models.PROTECT, related_name="invites",
    )
    invitee_id = models.UUIDField()
    status = models.CharField(max_length=16, default="PENDING")
    responded_at = models.DateTimeField(null=True, blank=True)
    response_comment = models.TextField(blank=True, default="")

    class Meta:
        constraints = [
            states("status", INVITE_STATUSES, "emr_invite_status"),
            models.UniqueConstraint(fields=["consult", "invitee_id"], name="emr_invite_unique"),
        ]


class ConsultGrant(Versioned):
    consult = models.ForeignKey(
        ConsultationRecord, on_delete=models.PROTECT, related_name="grants",
    )
    invitee_id = models.UUIDField()
    encounter_id = models.UUIDField()
    scope = models.JSONField(default=list)
    status = models.CharField(max_length=16, default="ACTIVE")
    granted_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            states("status", GRANT_STATUSES, "emr_grant_status"),
            models.CheckConstraint(condition=Q(expires_at__gt=F("granted_at")), name="emr_grant_window"),
            models.UniqueConstraint(
                fields=["consult", "invitee_id"],
                condition=Q(status="ACTIVE"),
                name="emr_grant_active_uniq",
            ),
        ]


class ConsultParticipant(Entity):
    consult = models.ForeignKey(
        ConsultationRecord, on_delete=models.PROTECT, related_name="participants",
    )
    staff_id = models.UUIDField()
    role = models.CharField(max_length=24, default="INVITEE")
    added_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["consult", "staff_id"], name="emr_participant_uniq"),
        ]
