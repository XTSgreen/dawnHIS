"""AI 原生插槽与数字孪生模型公共基类与约束工具。"""

from __future__ import annotations

import uuid

from django.db import models
from django.utils import timezone


class Entity(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(default=timezone.now, editable=False)

    class Meta:
        abstract = True


class Versioned(Entity):
    version = models.PositiveBigIntegerField(default=0)

    class Meta:
        abstract = True


def states(field: str, values, name: str):
    return models.CheckConstraint(
        condition=models.Q(**{f"{field}__in": list(values)}), name=name
    )


def nonneg(field: str, name: str):
    return models.CheckConstraint(condition=models.Q(**{f"{field}__gte": 0}), name=name)
