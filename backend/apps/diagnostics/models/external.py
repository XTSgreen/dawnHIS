"""外部 LIS/PACS 发送方、消息、隔离与停嘱传播模型。"""

from __future__ import annotations

from django.db import models
from django.db.models import Q

from .base import Entity, Versioned, states, version_gte0

SENDER_TYPES = ("LIS", "PACS")
MESSAGE_OUTCOMES = (
    "ACCEPTED",
    "DUPLICATE",
    "QUARANTINED",
    "LATE_AFTER_STOP",
    "REJECTED_EMPTY",
)
QUARANTINE_REASONS = (
    "PATIENT_MISMATCH",
    "ORDER_MISMATCH",
    "BARCODE_MISMATCH",
    "EMPTY_RESULT",
    "UNKNOWN_SENDER",
    "PARSE_ERROR",
)
STOP_CHANNELS = ("LIS", "PACS")
STOP_STATUSES = ("PENDING", "SENT", "ACKED", "FAILED")


class ExternalSender(Versioned):
    sender_code = models.CharField(max_length=64, unique=True)
    sender_type = models.CharField(max_length=16)
    shared_secret_hash = models.CharField(max_length=64, blank=True, default="")
    certificate_fingerprint = models.CharField(max_length=128, blank=True, default="")
    status = models.CharField(max_length=16, default="ACTIVE")

    class Meta:
        db_table = "diagnostics_externalsender"
        constraints = [
            states("sender_type", SENDER_TYPES, "diag_sender_type"),
            states("status", ("ACTIVE", "DISABLED"), "diag_sender_status"),
            version_gte0("diag_sender_version_gte0"),
        ]


class ExternalMessage(Versioned):
    sender_code = models.CharField(max_length=64, db_index=True)
    msg_no = models.CharField(max_length=128)
    msg_type = models.CharField(max_length=64, default="")
    channel = models.CharField(max_length=16, default="")
    payload_hash = models.CharField(max_length=64)
    local_order_no = models.CharField(max_length=64, blank=True, default="")
    specimen_barcode = models.CharField(max_length=128, blank=True, default="")
    accession_no = models.CharField(max_length=128, blank=True, default="")
    patient_no = models.CharField(max_length=128, blank=True, default="")
    outcome = models.CharField(max_length=32)
    stop_version = models.BigIntegerField(default=0)
    raw_payload = models.JSONField(default=dict)
    response_json = models.JSONField(default=dict)
    received_at = models.DateTimeField()

    class Meta:
        db_table = "diagnostics_externalmessage"
        constraints = [
            models.UniqueConstraint(
                fields=["sender_code", "msg_no"],
                name="diag_ext_message_sender_msg_uniq",
            ),
            states("outcome", MESSAGE_OUTCOMES, "diag_ext_message_outcome"),
            models.CheckConstraint(
                condition=Q(stop_version__gte=0),
                name="diag_ext_message_stop_version_gte0",
            ),
            version_gte0("diag_ext_message_version_gte0"),
        ]
        indexes = [
            models.Index(fields=["local_order_no", "received_at"]),
            models.Index(fields=["outcome", "received_at"]),
        ]


class ExternalQuarantine(Versioned):
    message = models.ForeignKey(
        ExternalMessage, on_delete=models.PROTECT, related_name="quarantines"
    )
    reason_code = models.CharField(max_length=32)
    raw_payload = models.JSONField(default=dict)
    status = models.CharField(max_length=16, default="OPEN")
    resolved_by = models.UUIDField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "diagnostics_externalquarantine"
        constraints = [
            states("reason_code", QUARANTINE_REASONS, "diag_quarantine_reason"),
            states("status", ("OPEN", "RESOLVED", "DISMISSED"), "diag_quarantine_status"),
            version_gte0("diag_quarantine_version_gte0"),
        ]
        indexes = [models.Index(fields=["status", "reason_code"])]


class StopPropagation(Versioned):
    order_id = models.UUIDField(db_index=True)
    stop_version = models.BigIntegerField()
    channel = models.CharField(max_length=16)
    status = models.CharField(max_length=16, default="PENDING")
    ack_no = models.CharField(max_length=128, blank=True, default="")
    acked_at = models.DateTimeField(null=True, blank=True)
    outbox_event_id = models.UUIDField(null=True, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True, default="")
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "diagnostics_stoppropagation"
        constraints = [
            models.UniqueConstraint(
                fields=["order_id", "stop_version", "channel"],
                name="diag_stop_order_ver_channel_uniq",
            ),
            states("channel", STOP_CHANNELS, "diag_stop_channel"),
            states("status", STOP_STATUSES, "diag_stop_status"),
            models.CheckConstraint(
                condition=Q(stop_version__gte=1), name="diag_stop_version_gte1"
            ),
            version_gte0("diag_stop_version_gte0"),
        ]
        indexes = [models.Index(fields=["order_id", "channel", "status"])]
