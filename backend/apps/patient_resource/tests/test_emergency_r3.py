"""急诊高危危急规则命中时体征不齐也可立即分诊并生成高优候诊票回归测试。"""

from __future__ import annotations

import pytest

from apps.patient_resource import facade
from apps.patient_resource.models import QueueTicket
from .helpers import make_department, make_schedule, make_user, register_patient


@pytest.mark.django_db(transaction=True)
def test_critical_vital_with_incomplete_fields_triages_and_issues_top_ticket():
    ed = make_department("ED")
    admin = make_user("er3_admin", "sys_admin", ed)
    nurse = make_user("er3_nurse", "nurse", ed)
    doc = make_user("er3_doc", "outpatient_doc", ed)
    patient = register_patient(admin, "ER300001")
    sched = make_schedule(admin, doc, "ED", capacity=2, key="er3-sched")
    slot_id = sched["slots"][0]["slot_id"]
    hold = facade.hold_slot(slot_id, patient["patient_id"], "STAFF", 300, actor=admin,
                            idempotency_key="er3-hold")
    booked = facade.book_registration(
        hold["hold_id"], hold["hold_token"], encounter_mode="EMERGENCY",
        actor=admin, idempotency_key="er3-book",
    )
    assert booked["pending_triage"] is True and booked["ticket_id"] is None
    triaged = facade.triage_patient(
        booked["encounter_id"], 2, {"spo2": 82}, "突发呼吸困难",
        actor=nurse, idempotency_key="er3-triage",
    )
    assert triaged["level"] == 1 and triaged["priority"] == 9
    assert triaged["queue_ticket_id"]
    ticket = QueueTicket.objects.get(pk=triaged["queue_ticket_id"])
    assert ticket.status == "WAITING" and ticket.priority == 9
