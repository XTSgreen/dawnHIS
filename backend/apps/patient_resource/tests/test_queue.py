"""候诊队列排序、叫号租约、接诊防双接诊与隐私负载测试。"""

import hashlib
import json
from datetime import timedelta

import pytest
from django.utils import timezone

from apps.kernel import facade as kernel
from apps.kernel.models import EventLog, OutboxEvent
from apps.patient_resource import facade
from apps.patient_resource.models import Encounter, QueueCallLog, QueueTicket
from .helpers import make_department, make_encounter, make_user, register_patient

RED_VITALS = {"gcs": 7, "spo2": 88, "sbp": 60, "hr": 140, "rr": 30, "temp": 36.5}
NORMAL_VITALS = {"gcs": 15, "spo2": 98, "sbp": 120, "hr": 80, "rr": 16, "temp": 36.8}


@pytest.mark.django_db(transaction=True)
def test_enqueue_priority_order_and_starvation_guard():
    ed = make_department("ED")
    admin = make_user("q_admin", "sys_admin", ed)
    nurse = make_user("q_nurse", "nurse", ed)
    doc = make_user("q_doc", "outpatient_doc", ed)
    regular = register_patient(admin, "QUE000001")
    urgent = register_patient(admin, "QUE000002")
    old = register_patient(admin, "QUE000003")
    newer = register_patient(admin, "QUE000004")
    enc_r = make_encounter(admin, regular["patient_id"], "ED", key="q-enc-r")["encounter_id"]
    enc_u = make_encounter(admin, urgent["patient_id"], "ED", mode="EMERGENCY", key="q-enc-u")["encounter_id"]
    enc_o = make_encounter(admin, old["patient_id"], "ED", key="q-enc-o")["encounter_id"]
    enc_n = make_encounter(admin, newer["patient_id"], "ED", key="q-enc-n")["encounter_id"]

    facade.triage_patient(enc_u, 5, RED_VITALS, "胸痛", actor=nurse, idempotency_key="q-tri-u")
    t_regular = facade.enqueue_ticket(enc_r, department_code="ED", actor=admin, idempotency_key="q-enq-r")
    t_urgent = facade.enqueue_ticket(enc_u, department_code="ED", actor=admin, idempotency_key="q-enq-u")
    assert t_regular["priority"] == 0 and t_urgent["priority"] == 9

    call = facade.call_next(
        doctor_id=doc.pk, room_id="R1", session_id="q-s1", device_hash="dev-q1", department_code="ED",
        actor=doc, idempotency_key="q-call-u",
    )
    assert call["ticket_id"] == t_urgent["ticket_id"] and call["priority"] == 9
    accepted = facade.accept_ticket(
        call["ticket_id"], call["lease_token"], call["version"], session_id="q-s1",
        device_hash="dev-q1", actor=doc, idempotency_key="q-acc-u",
    )
    facade.complete_ticket(call["ticket_id"], accepted["version"], actor=doc, idempotency_key="q-comp-u")

    # 防饥饿：等待超过 30 分钟的低优先级票在调度时等效最高优先
    t_old = facade.enqueue_ticket(enc_o, department_code="ED", actor=admin, idempotency_key="q-enq-o")
    facade.triage_patient(enc_n, 4, NORMAL_VITALS, actor=nurse, idempotency_key="q-tri-n")
    t_new = facade.enqueue_ticket(enc_n, department_code="ED", actor=admin, idempotency_key="q-enq-n")
    assert t_new["priority"] == 6
    QueueTicket.objects.filter(pk=t_old["ticket_id"]).update(
        enqueued_at=timezone.now() - timedelta(minutes=45),
    )
    picked = facade.call_next(
        doctor_id=doc.pk, room_id="R2", session_id="q-s2", device_hash="dev-q2", department_code="ED",
        actor=doc, idempotency_key="q-call-starve",
    )
    assert picked["ticket_id"] == t_old["ticket_id"]
    assert picked["ticket_id"] != t_new["ticket_id"] and picked["priority"] == 0


