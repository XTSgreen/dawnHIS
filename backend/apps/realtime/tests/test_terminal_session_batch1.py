"""researcher 与 sec_auditor 首轮终端会话直接 201、无 404 降级回归测试。"""

from __future__ import annotations

import pytest
from django.test import Client
from rest_framework.test import APIClient

from apps.kernel import facade as kernel_facade
from apps.kernel.models import StaffUser

STRONG = "Prod#Admin2026x"


def _user(username, role):
    return StaffUser.objects.create_user(
        username=username, password=STRONG, staff_no=f"EMP-{username}",
        role=role, display_name=username,
    )


def _auth(user):
    dto = kernel_facade.authenticate(username=user.username, password=STRONG)
    return {"HTTP_AUTHORIZATION": f"Bearer {dto.access_token}"}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "role,template",
    [
        ("researcher", "RES-01"),
        ("sec_auditor", "ADMIN-02"),
        ("sec_auditor", "AUDIT-01"),
    ],
)
def test_first_round_terminal_session_creates_dynamic_terminal_201(role, template):
    user = _user(f"term_{role}_{template.lower().replace('-', '_')}", role)
    client = APIClient()
    response = client.post(
        "/api/v3/realtime/sessions",
        {"terminal_code": f"{template}-WS-a1b2c3d4"},
        format="json",
        **_auth(user),
    )
    assert response.status_code == 201, response.content
    assert response.data["terminal_code"] == f"{template}-WS-a1b2c3d4"
    assert response.data["terminal_type"] == "ADMIN"


@pytest.mark.django_db(transaction=True)
def test_contracts_endpoint_reachable_with_session_cookie_client():
    user = _user("term_contract_reader", "researcher")
    client = Client()
    token = kernel_facade.authenticate(username=user.username, password=STRONG).access_token
    response = client.get("/api/v3/meta/contracts", HTTP_AUTHORIZATION=f"Bearer {token}")
    assert response.status_code == 200
    assert response.json()["roles"]["researcher"]["default_terminal_code"] == "RES-01"
