from uuid import uuid4

from django.db import models
from django.utils import timezone


class Entity(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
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


class CommandReceipt(models.Model):
    key = models.CharField(primary_key=True, max_length=64)
    request_hash = models.CharField(max_length=64)
    result = models.JSONField(default=dict)
