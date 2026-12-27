"""危急值补拉执行访问策略，及同批超时升级逐条独立事务回归测试。"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from apps.diagnostics import facade
from apps.diagnostics.models import (
    AccessPolicy, CriticalValueAttempt, CriticalValueDelivery,
)
from .helpers import make_received, make_released_lab, setup_diag


@pytest.mark.django_db(transaction=True)
def test_critical_pull_enforces_deny_and_mask_access_policies():
    ctx = setup_diag("pullp")
    specimen = make_received(ctx)
    released = make_released_lab(
        ctx,
        {"items": [{"item_code": "K", "value": "6.8", "unit": "mmol/L", "flag": "CRITICAL"}]},
        specimen=specimen,
    )["report"]
    delivery = CriticalValueDelivery.objects.get(
        report_id=released["report_id"], report_version=1, item_code="K",
    )
    now = timezone.now()
    AccessPolicy.objects.create(
        role_code="outpatient_doc", resource_type="critical_value", action="LIST",
        scope_rule={"allow": True}, field_mask={"value_snapshot": "MASK"},
        effective_from=now - timedelta(hours=1), status="ACTIVE", version=1,
    )
    masked = facade.list_objects(ctx["doc"], resource_type="critical_value")
    assert masked["masked"] is True
    row = next(item for item in masked["items"] if item["delivery_id"] == str(delivery.pk))
    assert row["value_snapshot"] == "[MASKED]"
    assert "6.8" not in str(row)

    AccessPolicy.objects.create(
        role_code="outpatient_doc", resource_type="critical_value", action="LIST",
        scope_rule={"allow": False}, field_mask={},
        effective_from=now, status="ACTIVE", version=2,
    )
    denied = facade.list_objects(ctx["doc"], resource_type="critical_value")
    assert denied["count"] == 0 and denied["items"] == []
    assert denied["decision"]["decision"] == "DENY"


@pytest.mark.django_db(transaction=True)
def test_overdue_batch_escalates_all_records_in_independent_transactions():
    ctx = setup_diag("esc2")
    specimen = make_received(ctx)
    released = make_released_lab(
        ctx,
        {"items": [
            {"item_code": "K", "value": "6.8", "flag": "CRITICAL"},
            {"item_code": "NA", "value": "160", "flag": "CRITICAL"},
        ]},
        specimen=specimen,
    )["report"]
    rows = list(CriticalValueDelivery.objects.filter(report_id=released["report_id"]))
    assert len(rows) >= 2
    old = timezone.now() - timedelta(minutes=120)
    CriticalValueDelivery.objects.filter(pk__in=[row.pk for row in rows]).update(created_at=old)
    result = facade.escalate_overdue_criticals(deadline_minutes=30, actor=ctx["admin"])
    assert result["escalated_count"] == len(rows)
    for row in rows:
        row.refresh_from_db()
        assert row.status == "ESCALATED" and row.escalation_level == 1
    assert CriticalValueAttempt.objects.filter(
        delivery_id__in=[row.pk for row in rows], result="ESCALATED",
    ).count() == len(rows)