@pytest.mark.django_db(transaction=True)
def test_call_next_lease_and_single_accept_guard():
    ed = make_department("ED")
    admin = make_user("ql_admin", "sys_admin", ed)
    doc1 = make_user("ql_doc1", "outpatient_doc", ed)
    doc2 = make_user("ql_doc2", "outpatient_doc", ed)
    p1 = register_patient(admin, "QL0000001")
    p2 = register_patient(admin, "QL0000002")
    enc1 = make_encounter(admin, p1["patient_id"], "ED", key="ql-enc1")["encounter_id"]
    enc2 = make_encounter(admin, p2["patient_id"], "ED", key="ql-enc2")["encounter_id"]
    t1 = facade.enqueue_ticket(enc1, department_code="ED", actor=admin, idempotency_key="ql-enq1")

    call1 = facade.call_next(
        doctor_id=doc1.pk, room_id="R1", session_id="S1", device_hash="dev-1",
        department_code="ED", lease_seconds=60, actor=doc1, idempotency_key="ql-call1",
    )
    token = call1["lease_token"]
    assert token and call1["status"] == "CALLED"
    ticket = QueueTicket.objects.get(pk=t1["ticket_id"])
    assert ticket.lease_token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert ticket.lease_token_hash != token
    log = QueueCallLog.objects.get(ticket_id=t1["ticket_id"], call_seq=1)
    assert log.actor_id == doc1.pk and log.outcome == "CALLED" and log.room_id == "R1"

    with pytest.raises(kernel.DomainError) as exc:
        facade.accept_ticket(
            t1["ticket_id"], "bad-token", call1["version"], session_id="S1", device_hash="dev-1",
            actor=doc1, idempotency_key="ql-bad-token",
        )
    assert exc.value.code == "QUEUE_TOKEN_INVALID_403"
    with pytest.raises(kernel.DomainError) as exc:
        facade.accept_ticket(
            t1["ticket_id"], token, call1["version"], session_id="S9", device_hash="dev-1",
            actor=doc1, idempotency_key="ql-bad-session",
        )
    assert exc.value.code == "QUEUE_LEASE_LOST_409"
    with pytest.raises(kernel.DomainError) as exc:
        facade.accept_ticket(
            t1["ticket_id"], token, call1["version"], session_id="S1", device_hash="other-dev",
            actor=doc1, idempotency_key="ql-bad-device",
        )
    assert exc.value.code == "QUEUE_LEASE_LOST_409"
    with pytest.raises(kernel.DomainError) as exc:
        facade.accept_ticket(
            t1["ticket_id"], token, call1["version"], session_id="S1", device_hash="dev-1",
            actor=doc2, idempotency_key="ql-bad-doctor",
        )
    assert exc.value.code == "FORBIDDEN_403"

    QueueTicket.objects.filter(pk=t1["ticket_id"]).update(
        lease_expires_at=timezone.now() - timedelta(seconds=1),
    )
    with pytest.raises(kernel.DomainError) as exc:
        facade.accept_ticket(
            t1["ticket_id"], token, call1["version"], session_id="S1", device_hash="dev-1",
            actor=doc1, idempotency_key="ql-expired",
        )
    assert exc.value.code == "QUEUE_LEASE_LOST_409"
    reclaimed = facade.expire_queue_leases(limit=100, actor=facade.SYSTEM, idempotency_key="ql-reclaim")
    assert t1["ticket_id"] in reclaimed["ticket_ids"] and reclaimed["expired"] == 1
    assert QueueTicket.objects.get(pk=t1["ticket_id"]).status == "NO_SHOW"
    assert facade.expire_queue_leases(actor=facade.SYSTEM, idempotency_key="ql-reclaim-2")["expired"] == 0

    # 仅一次接诊成功，另一并发/二次请求返回 QUEUE_LEASE_LOST_409
    t2 = facade.enqueue_ticket(enc2, department_code="ED", actor=admin, idempotency_key="ql-enq2")
    call2 = facade.call_next(
        doctor_id=doc1.pk, room_id="R1", session_id="S2", device_hash="dev-2",
        department_code="ED", actor=doc1, idempotency_key="ql-call2",
    )
    accepted = facade.accept_ticket(
        t2["ticket_id"], call2["lease_token"], call2["version"], session_id="S2",
        device_hash="dev-2", actor=doc1, idempotency_key="ql-acc2",
    )
    assert accepted["status"] == "IN_CONSULTATION"
    assert Encounter.objects.get(pk=enc2).status == "IN_CONSULTATION"
    with pytest.raises(kernel.DomainError) as exc:
        facade.accept_ticket(
            t2["ticket_id"], call2["lease_token"], call2["version"], session_id="S2",
            device_hash="dev-2", actor=doc1, idempotency_key="ql-acc2-dup",
        )
    assert exc.value.code == "QUEUE_LEASE_LOST_409"
    assert QueueTicket.objects.filter(pk=t2["ticket_id"], status="IN_CONSULTATION").count() == 1
    done = facade.complete_ticket(t2["ticket_id"], accepted["version"], actor=doc1,
                                  idempotency_key="ql-complete2")
    assert done["status"] == "COMPLETED"
    with pytest.raises(kernel.DomainError) as exc:
        facade.complete_ticket(t2["ticket_id"], done["version"], actor=doc1,
                               idempotency_key="ql-complete2-again")
    assert exc.value.code == "QUEUE_NOT_IN_CONSULTATION_409"
    with pytest.raises(kernel.DomainError) as exc:
        facade.requeue_no_show(t2["ticket_id"], actor=admin, idempotency_key="ql-reopen")
    assert exc.value.code == "QUEUE_TERMINAL_409"


