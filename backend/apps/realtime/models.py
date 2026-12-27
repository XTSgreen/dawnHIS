"""模块 02 模型层：终端台账、工作站会话、实时事件、公共看板投影、送达回执。"""

from __future__ import annotations

import uuid

from django.db import models
from django.db.models import Q
from django.utils import timezone

from apps.realtime.sanitizer import PUBLIC_STATUSES, clean_board_fields
from dawn_his.exceptions import DomainError

TERMINAL_TYPES = (
    "KIOSK",
    "QUEUE_SCREEN",
    "PHARMACY_SCREEN",
    "OPD_DOC",
    "IPD_DOC",
    "NURSE_STATION",
    "PHARMACY",
    "LIS_TECH",
    "PACS_TECH",
    "CASHIER",
    "OPS_DIRECTOR",
    "ADMIN",
)
TERMINAL_TYPE_CHOICES = tuple((value, value) for value in TERMINAL_TYPES)
PUBLIC_TERMINAL_TYPES = frozenset({"KIOSK", "QUEUE_SCREEN", "PHARMACY_SCREEN"})


class _MappingAccessMixin:
    """让模型实例同时支持属性与只读下标访问，便于服务/门面消费者使用。"""

    def __getitem__(self, key):
        try:
            return getattr(self, key)
        except AttributeError as exc:
            raise KeyError(key) from exc

    def get(self, key, default=None):
        return getattr(self, key, default)


