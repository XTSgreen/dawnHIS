"""HL7 发送方、收件箱、解析结果、映射与 ACK 日志模型。"""

from __future__ import annotations

from django.db import models
from django.utils import timezone
from django.db.models import Q

from .base import Entity, VersionedEntity, states, version_gte0

HL7_STATUSES = (
    "RECEIVED", "PARSED", "PROCESSING", "APPLIED", "QUARANTINED",
    "REJECTED", "FAILED",
)
HL7_MAPPING_TYPES = (
    "PATIENT", "ENCOUNTER", "ORDER", "SPECIMEN", "LAB_REPORT",
    "IMAGING_REPORT", "ADT_EVENT",
)
HL7_MAPPING_OUTCOMES = ("APPLIED", "IGNORED", "QUARANTINED", "FAILED")


class HL7Sender(VersionedEntity):
    tenant_id = models.CharField(max_length=64, default="default", db_index=True)
    sender_code = models.CharField(max_length=64)
    facility = models.CharField(max_length=128, blank=True, default="")
    app = models.CharField(max_length=128, blank=True, default="")
    cert_fingerprint = models.CharField(max_length=256, unique=True)
    signing_key_id = models.CharField(max_length=128, blank=True, default="")
    shared_secret = models.CharField(max_length=256, blank=True, default="")
    allowed_message_types = models.JSONField(default=list)
    allowed_ip_cidr = models.CharField(max_length=64, null=True, blank=True)
    enabled = models.BooleanField(default=True)
    service_user_id = models.UUIDField(null=True, blank=True)

    class Meta:
        db_table = "ir_hl7sender"
        constraints = [
            models.UniqueConstraint(
                fields=["tenant_id", "sender_code"], name="ir_hs_tenant_code_uniq",
            ),
            models.CheckConstraint(
                condition=~Q(cert_fingerprint=""), name="ir_hs_cert_nonempty",
            ),
            version_gte0("ir_hs_version_gte0"),
        ]


class HL7Inbox(VersionedEntity):
    sender = models.ForeignKey(
        HL7Sender, on_delete=models.PROTECT, related_name="inboxes",
    )
    tenant_id = models.CharField(max_length=64, default="default", db_index=True)
    message_type = models.CharField(max_length=16)
    trigger_event = models.CharField(max_length=16, blank=True, default="")
    message_version = models.CharField(max_length=16, default="2.5.1")
    message_control_id = models.CharField(max_length=128)
    dedupe_key = models.CharField(max_length=64, unique=True)
    raw_sha256 = models.CharField(max_length=64)
    raw_payload = models.BinaryField()
    encoding = models.CharField(max_length=32, default="UTF-8")
    status = models.CharField(max_length=16, default="RECEIVED")
    business_key = models.CharField(max_length=128, blank=True, default="")
    ack_code = models.CharField(max_length=8, null=True, blank=True)
    ack_text = models.TextField(blank=True, default="")
    quarantine_reason = models.TextField(null=True, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    received_at = models.DateTimeField()
    processed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "ir_hl7inbox"
        constraints = [
            models.UniqueConstraint(
                fields=["sender", "message_control_id", "message_type", "trigger_event"],
                name="ir_hi_sender_ctrl_type_trig_uniq",
            ),
            models.CheckConstraint(
                condition=Q(message_version="2.5.1"), name="ir_hi_version_251",
            ),
            states("status", HL7_STATUSES, "ir_hi_status"),
            models.CheckConstraint(
                condition=Q(ack_code__isnull=True) | Q(ack_code__in=("AA", "AE", "AR")),
                name="ir_hi_ack_code",
            ),
            models.CheckConstraint(
                condition=~Q(status="QUARANTINED") |
                (Q(quarantine_reason__isnull=False) & ~Q(quarantine_reason="")),
                name="ir_hi_quarantine_reason",
            ),
            version_gte0("ir_hi_version_gte0"),
            models.CheckConstraint(
                condition=Q(raw_sha256__regex=r"^[0-9a-f]{64}$"),
                name="ir_hi_raw_sha_len64",
            ),
            models.CheckConstraint(
                condition=Q(dedupe_key__regex=r"^[0-9a-f]{64}$"),
                name="ir_hi_dedupe_len64",
            ),
        ]
        indexes = [models.Index(fields=["status", "next_attempt_at"])]


class HL7ParseResult(models.Model):
    inbox = models.OneToOneField(
        HL7Inbox, on_delete=models.PROTECT, primary_key=True,
        related_name="parse_result",
    )
    segments = models.JSONField(default=list)
    parsed_message = models.JSONField(default=dict)
    warnings = models.JSONField(default=list)
    parser_version = models.CharField(max_length=32, default="hl7v251-1")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "ir_hl7parseresult"


class HL7Mapping(VersionedEntity):
    inbox = models.ForeignKey(
        HL7Inbox, on_delete=models.PROTECT, related_name="mappings",
    )
    resource_type = models.CharField(max_length=24)
    target_id = models.UUIDField(null=True, blank=True)
    target_module = models.CharField(max_length=64, blank=True, default="")
    command_id = models.CharField(max_length=128, blank=True, default="")
    idempotency_key = models.CharField(max_length=128, unique=True)
    request_digest = models.CharField(max_length=64)
    outcome = models.CharField(max_length=16)
    reason_code = models.CharField(max_length=64, blank=True, default="")
    business_key = models.CharField(max_length=128, default="")

    class Meta:
        db_table = "ir_hl7mapping"
        constraints = [
            models.UniqueConstraint(
                fields=["inbox", "resource_type", "business_key"],
                name="ir_hm_inbox_type_bkey_uniq",
            ),
            states("resource_type", HL7_MAPPING_TYPES, "ir_hm_resource_type"),
            states("outcome", HL7_MAPPING_OUTCOMES, "ir_hm_outcome"),
            version_gte0("ir_hm_version_gte0"),
        ]


class HL7AckLog(Entity):
    inbox = models.ForeignKey(
        HL7Inbox, on_delete=models.PROTECT, related_name="ack_logs",
    )
    ack_code = models.CharField(max_length=8)
    ack_control_id = models.CharField(max_length=128)
    sender_id = models.UUIDField()
    sent_at = models.DateTimeField()
    response_digest = models.CharField(max_length=64)

    class Meta:
        db_table = "ir_hl7acklog"
        constraints = [
            models.UniqueConstraint(
                fields=["inbox", "ack_control_id"], name="ir_hal_inbox_ackctrl_uniq",
            ),
            states("ack_code", ("AA", "AE", "AR"), "ir_hal_ack_code"),
            models.CheckConstraint(
                condition=Q(response_digest__regex=r"^[0-9a-f]{64}$"),
                name="ir_hal_digest_len64",
            ),
        ]
