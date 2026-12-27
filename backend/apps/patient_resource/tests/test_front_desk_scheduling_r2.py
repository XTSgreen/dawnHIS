"""收费员跨临床科室查询号源并可办理门诊/急诊挂号回归测试。"""

from __future__ import annotations

import pytest

from apps.patient_resource import facade
from .helpers import make_department, make_schedule, make_user, register_patient


@pytest.mark.django_db(transaction=True)
def test_front_desk_queries_slots_across_clinical_departments_and_books_emergency():
    fin = make_department("FIN", "财务科")
    card = make_department("CARD", "心内科")
    admin = make_user("fd_admin", "sys_admin", fin)
    doc = make_user("fd_doc", "outpatient_doc", card)
    front = make_user("fd_front", "front_desk", fin)
    sched = make_schedule(admin, doc, "CARD", capacity=2, key="fd-sched")
    slot_id = sched["slots"][0]["slot_id"]

    slots = facade.list_available_slots(department_code="CARD", actor=front)
    assert [item["slot_id"] for item in slots] == [slot_id]
    all_slots = facade.list_available_slots(actor=front)
    assert any(item["slot_id"] == slot_id for item in all_slots)
    schedules = facade.list_schedules(actor=front)
    assert any(item["schedule_id"] == sched["schedule_id"] for item in schedules)

    patient = register_patient(front, "FD000001", department_code="FIN")
    hold = facade.hold_slot(
        slot_id, patient["patient_id"], "STAFF", 300, actor=front, idempotency_key="fd-hold",
    )
    booked = facade.book_registration(
        hold["hold_id"], hold["hold_token"], encounter_mode="EMERGENCY",
        actor=front, idempotency_key="fd-book",
    )
    assert booked["pending_triage"] is True and booked["ticket_id"] is None
