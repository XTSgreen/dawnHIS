from django.db import models
from django.db.models import Q

from .base import Entity, Versioned, states

QUEUE_ENGAGED = ("CALLED", "IN_CONSULTATION")
QUEUE_LIVE = ("WAITING", "CALLED", "IN_CONSULTATION", "SKIPPED", "NO_SHOW")


class QueueTicket(Versioned):
    schedule = models.ForeignKey("DoctorSchedule", on_delete=models.PROTECT, null=True)
    encounter = models.ForeignKey("Encounter", on_delete=models.PROTECT)
    patient = models.ForeignKey("Patient", on_delete=models.PROTECT)
    department_code = models.CharField(max_length=32)
    ticket_no = models.PositiveBigIntegerField()
    priority = models.PositiveSmallIntegerField(default=0)
    enqueued_at = models.DateTimeField()
    status = models.CharField(max_length=20, default="WAITING")
    called_by = models.UUIDField(null=True)
    doctor_id = models.UUIDField(null=True)
    room_id = models.CharField(max_length=64, blank=True)
    session_id = models.CharField(max_length=128, blank=True)
    device_hash = models.CharField(max_length=64, blank=True)
    lease_token_hash = models.CharField(max_length=64, blank=True)
    lease_expires_at = models.DateTimeField(null=True, db_index=True)
    call_seq = models.PositiveIntegerField(default=0)
    requeue_count = models.PositiveIntegerField(default=0)
    checked_in_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["department_code", "status", "-priority", "enqueued_at"])]
        constraints = [
            models.UniqueConstraint(fields=["schedule", "ticket_no"], name="pr_ticket_schedule_number"),
            models.UniqueConstraint(fields=["schedule", "encounter"], name="pr_ticket_schedule_encounter"),
            models.UniqueConstraint(fields=["encounter"], condition=Q(schedule__isnull=True), name="pr_ticket_unscheduled"),
            models.UniqueConstraint(fields=["encounter"], condition=Q(status__in=QUEUE_ENGAGED), name="pr_ticket_encounter_engaged"),
            models.UniqueConstraint(fields=["room_id"], condition=Q(status__in=QUEUE_ENGAGED) & ~Q(room_id=""),
                                    name="pr_ticket_room_engaged"),
            models.UniqueConstraint(fields=["doctor_id"], condition=Q(status__in=QUEUE_ENGAGED, doctor_id__isnull=False),
                                    name="pr_ticket_doctor_engaged"),
            models.CheckConstraint(condition=Q(priority__lte=9), name="pr_ticket_priority"),
            states("status", (*QUEUE_LIVE, "COMPLETED", "CANCELLED"), "pr_ticket_status"),
        ]


class QueueCallLog(Entity):
    ticket = models.ForeignKey(QueueTicket, on_delete=models.PROTECT)
    call_seq = models.PositiveIntegerField()
    actor_id = models.UUIDField()
    room_id = models.CharField(max_length=64)
    called_at = models.DateTimeField()
    outcome = models.CharField(max_length=20, default="CALLED")
    lease_expires_at = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["ticket", "call_seq"], name="pr_call_sequence")]


class QueuePolicy(Entity):
    scope_key = models.CharField(max_length=32)
    policy_json = models.JSONField(default=dict)
    version = models.PositiveBigIntegerField()
    status = models.CharField(max_length=12, default="PUBLISHED")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["scope_key", "version"], name="pr_queue_policy_version"),
            states("status", ("PUBLISHED",), "pr_queue_policy_status"),
        ]
