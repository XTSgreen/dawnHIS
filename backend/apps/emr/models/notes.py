"""病历、版本快照、签署、受控修订与归档模型。"""

from __future__ import annotations

from django.db import models
from django.db.models import F, Q
from django.utils import timezone

from dawn_his.exceptions import DomainError

from .base import Entity, Versioned, states

NOTE_STATUSES = ("DRAFT", "SIGNED", "AMENDED", "ARCHIVED")
VERSION_STATUSES = ("DRAFT", "SIGNED", "AMENDED", "ARCHIVED", "DISCARDED")
REVISION_AUTH_TYPES = ("AUTHOR", "ATTENDING", "CONSULT_GRANT", "QC_ORDER")
ARCHIVE_STATUSES = ("FROZEN", "UNFROZEN_TEMP", "RELEASED")
UNFREEZE_STATUSES = (
    "REQUESTED", "APPROVED", "ACTIVE", "EXPIRED", "REVOKED", "REJECTED", "CANCELLED",
)


class NoteTemplate(Versioned):
    code = models.CharField(max_length=64)

    def __init__(self, *args, **kwargs):
        if "schema_json" in kwargs and "schema_jsonb" not in kwargs:
            kwargs["schema_jsonb"] = kwargs.pop("schema_json")
        super().__init__(*args, **kwargs)

    @property
    def schema_json(self):
        return self.schema_jsonb

    @schema_json.setter
    def schema_json(self, value):
        self.schema_jsonb = value
    version = models.PositiveIntegerField(default=1)
    schema_jsonb = models.JSONField(default=dict)
    status = models.CharField(max_length=16, default="PUBLISHED")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["code", "version"], name="emr_tpl_code_version"),
            states("status", ("DRAFT", "PUBLISHED", "DEPRECATED", "RETIRED"), "emr_tpl_status"),
            models.CheckConstraint(condition=Q(version__gte=1), name="emr_tpl_version"),
        ]


class ClinicalNote(Versioned):
    encounter_id = models.UUIDField(db_index=True)
    patient_id = models.UUIDField()
    note_type = models.CharField(max_length=64)
    consult_id = models.UUIDField(null=True, blank=True)
    current_version_id = models.UUIDField(null=True, blank=True)
    status = models.CharField(max_length=16, default="DRAFT")
    created_by = models.UUIDField()

    class Meta:
        constraints = [
            states("status", NOTE_STATUSES, "emr_note_status"),
            models.UniqueConstraint(
                fields=["encounter_id", "note_type"],
                condition=~Q(status="ARCHIVED"),
                name="emr_note_active_uniq",
            ),
        ]


class ClinicalNoteVersion(Versioned):
    note = models.ForeignKey(ClinicalNote, on_delete=models.PROTECT, related_name="versions")
    version = models.PositiveIntegerField()
    content_jsonb = models.JSONField(default=dict)
    template_code = models.CharField(max_length=64, blank=True, default="")
    template_version = models.PositiveIntegerField(default=1)
    snapshot_hash = models.BinaryField(max_length=32, default=b"")
    status = models.CharField(max_length=16, default="DRAFT")
    is_current = models.BooleanField(default=False)
    author_id = models.UUIDField()
    signed_at = models.DateTimeField(null=True, blank=True)
    amends_version_id = models.UUIDField(null=True, blank=True)
    reason_code = models.CharField(max_length=64, blank=True, default="")
    reason_text = models.TextField(blank=True, default="")
    authorized_by = models.UUIDField(null=True, blank=True)
    frozen_at = models.DateTimeField(null=True, blank=True)

    def __init__(self, *args, **kwargs):
        if "content_json" in kwargs and "content_jsonb" not in kwargs:
            kwargs["content_jsonb"] = kwargs.pop("content_json")
        super().__init__(*args, **kwargs)

    @property
    def content_json(self):
        return self.content_jsonb

    @content_json.setter
    def content_json(self, value):
        self.content_jsonb = value

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["note", "version"], name="emr_note_version_uniq"),
            models.UniqueConstraint(
                fields=["note"], condition=Q(is_current=True), name="emr_note_single_current",
            ),
            models.CheckConstraint(condition=Q(version__gte=1), name="emr_note_version_gte1"),
            states("status", VERSION_STATUSES, "emr_note_version_status"),
        ]


