"""收费目录项：目录计价唯一权威事实源。"""

from __future__ import annotations

from decimal import Decimal

from django.db import models

from .base import Versioned, nonneg, states, version_gte0

CHARGE_KINDS = ("DRUG", "SERVICE", "MATERIAL", "BED", "REGISTRATION", "ADJUST")


class FeeCatalogItem(Versioned):
    code = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=128, blank=True, default="")
    charge_kind = models.CharField(max_length=16, default="SERVICE")
    unit = models.CharField(max_length=16, blank=True, default="")
    unit_price = models.DecimalField(max_digits=18, decimal_places=2, default=Decimal("0.00"))
    is_active = models.BooleanField(default=True)
    effective_from = models.DateTimeField(null=True, blank=True)
    effective_to = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "billing_feecatalogitem"
        constraints = [
            nonneg("unit_price", "billing_catalog_price_gte0"),
            states("charge_kind", CHARGE_KINDS, "billing_catalog_kind_valid"),
            version_gte0("billing_catalog_version_gte0"),
            models.CheckConstraint(
                condition=models.Q(effective_to__isnull=True)
                | models.Q(effective_from__isnull=True)
                | models.Q(effective_to__gt=models.F("effective_from")),
                name="billing_catalog_effective_range",
            ),
        ]
        indexes = [models.Index(fields=["is_active", "code"])]
