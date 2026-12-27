"""检验趋势仅展示有效已发布报告、权限交集与严格脱敏安全回归测试。"""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone

from apps.diagnostics import facade
from apps.diagnostics.models import AccessPolicy, LabReport
from .helpers import key, make_received, make_released_lab, setup_diag


def _create_report(ctx, specimen, *, version, status, published_at, value,
                   current=False, late_after_stop=False):
    return LabReport.objects.create(
        specimen_id=specimen["specimen_id"],
        order_id=ctx["order_id"],
        patient_id=ctx["patient_id"],
        encounter_id=ctx["encounter_id"],
        version=version,
        status=status,
        result_json={"items": [{
            "item_code": "K", "value": value, "flag": "H",
            "ref_low": 3.5, "ref_high": 5.0,
            "collected_at": published_at.isoformat(),
        }]},
        snapshot_hash=uuid4().hex,
        current=current,
        late_after_stop=late_after_stop,
        published_at=published_at,
        updated_at=published_at,
    )


@pytest.mark.django_db(transaction=True)
def test_trends_only_include_current_released_non_late_reports():
    ctx = setup_diag("trend")
    now = timezone.now()
    primary = make_received(ctx)
    old = _create_report(
        ctx, primary, version=1, status="RELEASED",
        published_at=now - timedelta(hours=2), value="4.0", current=False,
    )
    valid = _create_report(
        ctx, primary, version=2, status="RELEASED",
        published_at=now - timedelta(hours=1), value="5.6", current=True,
    )
    _create_report(
        ctx, make_received(ctx), version=1, status="PRELIMINARY",
        published_at=now, value="9.9", current=True,
    )
    _create_report(
        ctx, make_received(ctx), version=1, status="QUARANTINED",
        published_at=now, value="8.8", current=True,
    )
    _create_report(
        ctx, make_received(ctx), version=1, status="LATE_AFTER_STOP",
        published_at=now, value="7.7", current=True, late_after_stop=True,
    )

    result = facade.get_encounter_lab_trends(
        ctx["doc"], ctx["encounter_id"], codes="K",
    )

    points = result["series"]["K"]
    assert [point["value"] for point in points] == ["5.6"]
    assert result["latest_by_code"]["K"]["value"] == "5.6"
    assert result["latest_by_code"]["K"]["report_id"] == str(valid.pk)
    assert all(point["report_id"] not in {str(old.pk)} for point in points)
    assert result["report_count"] == 1


@pytest.mark.django_db(transaction=True)
def test_trends_require_intersection_of_report_and_trend_permissions():
    ctx = setup_diag("trendacl")
    make_released_lab(ctx, {"items": [{"item_code": "K", "value": "4.2"}]})
    now = timezone.now()
    AccessPolicy.objects.create(
        role_code="outpatient_doc", resource_type="lab_report", action="READ",
        scope_rule={"allow": True}, field_mask={},
        effective_from=now - timedelta(hours=1), status="ACTIVE", version=1,
    )
    AccessPolicy.objects.create(
        role_code="outpatient_doc", resource_type="trend", action="TREND",
        scope_rule={"allow": False}, field_mask={},
        effective_from=now - timedelta(hours=1), status="ACTIVE", version=1,
    )

    with pytest.raises(facade.DomainError) as exc:
        facade.get_encounter_lab_trends(ctx["doc"], ctx["encounter_id"], codes="K")

    assert exc.value.status_code == 403


@pytest.mark.django_db(transaction=True)
def test_masked_trend_hides_all_derived_clinical_fields():
    ctx = setup_diag("trendmask")
    make_released_lab(ctx, {"items": [{
        "item_code": "K", "value": "6.2", "flag": "H",
        "ref_low": 3.5, "ref_high": 5.0,
        "collected_at": timezone.now().isoformat(),
    }]})

    result = facade.get_encounter_lab_trends(
        ctx["admin"], ctx["encounter_id"], codes="K",
    )

    assert result["masked"] is True
    point = result["series"]["K"][-1]
    latest = result["latest_by_code"]["K"]
    for row in (point, latest):
        assert row["value"] == "[MASKED]"
        assert row["abnormal_flag"] == "MASKED"
        assert row["ref_low"] is None and row["ref_high"] is None
        assert row["report_id"] == "MASKED"
        assert row["collected_at"] is None


@pytest.mark.django_db(transaction=True)
def test_trends_filter_forbidden_code_or_name_inside_report_without_codes_param():
    ctx = setup_diag("trendforbid")
    now = timezone.now()
    make_released_lab(ctx, {"items": [
        {"code": "K", "name": "血钾", "value": 4.1},
        {"code": "phone", "name": "联系电话", "value": "13800138000"},
        {"code": "NA", "name": "patient_name", "value": "张三"},
    ]})
    result = facade.get_encounter_lab_trends(ctx["doc"], ctx["encounter_id"])
    assert "phone" not in result["series"] and "phone" not in result["latest_by_code"]
    assert "NA" not in result["series"] and "NA" not in result["latest_by_code"]
    assert "13800138000" not in str(result) and "张三" not in str(result)
    assert result["latest_by_code"]["K"]["value"] == 4.1
    raw = LabReport.objects.filter(encounter_id=ctx["encounter_id"]).first()
    assert raw is not None and raw.published_at <= now + timedelta(minutes=1)
