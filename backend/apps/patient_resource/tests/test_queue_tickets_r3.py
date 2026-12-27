"""按科室列出待签到号票、前台与本科室临床医护可查及跨科越权拒绝回归测试。"""

from __future__ import annotations

import pytest
from rest_framework.test import APIClient

from apps.patient_resource import facade
from .helpers import make_department, make_schedule, make_user, register_patient

BASE = "/api/v3/patient-resource/queue/tickets"


def _get(user, query=""):
    client = APIClient()
    client.force_authenticate(user)
    return client.get(f"{BASE}{query}")


@pytest.mark.django_db(transaction=True)
def test_queue_tickets_list_by_department_and_role_scope():
    ed, opd = make_department("ED"), make_department("OPD", "门诊")
    admin = make_user("qt3_admin", "sys_admin", ed)
    front = make_user("qt3_front", "front_desk", ed)
    doc = make_user("qt3_doc", "outpatient_doc", ed)
    nurse = make_user("qt3_nurse", "nurse", ed)
    other_doc = make_user("qt3_other", "outpatient_doc", opd)
    patient = register_patient(admin, "QT300001")
    sched = make_schedule(admin, doc, "ED", capacity=2, key="qt3-sched")
    slot_id = sched["slots"][0]["slot_id"]
    hold = facade.hold_slot(slot_id, patient["patient_id"], "STAFF", 300, actor=front,
                            idempotency_key="qt3-hold")
    booked = facade.book_registration(
        hold["hold_id"], hold["hold_token"], encounter_mode="OUTPATIENT",
        actor=front, idempotency_key="qt3-book",
    )
    ticket_id = booked["ticket_id"]
    assert ticket_id
    for user in (front, doc, nurse):
        resp = _get(user, "?department_code=ED&status=WAITING")
        assert resp.status_code == 200, resp.content
        data = resp.json()
        item = next(row for row in data["items"] if row["ticket_id"] == ticket_id)
        assert item["ticket_no"] == booked["ticket_no"]
        assert item["checked_in_at"] is None
    assert _get(other_doc, "?department_code=ED").status_code == 403
    assert _get(other_doc).json()["count"] == 0