class NoteSignature(Entity):
    version = models.ForeignKey(ClinicalNoteVersion, on_delete=models.PROTECT, related_name="signatures")
    signer_id = models.UUIDField()
    signer_role_snapshot = models.CharField(max_length=32, default="")
    auth_method = models.CharField(max_length=32, default="PASSWORD")
    signature_hash = models.CharField(max_length=64)
    signed_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["version", "signer_id"], name="emr_sig_version_signer_uniq"),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise DomainError("IMMUTABLE_ROW", "NoteSignature 仅可追加", 409)
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise DomainError("IMMUTABLE_ROW", "NoteSignature 不可删除", 409)


class NoteRevisionAuth(Entity):
    note = models.ForeignKey(ClinicalNote, on_delete=models.PROTECT, related_name="revision_auths")
    base_version = models.ForeignKey(
        ClinicalNoteVersion, on_delete=models.PROTECT, related_name="revision_auths",
    )
    auth_type = models.CharField(max_length=24)
    auth_ref_id = models.UUIDField(null=True, blank=True)
    granted_by = models.UUIDField(null=True, blank=True)
    expires_at = models.DateTimeField()
    status = models.CharField(max_length=16, default="ACTIVE")

    class Meta:
        constraints = [
            states("auth_type", REVISION_AUTH_TYPES, "emr_revauth_type"),
            states("status", ("ACTIVE", "EXPIRED", "REVOKED"), "emr_revauth_status"),
            models.CheckConstraint(condition=Q(expires_at__gt=F("created_at")), name="emr_revauth_expiry"),
            models.UniqueConstraint(
                fields=["auth_type", "auth_ref_id"],
                condition=Q(auth_ref_id__isnull=False),
                name="emr_revauth_ref_uniq",
            ),
        ]


class MedicalRecordArchive(Versioned):
    encounter_id = models.UUIDField(db_index=True)
    patient_id = models.UUIDField()
    status = models.CharField(max_length=16, default="FROZEN")
    freeze_reason = models.TextField(blank=True, default="")
    frozen_at = models.DateTimeField(default=None, null=True, blank=True)
    frozen_by = models.UUIDField(null=True, blank=True)
    legal_hold = models.BooleanField(default=False)

    class Meta:
        constraints = [
            states("status", ARCHIVE_STATUSES, "emr_archive_status"),
            models.UniqueConstraint(
                fields=["encounter_id"],
                condition=Q(status__in=("FROZEN", "UNFROZEN_TEMP")),
                name="emr_archive_active_uniq",
            ),
        ]


class ArchiveUnfreezeRequest(Versioned):
    archive = models.ForeignKey(
        MedicalRecordArchive, on_delete=models.PROTECT, related_name="unfreeze_requests",
    )

    def __init__(self, *args, **kwargs):
        if "scope_json" in kwargs and "scope_jsonb" not in kwargs:
            kwargs["scope_jsonb"] = kwargs.pop("scope_json")
        super().__init__(*args, **kwargs)

    @property
    def scope_json(self):
        return self.scope_jsonb

    @scope_json.setter
    def scope_json(self, value):
        self.scope_jsonb = value
    scope_jsonb = models.JSONField(default=dict)
    reason = models.TextField(blank=True, default="")
    requester_id = models.UUIDField()
    approver_id = models.UUIDField(null=True, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=16, default="REQUESTED")

    class Meta:
        constraints = [
            states("status", UNFREEZE_STATUSES, "emr_unfreeze_status"),
            models.CheckConstraint(
                condition=Q(approver_id__isnull=True) | ~Q(approver_id=F("requester_id")),
                name="emr_unfreeze_distinct",
            ),
            models.CheckConstraint(
                condition=Q(expires_at__isnull=True) | Q(expires_at__gt=F("created_at")),
                name="emr_unfreeze_window",
            ),
        ]


class LegalHold(Versioned):
    archive = models.ForeignKey(
        MedicalRecordArchive, null=True, blank=True, on_delete=models.PROTECT,
        related_name="legal_holds",
    )
    encounter_id = models.UUIDField(db_index=True)
    authority = models.CharField(max_length=128)
    reference_no = models.CharField(max_length=128, unique=True)
    start_at = models.DateTimeField(default=timezone.now)
    end_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=16, default="ACTIVE")
    released_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            states("status", ("ACTIVE", "RELEASED"), "emr_legalhold_status"),
        ]
