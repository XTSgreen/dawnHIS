from django.db import models
from django.db.models import F, Q

from .base import Versioned, states

SCHEDULE_LIVE = ("PUBLISHED", "CLOSED")


class DoctorSchedule(Versioned):
    doctor_id = models.UUIDField()
    department_code = models.CharField(max_length=32)
    start_at = models.DateTimeField()
    end_at = models.DateTimeField()
    capacity = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=12, default="DRAFT")
    next_ticket_no = models.PositiveBigIntegerField(default=1)
    room_id = models.CharField(max_length=64, blank=True)
    cancel_before_seconds = models.PositiveIntegerField(default=0)
    allow_deferred_payment = models.BooleanField(default=False)

    class Meta:
        constraints = [
            states("status", ("DRAFT", "PUBLISHED", "CLOSED", "CANCELLED"), "pr_schedule_status"),
            models.CheckConstraint(condition=Q(end_at__gt=F("start_at")), name="pr_schedule_range"),
        ]


class ScheduleSlot(Versioned):
    schedule = models.ForeignKey(DoctorSchedule, on_delete=models.PROTECT)
    slot_date = models.DateField()
    start_at = models.DateTimeField()
    end_at = models.DateTimeField()
    capacity = models.PositiveIntegerField()
    used = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=12, default="OPEN")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["schedule", "slot_date", "start_at"], name="pr_slot_interval"),
            models.CheckConstraint(condition=Q(used__lte=F("capacity")), name="pr_slot_used"),
            models.CheckConstraint(condition=Q(end_at__gt=F("start_at")), name="pr_slot_range"),
            states("status", ("OPEN", "CLOSED"), "pr_slot_status"),
        ]


class SlotHold(Versioned):
    slot = models.ForeignKey(ScheduleSlot, on_delete=models.PROTECT)
    patient = models.ForeignKey("Patient", on_delete=models.PROTECT)
    token_hash = models.CharField(max_length=64)
    expires_at = models.DateTimeField(db_index=True)
    status = models.CharField(max_length=12, default="ACTIVE")
    idempotency_key = models.CharField(max_length=64, unique=True)
    device_hash = models.CharField(max_length=64, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["slot", "patient"], condition=Q(status="ACTIVE"), name="pr_hold_active"),
            states("status", ("ACTIVE", "CONFIRMED", "EXPIRED", "CANCELLED"), "pr_hold_status"),
        ]


class Registration(Versioned):
    slot = models.ForeignKey(ScheduleSlot, on_delete=models.PROTECT)
    patient = models.ForeignKey("Patient", on_delete=models.PROTECT)
    encounter = models.ForeignKey("Encounter", on_delete=models.PROTECT)
    hold = models.OneToOneField(SlotHold, on_delete=models.PROTECT)
    ticket_no = models.PositiveBigIntegerField()
    idempotency_key = models.CharField(max_length=64, unique=True)
    status = models.CharField(max_length=12, default="BOOKED")
    cancel_until = models.DateTimeField()
    payment_state = models.CharField(max_length=12)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["slot", "encounter"], name="pr_registration_slot_encounter"),
            states("status", ("HELD", "BOOKED", "CANCELLED", "EXPIRED"), "pr_registration_status"),
            states("payment_state", ("PENDING", "WAIVED", "VERIFIED", "DEFERRED"), "pr_registration_payment"),
        ]
