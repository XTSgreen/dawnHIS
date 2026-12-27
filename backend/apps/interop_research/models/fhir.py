"""FHIR 客户端、操作审计日志与写映射模型。"""

from __future__ import annotations

from django.db import models
from django.utils import timezone
from django.db.models import Q

from .base import Entity, VersionedEntity, states, version_gte0


class FHIRClient(VersionedEntity):
    client_id = models.CharField(max_length=128, unique=True)
    tenant_id = models.CharField(max_length=64, default="default", db_index=True)
    display_name = models.CharField(max_length=200, blank=True, default="")
    auth_mode = models.CharField(max_length=16, default="MTLS")
    cert_fingerprint = models.CharField(max_length=256, unique=True, null=True, blank=True)
    smart_scopes = models.JSONField(default=list)
    enabled = models.BooleanField(default=True)
    purpose_default = models.CharField(max_length=64, default="CLINICAL")

    class Meta:
        db_table = "ir_fhirclient"
        constraints = [
            states("auth_mode", ("MTLS", "OAUTH2_SMART"), "ir_fc_auth_mode"),
            models.CheckConstraint(
                condition=~Q(auth_mode="MTLS") | (
                    Q(cert_fingerprint__isnull=False) & ~Q(cert_fingerprint="")
                ),
                name="ir_fc_mtls_cert_required",
            ),
            version_gte0("ir_fc_version_gte0"),
        ]


class FHIROperationLog(Entity):
    request_id = models.CharField(max_length=128, unique=True)
    client = models.ForeignKey(
        FHIRClient, on_delete=models.PROTECT, related_name="operation_logs",
        null=True, blank=True,
    )
    tenant_id = models.CharField(max_length=64, default="default")
    principal_subject = models.CharField(max_length=128)
    resource_type = models.CharField(max_length=64)
    resource_id = models.UUIDField(null=True, blank=True)
    operation = models.CharField(max_length=16)
    query_digest = models.CharField(max_length=64)
    purpose = models.CharField(max_length=64, default="CLINICAL")
    decision = models.CharField(max_length=16)
    reason_codes = models.JSONField(default=list)
    object_refs_digest = models.CharField(max_length=64)
    page_no = models.PositiveIntegerField(default=0)
    latency_ms = models.PositiveIntegerField(default=0)
    occurred_at = models.DateTimeField()

    class Meta:
        db_table = "ir_fhiroperationlog"
        constraints = [
            states(
                "operation",
                ("READ", "SEARCH", "EVERYTHING", "INCLUDE", "WRITE"),
                "ir_fol_operation",
            ),
            states("decision", ("ALLOW", "DENY", "FILTERED"), "ir_fol_decision"),
            models.CheckConstraint(
                condition=Q(query_digest__regex=r"^[0-9a-f]{64}$"),
                name="ir_fol_query_len64",
            ),
            models.CheckConstraint(
                condition=Q(object_refs_digest__regex=r"^[0-9a-f]{64}$"),
                name="ir_fol_refs_len64",
            ),
        ]
        indexes = [models.Index(fields=["client", "occurred_at"])]


class FHIRWriteMapping(VersionedEntity):
    request_id = models.CharField(max_length=128)
    client = models.ForeignKey(
        FHIRClient, on_delete=models.PROTECT, related_name="write_mappings",
        null=True, blank=True,
    )
    resource_type = models.CharField(max_length=64)
    target_module = models.CharField(max_length=64)
    target_command_id = models.CharField(max_length=128, blank=True, default="")
    idempotency_key = models.CharField(max_length=128, unique=True)
    request_digest = models.CharField(max_length=64)
    status = models.CharField(max_length=16, default="ACCEPTED")

    class Meta:
        db_table = "ir_fhirwritemapping"
        constraints = [
            states("status", ("ACCEPTED", "APPLIED", "REJECTED"), "ir_fwm_status"),
            version_gte0("ir_fwm_version_gte0"),
        ]