@pytest.mark.django_db(transaction=True)
def test_duplicate_active_room_encounter_requeue_limit_and_event_privacy():
    ed = make_department("ED")
    admin = make_user("qr_admin", "sys_admin", ed)
    nurse = make_user("qr_nurse", "nurse", ed)
    doc1 = make_user("qr_doc1", "outpatient_doc", ed)
    doc2 = make_user("qr_doc2", "outpatient_doc", ed)
    p1 = register_patient(admin, "PIIQ000001", name="隐私名字甲")
    p2 = register_patient(admin, "QR0000002", name="乙")
    enc1 = make_encounter(admin, p1["patient_id"], "ED", mode="EMERGENCY", key="qr-enc1")["encounter_id"]
    enc2 = make_encounter(admin, p2["patient_id"], "ED", mode="EMERGENCY", key="qr-enc2")["encounter_id"]
    facade.triage_patient(enc1, 5, NORMAL_VITALS, actor=nurse, idempotency_key="qr-tri1")
    facade.triage_patient(enc2, 5, NORMAL_VITALS, actor=nurse, idempotency_key="qr-tri2")
    t1 = facade.enqueue_ticket(enc1, department_code="ED", actor=admin, idempotency_key="qr-enq1")
    t2 = facade.enqueue_ticket(enc2, department_code="ED", actor=admin, idempotency_key="qr-enq2")

    call = facade.call_next(
        doctor_id=doc1.pk, room_id="R1", session_id="RS1", device_hash="dev-rs1", department_code="ED",
        actor=doc1, idempotency_key="qr-call1",
    )
    assert call["ticket_id"] == t1["ticket_id"]
    with pytest.raises(kernel.DomainError) as exc:
        facade.call_next(
            doctor_id=doc1.pk, room_id="R2", session_id="RS2", device_hash="dev-rs2", department_code="ED",
            actor=doc1, idempotency_key="qr-doc-engaged",
        )
    assert exc.value.code == "DOCTOR_ALREADY_ENGAGED_409"
    with pytest.raises(kernel.DomainError) as exc:
        facade.call_next(
            doctor_id=doc2.pk, room_id="R1", session_id="RS3", device_hash="dev-rs3", department_code="ED",
            actor=doc2, idempotency_key="qr-room-engaged",
        )
    assert exc.value.code == "ROOM_ALREADY_ENGAGED_409"
    with pytest.raises(kernel.DomainError) as exc:
        facade.enqueue_ticket(enc1, department_code="ED", actor=admin, idempotency_key="qr-dup-enc")
    assert exc.value.code == "QUEUE_DUPLICATE_ACTIVE_409"

    skipped = facade.skip_ticket(
        t1["ticket_id"], "患者未到", call["lease_token"], call["version"],
        actor=doc1, idempotency_key="qr-skip1",
    )
    assert skipped["status"] == "SKIPPED"
    req1 = facade.requeue_no_show(t1["ticket_id"], "回流", skipped["version"], actor=admin,
                                  idempotency_key="qr-requeue1")
    assert req1["status"] == "WAITING" and req1["requeue_count"] == 1
    # 移出另一张待诊票，聚焦验证回流上限
    QueueTicket.objects.filter(pk=t2["ticket_id"]).update(status="CANCELLED")
    for seq in (2, 3):
        called = facade.call_next(
            doctor_id=doc1.pk, room_id="R1", session_id=f"RS{seq}", device_hash=f"dev-rs{seq}",
            department_code="ED", actor=doc1, idempotency_key=f"qr-call{seq}",
        )
        assert called["ticket_id"] == t1["ticket_id"] and called["call_seq"] == seq
        skipped_seq = facade.skip_ticket(
            t1["ticket_id"], "过号", called["lease_token"], called["version"],
            actor=doc1, idempotency_key=f"qr-skip{seq}",
        )
        if seq == 2:
            again = facade.requeue_no_show(
                t1["ticket_id"], "二次回流", skipped_seq["version"], actor=admin,
                idempotency_key="qr-requeue2",
            )
            assert again["requeue_count"] == 2
        else:
            with pytest.raises(kernel.DomainError) as exc:
                facade.requeue_no_show(t1["ticket_id"], "超限", skipped_seq["version"], actor=admin,
                                       idempotency_key="qr-requeue3")
            assert exc.value.code == "QUEUE_TERMINAL_409"
    with pytest.raises(kernel.DomainError) as exc:
        facade.call_next(
            doctor_id=doc1.pk, room_id="R1", session_id="RS9", device_hash="dev-rs9", department_code="ED",
            actor=doc1, idempotency_key="qr-empty",
        )
    assert exc.value.code == "QUEUE_EMPTY_404"

    events = [e.payload_json for e in OutboxEvent.objects.all()]
    events += [e.payload_json for e in EventLog.objects.all()]
    blob = json.dumps(events, ensure_ascii=False)
    assert "隐私名字甲" not in blob and "PIIQ000001" not in blob
    assert QueueCallLog.objects.filter(ticket_id=t1["ticket_id"]).count() == 3
