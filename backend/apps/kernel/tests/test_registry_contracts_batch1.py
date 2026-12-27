"""契约注册层、只读契约端点、员工目录与时态切片权限测试。"""

from __future__ import annotations

from decimal import Decimal

import pytest
from rest_framework.test import APIClient

from apps.kernel import facade, registry
from apps.kernel.models import Department, StaffUser
from apps.kernel.registry import capabilities, terminals, vocabularies
from dawn_his.exceptions import DomainError

STRONG = "Prod#Admin2026x"


def _user(username, role, dept=None):
    extra = {"license_no": "LIC-2026-0001"} if role in {
        "outpatient_doc", "inpatient_doc", "nurse", "pharmacist"
    } else {}
    return StaffUser.objects.create_user(
        username=username, password=STRONG, staff_no=f"EMP-{username}",
        role=role, display_name=username, department=dept, **extra,
    )


def test_registry_capabilities_vocab_terminals_and_ai_slots():
    assert {item.value for item in capabilities.ScopePolicy} == {
        "OWN_DEPT", "OWN_WARD", "WORK_QUEUE", "CROSS_DEPT_BILLING",
        "EXPLICIT_OBJECT", "AUDIT_ALL",
    }
    assert capabilities.CLINICAL_ROLES >= capabilities.PHYSICIAN_ROLES
    assert "front_desk" in capabilities.BILLING_ROLES
    assert "technician" in capabilities.DIAGNOSTICS_TECH_ROLES
    assert capabilities.ROLE_SCOPE_POLICY["front_desk"] is capabilities.ScopePolicy.CROSS_DEPT_BILLING
    assert capabilities.ROLE_DEFAULT_WORKBENCH["researcher"] == "research_workbench"

    assert vocabularies.normalize_id_type("ID_CARD") == "NATIONAL_ID"
    assert vocabularies.normalize_consult_decision("ACCEPTED") == "ACCEPT"
    assert vocabularies.normalize_consult_decision("DECLINE") == "REJECT"
    assert vocabularies.normalize_consult_decision(None, False) == "REJECT"
    assert ["STAT", "TEMP", "FIXED_TIMES", "INTERVAL", "PRN"] == list(
        vocabularies.ORDER_FREQUENCIES
    )
    assert vocabularies.normalize_review_decision("APPROVE") == "APPROVED"
    assert vocabularies.normalize_return_disposition("RESTOCKABLE") == "RESTOCKABLE"
    assert vocabularies.normalize_critical_level("HH") == "CRITICAL_HIGH"
    assert vocabularies.normalize_department_code("CARDIOLOGY") == "CARD"
    assert vocabularies.normalize_department_code("RESPIRATORY") == "RESP"
    assert set(vocabularies.DEPARTMENT_CODES) >= {
        "CARD", "RESP", "ED", "FIN", "PHARM", "LAB", "RAD", "OPS", "RES", "ADMIN"
    }
    assert set(vocabularies.HL7_PAYLOAD_FIELDS) == {
        "raw_payload", "raw", "raw_message", "message", "payload", "body"
    }
    assert vocabularies.convert_dose_to_dispense_qty(
        "20", "mg", pack_strength="10", pack_strength_unit="mg",
        units_per_package="2",
    ) == Decimal("1")

    required = {
        "ADMIN-01", "ADMIN-02", "RES-01", "AUDIT-01", "KIOSK-01", "QUEUE-01",
        "PHARM-DISP-01", "OPD-01", "IPD-01", "NURSE-01", "PHARM-01", "LIS-01",
        "PACS-01", "CASH-01", "OPS-01",
    }
    assert required <= {item[0] for item in terminals.DEFAULT_TERMINALS}
    assert terminals.ROLE_TERMINAL_TEMPLATES["researcher"] == "RES-01"
    assert terminals.ROLE_TERMINAL_TEMPLATES["sec_auditor"] == "ADMIN-02"
    assert terminals.normalize_terminal_type("LIS") == "LIS_TECH"
    assert registry.terminals.ROLE_ALLOWED_TERMINAL_TYPES["researcher"] == ("ADMIN",)
    assert facade.registry is registry

    keys = {
        "emr.draft_assist", "pharmacy.pre_review", "triage.suggest",
        "diagnostics.critical_summary", "ops.schedule_optimize", "research.cohort_dsl",
    }
    assert keys <= {descriptor.slot_key for descriptor in registry.list_slot_descriptors()}
    for key in keys:
        descriptor = registry.get_slot_descriptor(key)
        assert descriptor is not None and descriptor.max_allowed_mode == "AI_HITL"
    snapshot = registry.get_contracts_snapshot()
    assert snapshot["version"] == registry.CONTRACT_VERSION
    assert snapshot["roles"]["researcher"]["default_terminal_code"] == "RES-01"
    assert len(snapshot["ai_slots"]) >= 6


@pytest.mark.django_db
def test_meta_contracts_staff_directory_and_state_slice_permissions():
    dept = Department.objects.create(code="CARD", name="心内科")
    admin = _user("reg_admin", "sys_admin", dept)
    auditor = _user("reg_auditor", "sec_auditor", dept)
    director = _user("reg_director", "ops_director", dept)
    nurse = _user("reg_nurse", "nurse", dept)
    client = APIClient()

    assert client.get("/api/v3/meta/contracts").status_code == 401
    client.force_authenticate(user=nurse)
    contracts = client.get("/api/v3/meta/contracts")
    assert contracts.status_code == 200
    body = contracts.json()
    assert {"version", "roles", "scope_policies", "terminals", "vocabularies", "ai_slots"} <= set(body)
    assert "ID_CARD" in body["vocabularies"]["id_type_aliases"]
    assert body["roles"]["sec_auditor"]["default_terminal_code"] == "ADMIN-02"

    assert client.get("/api/v3/kernel/staff").status_code == 403
    for actor in (admin, auditor, director):
        client.force_authenticate(user=actor)
        response = client.get("/api/v3/kernel/staff?role=nurse&limit=10")
        assert response.status_code == 200
        data = response.json()
        assert data["count"] == 1
        row = data["items"][0]
        assert set(row) == {
            "id", "username", "display_name", "role", "department_code",
            "is_active", "license_no",
        }
        assert row["username"] == "reg_nurse" and "password" not in row

    client.force_authenticate(user=nurse)
    assert client.get(
        "/api/v3/kernel/state/as-of",
        {"entity_type": "encounter", "entity_id": "E1", "valid_at": "2026-01-01T00:00:00Z"},
    ).status_code == 403
    with pytest.raises(DomainError) as exc:
        facade.require_permission(nurse, "audit.read")
    assert exc.value.code == "PERMISSION_DENIED"
    client.force_authenticate(user=auditor)
    allowed = client.get(
        "/api/v3/kernel/state/as-of",
        {"entity_type": "encounter", "entity_id": "E1", "valid_at": "2026-01-01T00:00:00Z"},
    )
    assert allowed.status_code == 200 and allowed.json()["slice"] is None
