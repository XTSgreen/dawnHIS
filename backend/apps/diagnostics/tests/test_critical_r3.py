"""指定接收医师危急值诊疗关系、显式拒绝/脱敏策略与锁后升级复核回归测试。"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone

from apps.diagnostics import facade
from apps.diagnostics.models import AccessPolicy, CriticalValueDelivery
from apps.diagnostics.services.critical_ack import _locked_still_overdue
from .helpers import make_received, make_released_lab, setup_diag


@pytest.mark.django_db(transaction=True)
def test_designated_target_doctor_pull_respects_deny_and_mask_policies():
    ctx = setup_diag("targetr3")
    specimen = make_received(ctx)
    released = make_released_lab(
        ctx,
        {"items": [{"item_code": "K", "value": "6.8", "unit": "mmol/L", "flag": "CRITICAL"}]},
        specimen=specimen,
    )["report"]
    delivery = CriticalValueDelivery.objects.get(
        report_id=released["report_id"], report_version=1, item_code="K",
    )
    target = ctx["other_doc"]
    CriticalValueDelivery.objects.filter(pk=delivery.pk).update(target_doctor_id=target.pk)
    now = timezone.now()
    for action in ("LIST", "READ"):
        AccessPolicy.objects.create(
            role_code="outpatient_doc", resource_type="critical_value", action=action,
            scope_rule={"allow": True}, field_mask={"value_snapshot": "MASK"},
            effective_from=now - timedelta(hours=1), status="ACTIVE", version=1,
        )
    listed = facade.list_objects(target, resource_type="critical_value")
    row = next(item for item in listed["items"] if item["delivery_id"] == str(delivery.pk))
    assert row["value_snapshot"] == "[MASKED]" and listed["masked"] is True
    detail = facade.get_detail(target, "critical_value", delivery.pk)
    assert detail["value_snapshot"] == "[MASKED]"

    AccessPolicy.objects.create(
        role_code="outpatient_doc", resource_type="critical_value", action="LIST",
        scope_rule={"allow": False}, field_mask={},
        effective_from=now, status="ACTIVE", version=2,
    )
    denied = facade.list_objects(target, resource_type="critical_value")
    assert denied["count"] == 0 and denied["items"] == []
    assert denied["decision"]["decision"] == "DENY"


def test_locked_escalation_recheck_skips_freshly_escalated_or_capped_rows():
    cutoff = timezone.now() - timedelta(minutes=30)
    stale = cutoff - timedelta(minutes=10)
    fresh = timezone.now()
    freshly_escalated = SimpleNamespace(
        status="ESCALATED", escalation_level=1, escalated_at=fresh, created_at=stale,
    )
    assert not _locked_still_overdue(freshly_escalated, cutoff=cutoff, max_level=3)
    capped = SimpleNamespace(
        status="DELIVERED", escalation_level=3, escalated_at=None, created_at=stale,
    )
    assert not _locked_still_overdue(capped, cutoff=cutoff, max_level=3)
    overdue = SimpleNamespace(
        status="DELIVERED", escalation_level=1, escalated_at=None, created_at=stale,
    )
    assert _locked_still_overdue(overdue, cutoff=cutoff, max_level=3)
    for bad_status in ("ACKED", "CLOSED"):
        row = SimpleNamespace(
            status=bad_status, escalation_level=0, escalated_at=None, created_at=stale,
        )
        assert not _locked_still_overdue(row, cutoff=cutoff, max_level=3)
