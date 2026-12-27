"""脱敏保留合法 UUID、普通手机号仍被打码回归测试。"""

from __future__ import annotations

import pytest

from apps.gateway.services.outbox_rules import _scrub


def test_scrub_preserves_valid_uuid_even_when_phone_regex_matches():
    plain_uuid = "00000000-1381-2345-6789-000000000000"
    phone_like_uuid = "00000000-0000-0000-0000-a13812345678"
    payload = {
        "delivery_id": phone_like_uuid,
        "source_id": plain_uuid,
        "note": "联系电话 13812345678",
        "list": [phone_like_uuid, "手机 13987654321"],
    }
    result = _scrub(payload)
    assert result["delivery_id"] == phone_like_uuid
    assert result["source_id"] == plain_uuid
    assert result["note"] == "联系电话 [REDACTED]"
    assert result["list"] == [phone_like_uuid, "手机 [REDACTED]"]
    assert _scrub(f"  {phone_like_uuid}  ") == f"  {phone_like_uuid}  "
    assert _scrub("13812345678") == "[REDACTED]"


@pytest.mark.django_db(transaction=True)
def test_scrub_preserves_delivery_id_on_projected_realtime_payload():
    from apps.gateway.services.outbox_rules import _public_entity_key  # noqa: F401
    from apps.gateway.services.outbox_projector import process_outbox_once
    from apps.kernel.models import OutboxEvent
    from apps.realtime.models import RealtimeEvent
    from django.utils import timezone

    now = timezone.now()
    delivery_id = "00000000-0000-0000-0000-a13812345678"
    OutboxEvent.objects.create(
        topic="CriticalValueIdentified", aggregate_type="critical_delivery",
        aggregate_id=delivery_id,
        payload_json={"delivery_id": delivery_id, "event_type": "CRITICAL_VALUE_CREATED"},
        status=OutboxEvent.STATUS_PENDING, available_at=now, created_at=now,
    )
    process_outbox_once(limit=100)
    event = RealtimeEvent.objects.filter(event_type="CRITICAL_VALUE_CREATED").first()
    assert event is not None
    assert event.safe_payload.get("delivery_id") == delivery_id
