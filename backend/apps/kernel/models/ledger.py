"""事件流、双时态、审计链、破窗与幂等模型（模块 01 内核）。"""

from __future__ import annotations

import uuid

from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from dawn_his.exceptions import DomainError


class ImmutableQuerySet(models.QuerySet):
    """禁止通过 QuerySet 批量更新、删除或 upsert 覆写不可变事实行。"""

    def update(self, **kwargs):
        raise DomainError("IMMUTABLE_ROW", "事实表禁止更新", 409)

    def delete(self):
        raise DomainError("IMMUTABLE_ROW", "事实表禁止删除", 409)

    def bulk_update(self, objs, fields, *args, **kwargs):
        raise DomainError("IMMUTABLE_ROW", "事实表禁止批量更新", 409)

    def bulk_create(
        self,
        objs,
        batch_size=None,
        ignore_conflicts=False,
        update_conflicts=False,
        update_fields=None,
        unique_fields=None,
    ):
        if update_conflicts:
            raise DomainError(
                "immutable_table_mutation_forbidden",
                "事实表禁止 upsert 覆写",
                403,
            )
        return super().bulk_create(
            objs,
            batch_size=batch_size,
            ignore_conflicts=ignore_conflicts,
            update_conflicts=False,
            update_fields=None,
            unique_fields=None,
        )


class ImmutableManager(models.Manager.from_queryset(ImmutableQuerySet)):
    pass


