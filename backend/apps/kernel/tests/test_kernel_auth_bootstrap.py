"""认证、十角色权限与生产初始化/演示清理测试。"""

from __future__ import annotations

import json
from io import StringIO

import pytest
from django.core.management import call_command
from django.test import override_settings
from rest_framework.test import APIClient

from apps.kernel import facade
from apps.kernel.models import AuditLog, StaffUser
from apps.kernel.permissions import require_license, require_permission
from apps.kernel.services.bootstrap import (
    recheck_demo_cleanup,
    validate_strong_password,
)
from dawn_his.exceptions import DomainError

STRONG = "Prod#Admin2026x"
DEMO_PWD = "DawnHis@2026"


def make_user(username, role="sys_admin", *, password=STRONG, **extra):
    if role in {"outpatient_doc", "inpatient_doc", "nurse", "pharmacist"} and "license_no" not in extra:
        extra["license_no"] = "LIC-2026-0001"
    return StaffUser.objects.create_user(
        username=username,
        password=password,
        staff_no=f"EMP-{username}",
        role=role,
        display_name=extra.pop("display_name", username),
        **extra,
    )


@pytest.mark.django_db
def test_ten_roles_auth_permissions_and_api():
    roles = {
        "sys_admin": "ADMIN-01",
        "sec_auditor": "ADMIN-02",
        "front_desk": "CASH-01",
        "outpatient_doc": "OPD-01",
        "inpatient_doc": "IPD-01",
        "nurse": "NURSE-01",
        "pharmacist": "PHARM-01",
        "technician": "LIS-01",
        "ops_director": "OPS-01",
        "researcher": "RES-01",
    }
    users = {}
    homes = set()
    for role_id, terminal in roles.items():
        user = make_user(f"user_{role_id}", role_id)
        users[role_id] = user
        dto = facade.authenticate(username=user.username, password=STRONG)
        assert dto.role == role_id and dto.workstation["default_terminal_code"] == terminal
        assert dto.workstation["home_route"] not in homes
        homes.add(dto.workstation["home_route"])
        assert dto.workstation["menus"] and dto.workstation["permissions"]

    client = APIClient()
    nurse = users["nurse"]
    resp = client.post(
        "/api/v3/auth/login",
        {"username": nurse.username, "password": STRONG},
        format="json",
    )
    assert resp.status_code == 200 and resp.data["access_token"]
    token = resp.data["access_token"]
    resp = client.get("/api/v3/auth/me", HTTP_AUTHORIZATION=f"Bearer {token}")
    assert resp.status_code == 200 and resp.data["role"] == "nurse"
    resp = client.get(
        "/api/v3/security/audit/verify", HTTP_AUTHORIZATION=f"Bearer {token}"
    )
    assert resp.status_code == 403 and resp.data["code"] == "PERMISSION_DENIED"

    auditor = users["sec_auditor"]
    audit_token = facade.authenticate(username=auditor.username, password=STRONG).access_token
    resp = client.get(
        "/api/v3/security/audit/verify",
        HTTP_AUTHORIZATION=f"Bearer {audit_token}",
    )
    assert resp.status_code == 200 and resp.data["valid"] is True
    resp = client.get("/api/v3/security/audit/verify", HTTP_AUTHORIZATION="Bearer bad.token.x")
    assert resp.status_code == 401 and resp.data["code"] == "TOKEN_INVALID"

    with pytest.raises(DomainError) as exc:
        require_permission(nurse, "audit.read")
    assert exc.value.code == "PERMISSION_DENIED"
    assert facade.get_workstation_config("sys_admin").home_route != facade.get_workstation_config("nurse").home_route

    no_license = StaffUser(
        username="doc_no_license", staff_no="EMP-nolic", role="outpatient_doc", license_no=""
    )
    with pytest.raises(DomainError) as exc:
        require_license(no_license)
    assert exc.value.code == "LICENSE_REQUIRED"
    with pytest.raises(DomainError) as exc:
        make_user("doc_no_license", "outpatient_doc", license_no="")
    assert exc.value.code == "LICENSE_REQUIRED"
    disabled = make_user("disabled_user", "nurse", is_active=False)
    with pytest.raises(DomainError) as exc:
        facade.authenticate(username=disabled.username, password=STRONG)
    assert exc.value.code == "AUTH_ACCOUNT_DISABLED"

    resp = client.get("/api/v3/auth/demo-accounts")
    assert resp.status_code == 200
    with override_settings(DAWN_DEMO_MODE=False):
        resp = client.get("/api/v3/auth/demo-accounts")
        assert resp.status_code == 409

    facade.logout(nurse)
    resp = client.get("/api/v3/auth/me", HTTP_AUTHORIZATION=f"Bearer {token}")
    assert resp.status_code == 401 and resp.data["code"] == "TOKEN_REVOKED"


