"""模块 05 模型公共基类与约束工具。"""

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
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        abstract = True


def states(field, values, name):
    return models.CheckConstraint(condition=models.Q(**{f"{field}__in": values}), name=name)
