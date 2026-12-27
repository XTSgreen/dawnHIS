"""科研队列、版本、预览、导出申请/审批/令牌/产物模型。"""

from __future__ import annotations

import uuid

from django.db import models
from django.utils import timezone
from django.db.models import Q

from .base import Entity, VersionedEntity, states, version_gte0

COHORT_STATUSES = ("DRAFT", "ACTIVE", "ARCHIVED")
EXPORT_STATUSES = (
    "REQUESTED", "FIRST_APPROVED", "APPROVED", "REJECTED", "CANCELED",
    "EXECUTING", "READY", "EXPIRED", "PURGED", "FAILED",
)


class ResearchCohort(VersionedEntity):
    tenant_id = models.CharField(max_length=64, default="default", db_index=True)
    name = models.CharField(max_length=200)
    owner_id = models.CharField(max_length=64, db_index=True)
    purpose = models.CharField(max_length=128, blank=True, default="")
    data_scope = models.JSONField(default=dict)
    status = models.CharField(max_length=16, default="DRAFT")

    class Meta:
        db_table = "ir_researchcohort"
        constraints = [
            states("status", COHORT_STATUSES, "ir_cohort_status"),
            version_gte0("ir_cohort_version_gte0"),
        ]
        indexes = [models.Index(fields=["tenant_id", "owner_id", "status"])]


class CohortVersion(Entity):
    cohort = models.ForeignKey(
        ResearchCohort, on_delete=models.PROTECT, related_name="versions",
    )
    version_no = models.PositiveIntegerField()
    criteria = models.JSONField(default=dict)
    criteria_schema_version = models.PositiveIntegerField(default=1)
    source_text_digest = models.CharField(max_length=64)
    created_by = models.CharField(max_length=64)
    active = models.BooleanField(default=False)

    class Meta:
        db_table = "ir_cohortversion"
        constraints = [
            models.UniqueConstraint(
                fields=["cohort", "version_no"], name="ir_cv_cohort_ver_uniq",
            ),
            models.UniqueConstraint(
                fields=["cohort"], condition=Q(active=True), name="ir_cv_active_uniq",
            ),
            models.CheckConstraint(
                condition=Q(version_no__gt=0), name="ir_cv_version_gt0",
            ),
            models.CheckConstraint(
                condition=Q(criteria_schema_version__gt=0), name="ir_cv_schema_gt0",
            ),
        ]


class CohortPreview(Entity):
    cohort_version = models.ForeignKey(
        CohortVersion, on_delete=models.PROTECT, related_name="previews",
    )
    requested_by = models.CharField(max_length=64)
    policy_version = models.CharField(max_length=64)
    groups = models.JSONField(default=list)
    suppressed_cells = models.PositiveIntegerField(default=0)
    computed_at = models.DateTimeField()
    expires_at = models.DateTimeField()

    class Meta:
        db_table = "ir_cohortpreview"
        constraints = [
            models.CheckConstraint(
                condition=Q(suppressed_cells__gte=0), name="ir_preview_suppressed_gte0",
            ),
        ]


class ExportRequest(VersionedEntity):
    tenant_id = models.CharField(max_length=64, default="default", db_index=True)
    cohort = models.ForeignKey(
        ResearchCohort, on_delete=models.PROTECT, related_name="export_requests",
    )
    cohort_version = models.ForeignKey(
        CohortVersion, on_delete=models.PROTECT, related_name="export_requests",
    )
    applicant_id = models.CharField(max_length=64, db_index=True)
    purpose = models.CharField(max_length=200)
    legal_basis = models.CharField(max_length=200)
    fields = models.JSONField(default=list)
    format = models.CharField(max_length=8, default="CSV")
    deident_policy_version = models.CharField(max_length=64)
    status = models.CharField(max_length=24, default="REQUESTED")
    idempotency_key = models.CharField(max_length=128)
    request_digest = models.CharField(max_length=64)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "ir_exportrequest"
        constraints = [
            models.UniqueConstraint(
                fields=["tenant_id", "idempotency_key"], name="ir_er_tenant_idem_uniq",
            ),
            states("format", ("CSV", "JSON"), "ir_er_format"),
            states("status", EXPORT_STATUSES, "ir_er_status"),
            version_gte0("ir_er_version_gte0"),
            models.CheckConstraint(
                condition=Q(request_digest__regex=r"^[0-9a-f]{64}$"),
                name="ir_er_digest_len64",
            ),
        ]
        indexes = [
            models.Index(fields=["tenant_id", "status", "created_at"]),
            models.Index(fields=["cohort_version", "applicant_id"]),
        ]


class ExportApproval(Entity):
    export = models.ForeignKey(
        ExportRequest, on_delete=models.PROTECT, related_name="approvals",
    )
    approver_id = models.CharField(max_length=64)
    approval_seq = models.PositiveSmallIntegerField()
    decision = models.CharField(max_length=16)
    approver_role = models.CharField(max_length=64)
    reauth_at = models.DateTimeField()
    reason = models.TextField(blank=True, default="")

    class Meta:
        db_table = "ir_exportapproval"
        constraints = [
            models.UniqueConstraint(
                fields=["export", "approver_id"], name="ir_ea_export_approver_uniq",
            ),
            models.UniqueConstraint(
                fields=["export", "approval_seq"], name="ir_ea_export_seq_uniq",
            ),
            states("approval_seq", (1, 2), "ir_ea_seq"),
            states("decision", ("APPROVE", "REJECT"), "ir_ea_decision"),
        ]


class ExportToken(Entity):
    export = models.OneToOneField(
        ExportRequest, on_delete=models.PROTECT, related_name="token",
    )
    token_hash = models.CharField(max_length=64, unique=True)
    fields_digest = models.CharField(max_length=64)
    policy_version = models.CharField(max_length=128)
    nonce = models.UUIDField(unique=True, default=uuid.uuid4)
    expires_at = models.DateTimeField()
    consumed_at = models.DateTimeField(null=True, blank=True)
    consumed_by = models.CharField(max_length=64, blank=True, default="")
    version = models.PositiveBigIntegerField(default=0)

    class Meta:
        db_table = "ir_exporttoken"
        constraints = [
            version_gte0("ir_et_version_gte0"),
            models.CheckConstraint(
                condition=Q(token_hash__regex=r"^[0-9a-f]{64}$"),
                name="ir_et_hash_len64",
            ),
        ]


class ExportArtifact(VersionedEntity):
    export = models.OneToOneField(
        ExportRequest, on_delete=models.PROTECT, related_name="artifact",
    )
    storage_ref = models.TextField(null=True, blank=True)
    sha256 = models.CharField(max_length=64)
    row_count = models.PositiveIntegerField(default=0)
    suppressed_cells = models.PositiveIntegerField(default=0)
    policy_version = models.CharField(max_length=128)
    expires_at = models.DateTimeField()
    purged_at = models.DateTimeField(null=True, blank=True)


    class Meta:
        db_table = "ir_exportartifact"
        constraints = [
            models.CheckConstraint(
                condition=Q(row_count__gte=0), name="ir_ea_artifact_rows_gte0",
            ),
            models.CheckConstraint(
                condition=Q(suppressed_cells__gte=0), name="ir_ea_artifact_supp_gte0",
            ),
            models.CheckConstraint(
                condition=(Q(purged_at__isnull=True, storage_ref__isnull=False) |
                           Q(purged_at__isnull=False, storage_ref__isnull=True)),
                name="ir_artifact_purge_consistency",
            ),
            version_gte0("ir_artifact_version_gte0"),
        ]
