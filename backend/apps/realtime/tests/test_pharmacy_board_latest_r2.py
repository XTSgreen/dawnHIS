"""取药大屏超过 100 条时最新发药仍可见回归测试。"""

from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.kernel.models import Department
from apps.realtime import facade
from apps.realtime.models import PublicBoardProjection


@pytest.mark.django_db(transaction=True)
def test_pharmacy_board_returns_latest_hundred_when_more_than_hundred():
    Department.objects.create(code="PHARM", name="药房")
    for index in range(105):
        facade.publish_event({
            "source_event_id": uuid4(),
            "event_type": "MEDICATION_DISPENSED",
            "payload": {
                "pickup_no": f"P{index + 1:05d}", "department_code": "PHARM",
                "window_code": "1号窗", "display_seq": index + 1,
            },
        })
    base = timezone.now() - timedelta(hours=2)
    rows = list(PublicBoardProjection.objects.filter(board_type="PHARMACY").order_by("display_seq"))
    for index, row in enumerate(rows):
        PublicBoardProjection.objects.filter(pk=row.pk).update(
            updated_at=base + timedelta(seconds=index),
        )
    facade.publish_event({
        "source_event_id": uuid4(),
        "event_type": "MEDICATION_DISPENSED",
        "payload": {
            "pickup_no": "P00200", "department_code": "PHARM",
            "window_code": "1号窗", "display_seq": 200,
        },
    })
    response = APIClient().get("/api/v3/realtime/public/pharmacy-board")
    assert response.status_code == 200
    assert response.data["count"] == 100
    pickups = [item["pickup_no"] for item in response.data["items"]]
    assert "P00200" in pickups and "P00001" not in pickups
