"""身份与授权相关模型（模块 01 内核）。"""

from __future__ import annotations

import uuid

from django.contrib.auth.models import AbstractUser
from django.db import models

from dawn_his.exceptions import DomainError

ROLE_CHOICES = (
    ("sys_admin", "系统管理员"),
    ("sec_auditor", "安全审计员"),
    ("front_desk", "前台收费"),
    ("outpatient_doc", "门诊医生"),
    ("inpatient_doc", "住院医生"),
    ("nurse", "护士"),
    ("pharmacist", "药师"),
    ("technician", "医技"),
    ("ops_director", "运营总监"),
    ("researcher", "科研人员"),
)
ROLE_CODES = tuple(code for code, _label in ROLE_CHOICES)
LICENSE_ROLES = ("outpatient_doc", "inpatient_doc", "nurse", "pharmacist")


class Department(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code = models.CharField(max_length=64, unique=True)
    name = models.CharField(max_length=128)
    dept_type = models.CharField(max_length=64, default="clinical")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "kernel_department"
        ordering = ["code"]

    def __str__(self) -> str:
        return f"{self.code}:{self.name}"


class StaffUser(AbstractUser):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    staff_no = models.CharField(max_length=64, unique=True)
    role = models.CharField(max_length=32, choices=ROLE_CHOICES)
    display_name = models.CharField(max_length=128, blank=True, default="")
    department = models.ForeignKey(
        Department,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="staff_users",
    )
    license_no = models.CharField(max_length=64, blank=True, default="")
    assigned_store_codes = models.JSONField(default=list, blank=True)
    is_demo_account = models.BooleanField(default=False)
    legal_hold = models.BooleanField(default=False)
    token_version = models.BigIntegerField(default=0)
    version = models.BigIntegerField(default=0)
    must_change_password = models.BooleanField(default=False)

    class Meta:
        db_table = "kernel_staff_user"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(role__in=ROLE_CODES),
                name="kernel_staff_role_valid",
            ),
            models.CheckConstraint(
                condition=~models.Q(role__in=LICENSE_ROLES)
                | (~models.Q(license_no__isnull=True) & ~models.Q(license_no="")),
                name="kernel_staff_license_required",
            ),
            models.CheckConstraint(
                condition=models.Q(token_version__gte=0) & models.Q(version__gte=0),
                name="kernel_staff_version_nonneg",
            ),
        ]

    def clean(self) -> None:
        super().clean()
        if self.role in LICENSE_ROLES and not str(self.license_no or "").strip():
            raise DomainError(
                "LICENSE_REQUIRED", "医护药角色必须配置执业资格证号", 403
            )

    def save(self, *args, **kwargs):
        self.clean()
        return super().save(*args, **kwargs)

    def bump_token_version(self) -> None:
        self.token_version = int(self.token_version or 0) + 1
        self.version = int(self.version or 0) + 1

    def __str__(self) -> str:
        return f"{self.username}({self.role})"