class StreamHead(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    stream_type = models.CharField(max_length=64)
    stream_id = models.CharField(max_length=128)
    last_seq = models.BigIntegerField(default=0)
    version = models.BigIntegerField(default=0)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "kernel_stream_head"
        constraints = [
            models.UniqueConstraint(
                fields=["stream_type", "stream_id"],
                name="kernel_stream_head_type_stream_uniq",
            ),
            models.CheckConstraint(
                condition=models.Q(last_seq__gte=0), name="kernel_stream_last_seq_gte0"
            ),
            models.CheckConstraint(
                condition=models.Q(version__gte=0), name="kernel_stream_version_gte0"
            ),
        ]


class EventLog(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    stream_type = models.CharField(max_length=64)
    stream_id = models.CharField(max_length=128)
    seq = models.BigIntegerField()
    event_type = models.CharField(max_length=128)
    valid_at = models.DateTimeField()
    recorded_at = models.DateTimeField(default=timezone.now)
    actor_id = models.CharField(max_length=64, blank=True, default="")
    idempotency_key = models.CharField(max_length=128, blank=True, default="")
    payload_json = models.JSONField(default=dict)

    objects = ImmutableManager()

    class Meta:
        db_table = "kernel_event_log"
        constraints = [
            models.UniqueConstraint(
                fields=["stream_type", "stream_id", "seq"],
                name="kernel_event_log_stream_seq_uniq",
            ),
            models.CheckConstraint(
                condition=models.Q(seq__gt=0), name="kernel_event_seq_gt0"
            ),
        ]
        indexes = [
            models.Index(fields=["stream_type", "recorded_at"]),
            models.Index(fields=["stream_id", "seq"]),
        ]

    @property
    def event_id(self):
        return self.id

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise DomainError("IMMUTABLE_ROW", "EventLog 仅可追加，禁止更新", 409)
        if not isinstance(self.payload_json, dict):
            raise DomainError("EVENT_SCHEMA_INVALID", "payload 必须为 object", 422)
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise DomainError("IMMUTABLE_ROW", "EventLog 仅可追加，禁止删除", 409)


class StateBT(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    entity_type = models.CharField(max_length=64)
    entity_id = models.CharField(max_length=128)
    valid_from = models.DateTimeField()
    valid_to = models.DateTimeField(null=True, blank=True)
    tx_from = models.DateTimeField()
    tx_to = models.DateTimeField(null=True, blank=True)
    state_json = models.JSONField(default=dict)

    class Meta:
        db_table = "kernel_state_bt"
        indexes = [
            models.Index(
                fields=["entity_type", "entity_id", "valid_from", "tx_from"],
                name="kernel_state_bt_lookup",
            )
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(valid_to__isnull=True)
                | Q(valid_to__gt=F("valid_from")),
                name="kernel_state_bt_valid_range",
            ),
            models.CheckConstraint(
                condition=Q(tx_to__isnull=True) | Q(tx_to__gt=F("tx_from")),
                name="kernel_state_bt_tx_range",
            ),
        ]


class OutboxEvent(models.Model):
    STATUS_PENDING = "PENDING"
    STATUS_PROCESSING = "PROCESSING"
    STATUS_PUBLISHED = "PUBLISHED"
    STATUS_DEAD = "DEAD"
    STATUS_CHOICES = (
        (STATUS_PENDING, "待投递"),
        (STATUS_PROCESSING, "处理中"),
        (STATUS_PUBLISHED, "已发布"),
        (STATUS_DEAD, "死信"),
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    topic = models.CharField(max_length=128)
    aggregate_type = models.CharField(max_length=64)
    aggregate_id = models.CharField(max_length=128)
    payload_json = models.JSONField(default=dict)
    status = models.CharField(
        max_length=16, choices=STATUS_CHOICES, default=STATUS_PENDING
    )
    retry_count = models.IntegerField(default=0)
    available_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "kernel_outbox_event"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(status__in=["PENDING", "PROCESSING", "PUBLISHED", "DEAD"]),
                name="kernel_outbox_status_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(retry_count__gte=0),
                name="kernel_outbox_retry_gte0",
            ),
        ]
        indexes = [models.Index(fields=["status", "available_at"])]


class AuditLog(models.Model):
    id = models.BigAutoField(primary_key=True)
    chain_id = models.CharField(max_length=64, default="DEFAULT")
    seq = models.BigIntegerField()
    prev_hash = models.CharField(max_length=64)
    entry_hash = models.CharField(max_length=64)
    actor_id = models.CharField(max_length=64, blank=True, default="")
    actor_name = models.CharField(max_length=128, blank=True, default="")
    actor_role = models.CharField(max_length=32, blank=True, default="")
    action = models.CharField(max_length=128)
    resource_type = models.CharField(max_length=64, blank=True, default="")
    resource_id = models.CharField(max_length=128, blank=True, default="")
    result = models.CharField(max_length=32, default="SUCCESS")
    purpose_of_use = models.CharField(max_length=128, blank=True, default="")
    break_glass = models.BooleanField(default=False)
    break_glass_reason = models.TextField(blank=True, default="")
    ip_address = models.CharField(max_length=64, blank=True, default="")
    detail_json = models.JSONField(default=dict)
    created_at = models.DateTimeField(default=timezone.now)

    objects = ImmutableManager()

    class Meta:
        db_table = "kernel_audit_log"
        constraints = [
            models.UniqueConstraint(
                fields=["chain_id", "seq"], name="kernel_audit_chain_seq_uniq"
            ),
            models.CheckConstraint(
                condition=models.Q(seq__gte=1), name="kernel_audit_seq_gte1"
            ),
            models.CheckConstraint(
                condition=~models.Q(action=""),
                name="kernel_audit_action_nonempty",
            ),
            models.CheckConstraint(
                condition=models.Q(prev_hash="GENESIS")
                | models.Q(prev_hash__regex=r"^[0-9a-f]{64}$"),
                name="kernel_audit_prev_hash_format",
            ),
            models.CheckConstraint(
                condition=models.Q(entry_hash__regex=r"^[0-9a-f]{64}$"),
                name="kernel_audit_entry_hash_format",
            ),
            models.CheckConstraint(
                condition=~models.Q(break_glass=True)
                | ~models.Q(break_glass_reason=""),
                name="kernel_audit_break_glass_reason_required",
            ),
        ]
        indexes = [
            models.Index(fields=["resource_type", "resource_id", "created_at"]),
            models.Index(fields=["actor_id", "created_at"]),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise DomainError("IMMUTABLE_ROW", "AuditLog 仅可追加，禁止更新", 409)
        if not isinstance(self.detail_json, dict):
            raise DomainError("AUDIT_WRITE_FAILED", "detail 必须为 JSON object", 500)
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise DomainError("IMMUTABLE_ROW", "AuditLog 仅可追加，禁止删除", 409)


class BreakGlassGrant(models.Model):
    STATUS_ACTIVE = "ACTIVE"
    STATUS_EXPIRED = "EXPIRED"
    STATUS_REVOKED = "REVOKED"
    STATUS_CHOICES = (
        (STATUS_ACTIVE, "生效中"),
        (STATUS_EXPIRED, "已过期"),
        (STATUS_REVOKED, "已吊销"),
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    grant_no = models.CharField(max_length=64, unique=True)
    actor = models.ForeignKey(
        "kernel.StaffUser",
        on_delete=models.PROTECT,
        related_name="break_glass_grants",
    )
    patient_ref = models.CharField(max_length=128)
    reason = models.TextField()
    scope = models.CharField(max_length=16, default="READ_ONLY")
    status = models.CharField(
        max_length=16, choices=STATUS_CHOICES, default=STATUS_ACTIVE
    )
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoke_reason = models.TextField(blank=True, default="")
    audit_seq = models.BigIntegerField(null=True, blank=True)
    idempotency_key = models.CharField(max_length=128, blank=True, default="")
    version = models.BigIntegerField(default=0)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "kernel_break_glass_grant"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(scope="READ_ONLY"),
                name="kernel_bg_scope_read_only",
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=["ACTIVE", "EXPIRED", "REVOKED"]),
                name="kernel_bg_status_valid",
            ),
            models.CheckConstraint(
                condition=models.Q(version__gte=0), name="kernel_bg_version_gte0"
            ),
        ]
        indexes = [models.Index(fields=["patient_ref", "status", "expires_at"])]


class CommandReceipt(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    idempotency_key = models.CharField(max_length=128, unique=True)
    scope = models.CharField(max_length=64, blank=True, default="")
    request_hash = models.CharField(max_length=64)
    resource_type = models.CharField(max_length=64, blank=True, default="")
    resource_id = models.CharField(max_length=128, blank=True, default="")
    response_json = models.JSONField(default=dict)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "kernel_command_receipt"
