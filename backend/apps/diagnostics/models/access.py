"""统一临床对象访问策略与 FHIR 资源映射模型。"""

from __future__ import annotations

from django.db import models
from django.db.models import Q

from .base import Versioned, version_gte0


class AccessPolicy(Versioned):
    role_code = models.CharField(max_length=32)
    resource_type = models.CharField(max_length=64)
    action = models.CharField(max_length=32)
    scope_rule = models.JSONField(default=dict)
    field_mask = models.JSONField(default=dict)
    effective_from = models.DateTimeField()
    effective_to = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=16, default="ACTIVE")

    class Meta:
        db_table = "diagnostics_accesspolicy"
        constraints = [
            models.UniqueConstraint(
                fields=["role_code", "resource_type", "action", "version"],
                name="diag_access_policy_role_res_act_ver_uniq",
            ),
            models.CheckConstraint(
                condition=Q(status__in=("ACTIVE", "RETIRED")),
                name="diag_access_policy_status",
            ),
            models.CheckConstraint(
                condition=Q(effective_to__isnull=True) | Q(effective_to__gt=models.F("effective_from")),
                name="diag_access_policy_window",
            ),
            version_gte0("diag_access_policy_version_gte0"),
        ]
        indexes = [
            models.Index(fields=["role_code", "resource_type", "action", "status"]),
        ]


class FhirResourceMap(Versioned):
    resource_type = models.CharField(max_length=64)
    resource_id = models.CharField(max_length=128)
    local_type = models.CharField(max_length=64)
    local_id = models.UUIDField(db_index=True)
    patient_id = models.UUIDField(db_index=True)
    encounter_id = models.UUIDField(db_index=True)
    tenant_id = models.CharField(max_length=64, default="default")

    class Meta:
        db_table = "diagnostics_fhirresourcemap"
        constraints = [
            models.UniqueConstraint(
                fields=["resource_type", "resource_id"],
                name="diag_fhir_map_res_uniq",
            ),
            version_gte0("diag_fhir_map_version_gte0"),
        ]
        indexes = [models.Index(fields=["patient_id", "encounter_id"])]