class WorkstationTerminal(_MappingAccessMixin, models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    terminal_code = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=128)
    terminal_type = models.CharField(
        max_length=32, choices=TERMINAL_TYPE_CHOICES, db_index=True
    )
    department_code = models.CharField(max_length=64, blank=True, default="")
    is_public = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True, db_index=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "realtime_workstation_terminal"
        ordering = ["terminal_code"]
        constraints = [
            models.CheckConstraint(
                condition=Q(terminal_type__in=list(TERMINAL_TYPES)),
                name="realtime_terminal_type_valid",
            ),
        ]
        indexes = [
            models.Index(fields=["terminal_type", "is_active"]),
            models.Index(fields=["is_active", "last_seen_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.terminal_code}({self.terminal_type})"


class WorkstationSession(_MappingAccessMixin, models.Model):
    """会话票据仅保存 SHA-256 哈希（字段名 session_token），绝不保存明文。"""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session_token = models.CharField(max_length=64, unique=True)
    terminal = models.ForeignKey(
        WorkstationTerminal,
        on_delete=models.PROTECT,
        related_name="sessions",
    )
    staff_id = models.UUIDField(null=True, blank=True, db_index=True)
    staff_role = models.CharField(max_length=32, blank=True, default="")
    department_id = models.UUIDField(null=True, blank=True)
    department_code = models.CharField(max_length=64, blank=True, default="")
    token_version = models.PositiveIntegerField(default=0)
    expires_at = models.DateTimeField(db_index=True)
    last_heartbeat_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_reason = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "realtime_workstation_session"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["terminal"], condition=Q(revoked_at__isnull=True),
                name="uniq_active_session_per_terminal",
            ),
        ]
        indexes = [
            models.Index(fields=["staff_id", "expires_at"]),
            models.Index(fields=["terminal", "revoked_at"]),
        ]

    @property
    def sse_ticket_hash(self) -> str:
        return self.session_token

    @property
    def active_role(self) -> str:
        return self.staff_role

    def __str__(self) -> str:
        return f"session:{self.id}"


class RealtimeEvent(_MappingAccessMixin, models.Model):
    seq = models.BigAutoField(primary_key=True)
    event_type = models.CharField(max_length=128, db_index=True)
    source_event_id = models.UUIDField(unique=True, null=True, blank=True)
    target_terminal_types = models.JSONField(default=list, blank=True)
    target_roles = models.JSONField(default=list, blank=True)
    target_staff_ids = models.JSONField(default=list, blank=True)
    # NULL identifies historical events whose published department targets were discarded.
    target_departments = models.JSONField(default=list, blank=True, null=True)
    department_code = models.CharField(max_length=64, blank=True, default="")
    is_public_safe = models.BooleanField(default=False)
    safe_payload = models.JSONField(default=dict)
    priority = models.CharField(max_length=16, default="ROUTINE")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "realtime_event"
        ordering = ["seq"]
        indexes = [
            models.Index(fields=["event_type", "created_at"]),
            models.Index(fields=["is_public_safe", "seq"]),
        ]
        constraints = [
            models.CheckConstraint(
                condition=Q(priority__in=["STAT", "URGENT", "ROUTINE"]),
                name="realtime_event_priority_valid",
            ),
        ]

    def __str__(self) -> str:
        return f"event:{self.seq}:{self.event_type}"


class PublicBoardProjection(_MappingAccessMixin, models.Model):
    """严格白名单脱敏快照：不含任何手机号/证件/病历/诊断/药品列。"""

    id = models.BigAutoField(primary_key=True)
    board_type = models.CharField(max_length=16, db_index=True)
    business_date = models.DateField(db_index=True, default=timezone.localdate)
    item_key = models.CharField(max_length=128)
    department_code = models.CharField(max_length=64, blank=True, default="")
    display_seq = models.BigIntegerField(default=0)
    masked_name = models.CharField(max_length=64, blank=True, default="")
    ticket_no = models.CharField(max_length=32, blank=True, default="")
    room_or_window = models.CharField(max_length=64, blank=True, default="")
    status = models.CharField(max_length=32, default="WAITING")
    source_event_id = models.UUIDField(null=True, blank=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "realtime_public_board_projection"
        ordering = ["board_type", "display_seq", "id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(board_type__in=["QUEUE", "PHARMACY"]),
                name="realtime_public_board_type_valid",
            ),
            models.CheckConstraint(
                condition=Q(masked_name="") | Q(masked_name__contains="*"),
                name="realtime_public_board_masked_name",
            ),
            models.CheckConstraint(
                condition=Q(status__in=sorted(PUBLIC_STATUSES)),
                name="realtime_public_board_status_valid",
            ),
            models.UniqueConstraint(
                fields=["board_type", "business_date", "item_key"],
                name="realtime_public_board_item_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=["board_type", "business_date", "display_seq"]),
        ]

    def save(self, *args, **kwargs):
        cleaned = clean_board_fields(
            ticket_no=self.ticket_no, department_code=self.department_code,
            room_or_window=self.room_or_window, status=self.status, masked_name=self.masked_name,
        )
        for field, value in cleaned.items():
            setattr(self, field, value)
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"board:{self.board_type}:{self.item_key}"


def _immutable_receipt():
    return DomainError("IMMUTABLE_ROW", "送达回执为只追加记录", 409)


class ImmutableReceiptQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise _immutable_receipt()

    def delete(self):
        raise _immutable_receipt()

    def bulk_update(self, objs, fields, batch_size=None):
        raise _immutable_receipt()

    def bulk_create(self, objs, batch_size=None, ignore_conflicts=False,
                    update_conflicts=False, update_fields=None, unique_fields=None):
        if update_conflicts:
            raise _immutable_receipt()
        return super().bulk_create(objs, batch_size=batch_size, ignore_conflicts=ignore_conflicts)


class EventDeliveryReceipt(_MappingAccessMixin, models.Model):
    RECEIPT_DELIVERED = "DELIVERED"
    RECEIPT_ACKED = "ACKED"
    RECEIPT_TYPE_CHOICES = (
        (RECEIPT_DELIVERED, "已送达"),
        (RECEIPT_ACKED, "已确认"),
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    event = models.ForeignKey(
        RealtimeEvent,
        on_delete=models.PROTECT,
        related_name="receipts",
    )
    session = models.ForeignKey(
        WorkstationSession,
        on_delete=models.PROTECT,
        related_name="receipts",
    )
    terminal = models.ForeignKey(
        WorkstationTerminal,
        on_delete=models.PROTECT,
        related_name="receipts",
    )
    staff_id = models.UUIDField(db_index=True)
    receipt_type = models.CharField(max_length=16, choices=RECEIPT_TYPE_CHOICES)
    delivered_at = models.DateTimeField(null=True, blank=True)
    acked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    objects = ImmutableReceiptQuerySet.as_manager()

    class Meta:
        db_table = "realtime_event_delivery_receipt"
        base_manager_name = "objects"
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["event", "session", "receipt_type"],
                name="realtime_receipt_event_session_type_uniq",
            ),
            models.CheckConstraint(
                condition=Q(receipt_type__in=["DELIVERED", "ACKED"]),
                name="realtime_receipt_type_valid",
            ),
        ]
        indexes = [
            models.Index(fields=["event", "receipt_type"]),
            models.Index(fields=["staff_id", "receipt_type"]),
        ]

    def save(self, *, force_insert=False, force_update=False, using=None, update_fields=None):
        if not self._state.adding or force_update or update_fields is not None:
            raise _immutable_receipt()
        return super().save(force_insert=True, using=using)

    def delete(self, using=None, keep_parents=False):
        raise _immutable_receipt()

    def __str__(self) -> str:
        return f"receipt:{self.event_id}:{self.receipt_type}:{self.staff_id}"