@pytest.mark.django_db(transaction=True)
def test_bootstrap_and_purge_demo_f5_t19():
    for weak in ("short", "alllowercase1!", "NoSpecial123", "NoDigits@abc", DEMO_PWD):
        with pytest.raises(DomainError) as exc:
            validate_strong_password(weak)
        assert exc.value.code == "WEAK_PASSWORD"
    assert validate_strong_password(STRONG) == STRONG

    with pytest.raises(DomainError) as exc:
        facade.bootstrap(
            "production",
            admin_username="prod_admin",
            admin_password=STRONG,
            idempotency_key="boot-demo-mode",
        )
    assert exc.value.code == "PRODUCTION_MODE_REQUIRES_SKIP_DEMO"

    with override_settings(
        DAWN_DEMO_MODE=False,
        DEBUG=False,
        SECRET_KEY="S" * 40,
        JWT_SECRET_KEY="J" * 40,
    ):
        with pytest.raises(DomainError) as exc:
            facade.bootstrap("production", admin_username="outpatientdoc", admin_password=STRONG)
        assert exc.value.code == "RESERVED_DEMO_USERNAME"
        with pytest.raises(DomainError) as exc:
            facade.bootstrap("production", admin_username="prod_admin2", admin_password=DEMO_PWD)
        assert exc.value.code == "WEAK_PASSWORD"
        report = facade.bootstrap(
            "production",
            admin_username="prod_admin",
            admin_password=STRONG,
            idempotency_key="boot-1",
        )
        assert report["admin_created"] is True and report["production_ready"] is True
        replay = facade.bootstrap(
            "production",
            admin_username="prod_admin",
            admin_password=STRONG,
            idempotency_key="boot-1",
        )
        assert replay["run_id"] == report["run_id"]
        admin = StaffUser.objects.get(username="prod_admin")
        assert admin.role == "sys_admin" and admin.is_active and not admin.is_demo_account

    demo1 = make_user("sysadmin", "sys_admin", password=DEMO_PWD, is_demo_account=True)
    demo2 = make_user("extra_demo", "nurse", password=DEMO_PWD, is_demo_account=True)
    independent = make_user(
        "independent_admin", "sys_admin", password="Indep#Strong2026!"
    )
    independent.token_version = 7
    independent.save(update_fields=["token_version"])
    old_hash = independent.password

    output = StringIO()
    call_command(
        "dawn_bootstrap", "--purge-demo", "--reason", "清理演示账号", stdout=output
    )
    payload = json.loads(output.getvalue().strip().splitlines()[-1])
    assert payload["purged_count"] >= 2 and payload["recheck"]["ok"] is True
    demo1.refresh_from_db()
    demo2.refresh_from_db()
    assert demo1.is_active is False and demo2.is_active is False
    assert not demo1.check_password(DEMO_PWD) and not demo2.check_password(DEMO_PWD)

    independent.refresh_from_db()
    assert independent.is_active is True
    assert independent.password == old_hash
    assert independent.check_password("Indep#Strong2026!")
    assert independent.token_version == 7
    recheck = recheck_demo_cleanup()
    assert recheck["active_demo_accounts"] == 0
    assert recheck["default_password_residue"] == 0 and recheck["ok"] is True
    assert AuditLog.objects.filter(action="PURGE_DEMO_ACCOUNTS").exists()


@pytest.mark.django_db(transaction=True)
def test_dawn_bootstrap_admin_username_env_and_default(monkeypatch):
    with override_settings(
        DAWN_DEMO_MODE=False,
        DEBUG=False,
        SECRET_KEY="S" * 40,
        JWT_SECRET_KEY="J" * 40,
    ):
        monkeypatch.setenv("DAWN_ADMIN_USERNAME", "sysadmin")
        monkeypatch.setenv("DAWN_ADMIN_PASSWORD", STRONG)
        output = StringIO()
        call_command("dawn_bootstrap", stdout=output)
        payload = json.loads(output.getvalue().strip().splitlines()[-1])
        assert payload["admin_username"] == "sysadmin" and payload["admin_created"] is True
        assert StaffUser.objects.filter(username="sysadmin", role="sys_admin", is_active=True).exists()
    with override_settings(
        DAWN_DEMO_MODE=False,
        DEBUG=False,
        SECRET_KEY="S" * 40,
        JWT_SECRET_KEY="J" * 40,
    ):
        monkeypatch.delenv("DAWN_ADMIN_USERNAME", raising=False)
        monkeypatch.delenv("DAWN_ADMIN_PASSWORD", raising=False)
        output = StringIO()
        call_command("dawn_bootstrap", "--admin-password", STRONG, stdout=output)
        payload = json.loads(output.getvalue().strip().splitlines()[-1])
        assert payload["admin_username"] == "sysadmin"
