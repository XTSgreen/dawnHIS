"""排班号源原子扣减、预占确认、退号与回收测试。"""

from datetime import timedelta

import pytest
from django.db.models import F
from django.utils import timezone

from apps.kernel import facade as kernel
from apps.kernel.models import OutboxEvent
from apps.patient_resource import facade
from apps.patient_resource.models import (
    DoctorSchedule, Encounter, QueueTicket, Registration, ScheduleSlot, SlotHold,
)
from .helpers import (
    future, make_department, make_encounter, make_identity_context, make_schedule, make_user, register_patient,
)


@pytest.mark.django_db(transaction=True)
def test_publish_schedule_validation_overlap_and_close():
    dep = make_department("ED")
    admin = make_user("sch_admin", "sys_admin", dep)
    doc = make_user("sch_doc", "outpatient_doc", dep)
    start = future(3600)
    end = start + timedelta(hours=2)
    with pytest.raises(kernel.DomainError) as exc:
        facade.publish_schedule(doc.pk, "ED", end, start, slots=[], actor=admin, idempotency_key="bad-range")
    assert exc.value.code == "SCHEDULE_INVALID_RANGE_422"
    with pytest.raises(kernel.DomainError) as exc:
        facade.publish_schedule(
            doc.pk, "ED", start, end,
            slots=[{"start_at": start, "end_at": end, "capacity": -1}],
            actor=admin, idempotency_key="bad-cap",
        )
    assert exc.value.code in {"INVALID_REQUEST_422", "SCHEDULE_INVALID_RANGE_422"}
    with pytest.raises(kernel.DomainError) as exc:
        facade.publish_schedule(
            "00000000-0000-0000-0000-000000000000", "ED", start, end,
            slots=[{"start_at": start, "end_at": end, "capacity": 1}],
            actor=admin, idempotency_key="bad-doc",
        )
    assert exc.value.code == "SCHEDULE_DOCTOR_INVALID_422"
    sched = make_schedule(admin, doc, "ED", capacity=2, key="pub-ok")
    assert sched["capacity"] == 2 and len(sched["slots"]) == 1
    with pytest.raises(kernel.DomainError) as exc:
        make_schedule(admin, doc, "ED", capacity=2, key="pub-overlap")
    assert exc.value.code == "SCHEDULE_OVERLAP_409"
    closed = facade.close_schedule(sched["schedule_id"], sched["version"], actor=admin, idempotency_key="close-1")
    assert closed["status"] == "CLOSED"
    with pytest.raises(kernel.DomainError) as exc:
        facade.close_schedule(sched["schedule_id"], closed["version"], actor=admin, idempotency_key="close-2")
    assert exc.value.code == "SCHEDULE_NOT_ACTIVE_409"
    # 已发布排班禁止删除（触发器）；模型层删除也受保护
    from django.db import DatabaseError, transaction
    with pytest.raises(DatabaseError):
        with transaction.atomic():
            DoctorSchedule.objects.filter(pk=sched["schedule_id"]).delete()


@pytest.mark.django_db(transaction=True)
def test_hold_book_idempotency_token_and_full_chain():
    dep = make_department("ED")
    admin = make_user("reg_admin", "sys_admin", dep)
    doc = make_user("reg_doc", "outpatient_doc", dep)
    patient = register_patient(admin, "REG000001")
    sched = make_schedule(admin, doc, "ED", capacity=1, key="reg-sched")
    slot_id = sched["slots"][0]["slot_id"]
    hold = facade.hold_slot(slot_id, patient["patient_id"], "SELF_SERVICE", 300, actor=admin,
                            idempotency_key="hold-1")
    assert hold["hold_token"] and hold["remaining"] == 0
    replay = facade.hold_slot(slot_id, patient["patient_id"], "SELF_SERVICE", 300, actor=admin,
                              idempotency_key="hold-1")
    assert replay["hold_id"] == hold["hold_id"] and "hold_token" not in replay
    # 同患者同排班防重
    sched2_slot = ScheduleSlot.objects.get(pk=slot_id)
    with pytest.raises(kernel.DomainError) as exc:
        facade.hold_slot(slot_id, patient["patient_id"], "STAFF", 300, actor=admin, idempotency_key="hold-2")
    assert exc.value.code in {"PATIENT_DUPLICATE_BOOKING_409", "QUOTA_EXHAUSTED_409"}
    # 伪造令牌拒绝
    with pytest.raises(kernel.DomainError) as exc:
        facade.book_registration(hold["hold_id"], "forged-token", actor=admin, idempotency_key="book-bad")
    assert exc.value.code == "HOLD_TOKEN_INVALID_403"
    reg = facade.book_registration(
        hold["hold_id"], hold["hold_token"], actor=admin, idempotency_key="book-ok"
    )
    assert reg["ticket_no"] == 1 and reg["status"] == "BOOKED"
    assert Encounter.objects.filter(pk=reg["encounter_id"]).exists()
    assert QueueTicket.objects.filter(pk=reg["ticket_id"], status="WAITING").exists()
    assert OutboxEvent.objects.filter(topic="RegistrationBooked").exists()
    assert QueueTicket.objects.get(pk=reg["ticket_id"]).priority == 0
    replay_book = facade.book_registration(
        hold["hold_id"], hold["hold_token"], actor=admin, idempotency_key="book-ok"
    )
    assert replay_book["registration_id"] == reg["registration_id"]
    # 已确认占位再次确认不同幂等键 -> REG_IDEMPOTENCY_409
    with pytest.raises(kernel.DomainError) as exc:
        facade.book_registration(hold["hold_id"], hold["hold_token"], actor=admin, idempotency_key="book-dup")
    assert exc.value.code == "REG_IDEMPOTENCY_409"
    # 容量缩到 used 以下拒绝
    slot_version = ScheduleSlot.objects.get(pk=slot_id).version
    with pytest.raises(kernel.DomainError) as exc:
        facade.adjust_slot_capacity(slot_id, 0, slot_version, actor=admin, idempotency_key="cap-shrink")
    assert exc.value.code == "CAPACITY_BELOW_USED_409"
    upgraded = facade.adjust_slot_capacity(slot_id, 2, slot_version, actor=admin, idempotency_key="cap-grow")
    assert upgraded["capacity"] == 2 and upgraded["used"] == 1
    # 退号释放号源并取消候诊票；重复取消幂等
    cancelled = facade.cancel_registration(reg["registration_id"], "行程变化", reg["version"], actor=admin,
                                           idempotency_key="cancel-1")
    assert cancelled["status"] == "CANCELLED" and cancelled["released"] is True
    assert QueueTicket.objects.get(pk=reg["ticket_id"]).status == "CANCELLED"
    assert ScheduleSlot.objects.get(pk=slot_id).used == 0
    again = facade.cancel_registration(reg["registration_id"], "重复", cancelled["version"], actor=admin,
                                       idempotency_key="cancel-2")
    assert again["already_cancelled"] is True and again["released"] is False


@pytest.mark.django_db(transaction=True)
def test_hold_expiry_release_and_quota_exhaustion():
    dep = make_department("ED")
    admin = make_user("exp_admin", "sys_admin", dep)
    doc = make_user("exp_doc", "outpatient_doc", dep)
    p1 = register_patient(admin, "EXP000001", name="甲")
    p2 = register_patient(admin, "EXP000002", name="乙")
    sched = make_schedule(admin, doc, "ED", capacity=1, key="exp-sched")
    slot_id = sched["slots"][0]["slot_id"]
    hold = facade.hold_slot(slot_id, p1["patient_id"], "STAFF", 120, actor=admin, idempotency_key="exp-hold")
    with pytest.raises(kernel.DomainError) as exc:
        facade.hold_slot(slot_id, p2["patient_id"], "STAFF", 120, actor=admin, idempotency_key="exp-hold2")
    assert exc.value.code == "QUOTA_EXHAUSTED_409"
    # 将过期时间置为过去，确认时返回 HOLD_EXPIRED_409 并释放号源
    SlotHold.objects.filter(pk=hold["hold_id"]).update(expires_at=timezone.now() - timedelta(seconds=1))
    with pytest.raises(kernel.DomainError) as exc:
        facade.book_registration(hold["hold_id"], hold["hold_token"], actor=admin, idempotency_key="exp-book")
    assert exc.value.code == "HOLD_EXPIRED_409"
    assert ScheduleSlot.objects.get(pk=slot_id).used == 0
    assert SlotHold.objects.get(pk=hold["hold_id"]).status == "EXPIRED"
    # 号源可被重新预占
    hold2 = facade.hold_slot(slot_id, p2["patient_id"], "STAFF", 120, actor=admin, idempotency_key="exp-hold3")
    assert hold2["hold_id"]
    # expire_holds 回收并重复执行幂等
    SlotHold.objects.filter(pk=hold2["hold_id"]).update(expires_at=timezone.now() - timedelta(seconds=1))
    result = facade.expire_holds(actor=facade.SYSTEM, idempotency_key="exp-worker-1")
    assert result["expired"] == 1
    result2 = facade.expire_holds(actor=facade.SYSTEM, idempotency_key="exp-worker-2")
    assert result2["expired"] == 0
    assert ScheduleSlot.objects.get(pk=slot_id).used == 0


@pytest.mark.django_db(transaction=True)
def test_self_service_hold_requires_identity_and_device(monkeypatch):
    dep = make_department("ED")
    admin = make_user("ss_admin", "sys_admin", dep)
    doc = make_user("ss_doc", "outpatient_doc", dep)
    sched = make_schedule(admin, doc, "ED", capacity=2, key="ss-sched")
    identity = make_identity_context(monkeypatch, identifier="SSH000001", name="自助患者", birth_date="1991-05-06",
                                     sex="F")
    actor = facade.verify_identity_token(identity["token"], identity["fingerprint"])
    created = facade.match_or_register_patient(
        [{"id_type": "PASSPORT", "issuer": "CN", "value": "SSH000001"}], "自助患者", "1991-05-06", "F",
        channel="SELF_SERVICE", actor=actor, idempotency_key="ss-reg",
    )
    identity2 = make_identity_context(monkeypatch, identifier="SSH000001", name="自助患者", birth_date="1991-05-06",
                                      sex="F", patient_id=created["patient_id"])
    actor2 = facade.verify_identity_token(identity2["token"], identity2["fingerprint"])
    hold = facade.hold_slot(sched["slots"][0]["slot_id"], created["patient_id"], "SELF_SERVICE", 120,
                            identity2["fingerprint"], actor=actor2, idempotency_key="ss-hold")
    assert "hold_token" in hold
    # 自助确认必须携带令牌
    with pytest.raises(kernel.DomainError) as exc:
        facade.book_registration(hold["hold_id"], actor=actor2, idempotency_key="ss-book-no-token")
    assert exc.value.code == "HOLD_TOKEN_INVALID_403"
    # 使用错误设备指纹的令牌无法解析/确认
    identity3 = make_identity_context(monkeypatch, identifier="SSH000001", name="自助患者", birth_date="1991-05-06",
                                      sex="F", patient_id=created["patient_id"], fingerprint="other-device")
    actor3 = facade.verify_identity_token(identity3["token"], identity3["fingerprint"])
    with pytest.raises(kernel.DomainError) as exc:
        facade.book_registration(hold["hold_id"], hold["hold_token"], actor=actor3,
                                 idempotency_key="ss-book-wrong-device")
    assert exc.value.code == "HOLD_TOKEN_INVALID_403"
    booked = facade.book_registration(hold["hold_id"], hold["hold_token"], actor=actor2,
                                      idempotency_key="ss-book-ok")
    assert booked["status"] == "BOOKED" and booked["payment_state"] == "PENDING"
    slots = facade.list_available_slots(department_code="ED", actor=admin)
    assert any(item["slot_id"] == sched["slots"][0]["slot_id"] and item["remaining"] == 1 for item in slots)


@pytest.mark.django_db(transaction=True)
def test_cancel_window_and_deferred_payment_policy():
    dep = make_department("ED")
    admin = make_user("cw_admin", "sys_admin", dep)
    doc = make_user("cw_doc", "outpatient_doc", dep)
    patient = register_patient(admin, "CW0000001")
    start = future(120)
    end = start + timedelta(hours=1)
    sched = facade.publish_schedule(
        doc.pk, "ED", start, end,
        slots=[{"start_at": start, "end_at": end, "capacity": 1}],
        room_id="R9", cancel_before_seconds=0, allow_deferred_payment=False,
        actor=admin, idempotency_key="cw-sched",
    )
    slot_id = sched["slots"][0]["slot_id"]
    hold = facade.hold_slot(slot_id, patient["patient_id"], "STAFF", 120, actor=admin, idempotency_key="cw-hold")
    with pytest.raises(kernel.DomainError) as exc:
        facade.book_registration(hold["hold_id"], hold["hold_token"], payment_state="DEFERRED",
                                 actor=admin, idempotency_key="cw-defer")
    assert exc.value.code == "DEFERRED_PAYMENT_NOT_ALLOWED_409"
    reg = facade.book_registration(hold["hold_id"], hold["hold_token"],
                                   actor=admin, idempotency_key="cw-book")
    assert reg["payment_state"] == "PENDING"
    Registration.objects.filter(pk=reg["registration_id"]).update(cancel_until=timezone.now() - timedelta(seconds=1))
    with pytest.raises(kernel.DomainError) as exc:
        facade.cancel_registration(reg["registration_id"], actor=admin, expected_version=reg["version"],
                                   idempotency_key="cw-cancel")
    assert exc.value.code == "CANCEL_WINDOW_CLOSED_409"
    assert ScheduleSlot.objects.get(pk=slot_id).used == 1


@pytest.mark.django_db(transaction=True)
def test_expired_slots_rejected_for_query_hold_and_confirm(monkeypatch):
    dep = make_department("ED")
    admin = make_user("ex_admin", "sys_admin", dep)
    doc = make_user("ex_doc", "outpatient_doc", dep)
    patient = register_patient(admin, "EXP900001")
    now = timezone.now()
    past = facade.publish_schedule(
        doc.pk, "ED", now - timedelta(hours=2), now - timedelta(hours=1),
        slots=[{"start_at": now - timedelta(hours=2), "end_at": now - timedelta(hours=1),
                "capacity": 2}],
        actor=admin, idempotency_key="expired-pub",
    )
    past_slot_id = past["slots"][0]["slot_id"]
    available = facade.list_available_slots(department_code="ED", actor=admin)
    assert all(item["slot_id"] != past_slot_id for item in available)
    with pytest.raises(kernel.DomainError) as exc:
        facade.hold_slot(past_slot_id, patient["patient_id"], "STAFF", 120, actor=admin,
                         idempotency_key="expired-hold")
    assert exc.value.code == "SLOT_EXPIRED_409"

    start = future(60)
    end = start + timedelta(minutes=5)
    sched = facade.publish_schedule(
        doc.pk, "ED", start, end,
        slots=[{"start_at": start, "end_at": end, "capacity": 1}],
        actor=admin, idempotency_key="expired-confirm-sched",
    )
    slot_id = sched["slots"][0]["slot_id"]
    hold = facade.hold_slot(slot_id, patient["patient_id"], "STAFF", 900, actor=admin,
                            idempotency_key="expired-confirm-hold")
    from apps.patient_resource.services import scheduling as scheduling_service

    after_window = end + timedelta(seconds=30)
    monkeypatch.setattr(scheduling_service, "db_now", lambda: after_window)
    with pytest.raises(kernel.DomainError) as exc:
        facade.book_registration(hold["hold_id"], hold["hold_token"], actor=admin,
                                 idempotency_key="expired-confirm-book")
    assert exc.value.code == "SLOT_EXPIRED_409"


@pytest.mark.django_db(transaction=True)
def test_future_appointment_cannot_be_called_before_checkin_and_window(monkeypatch):
    dep = make_department("ED")
    admin = make_user("fc_admin", "sys_admin", dep)
    doc = make_user("fc_doc", "outpatient_doc", dep)
    nurse = make_user("fc_nurse", "nurse", dep)
    patient = register_patient(admin, "FUT900001")
    sched = make_schedule(admin, doc, "ED", capacity=1, key="future-call-sched", offset=7200)
    slot_id = sched["slots"][0]["slot_id"]
    hold = facade.hold_slot(slot_id, patient["patient_id"], "STAFF", 120, actor=admin,
                            idempotency_key="future-call-hold")
    reg = facade.book_registration(hold["hold_id"], hold["hold_token"], actor=admin,
                                   idempotency_key="future-call-book")
    ticket = QueueTicket.objects.get(pk=reg["ticket_id"])
    assert ticket.checked_in_at is None
    with pytest.raises(kernel.DomainError) as exc:
        facade.call_next(doctor_id=doc.pk, room_id="R1", session_id="FC-S1", device_hash="fc-dev",
                         department_code="ED", actor=doc, idempotency_key="future-call-early")
    assert exc.value.code == "QUEUE_NOT_READY_409"
    from apps.patient_resource.services import queue as queue_service, queue_extras
    slot = ScheduleSlot.objects.get(pk=slot_id)
    in_window = slot.start_at + timedelta(minutes=10)
    monkeypatch.setattr(queue_service, "db_now", lambda: in_window)
    monkeypatch.setattr(queue_extras, "db_now", lambda: in_window)
    with pytest.raises(kernel.DomainError) as exc:
        facade.call_next(doctor_id=doc.pk, room_id="R1", session_id="FC-S2", device_hash="fc-dev",
                         department_code="ED", actor=doc, idempotency_key="future-call-no-checkin")
    assert exc.value.code == "QUEUE_NOT_READY_409"
    checked = facade.check_in_ticket(reg["ticket_id"], actor=admin, idempotency_key="future-checkin")
    assert checked["checked_in_at"] is not None
    called = facade.call_next(doctor_id=doc.pk, room_id="R1", session_id="FC-S3", device_hash="fc-dev",
                              department_code="ED", actor=doc, idempotency_key="future-call-ok")
    assert called["ticket_id"] == reg["ticket_id"]

    p2 = register_patient(admin, "EMG900001")
    sched2 = make_schedule(admin, doc, "ED", capacity=1, key="emg-triage-sched", offset=10800,
                           room="R2")
    hold2 = facade.hold_slot(sched2["slots"][0]["slot_id"], p2["patient_id"], "STAFF", 120,
                             actor=admin, idempotency_key="emg-triage-hold")
    booked = facade.book_registration(
        hold2["hold_id"], hold2["hold_token"], encounter_mode="EMERGENCY",
        actor=admin, idempotency_key="emg-triage-book",
    )
    assert booked["pending_triage"] is True and booked["ticket_id"] is None
    assert not QueueTicket.objects.filter(encounter_id=booked["encounter_id"]).exists()
    normal_vitals = {"gcs": 15, "spo2": 98, "sbp": 120, "hr": 80, "rr": 16, "temp": 36.8}
    triaged = facade.triage_patient(
        booked["encounter_id"], 2, normal_vitals, "胸痛", actor=nurse,
        idempotency_key="emg-triage-submit",
    )
    assert triaged["queue_ticket_id"]
    triage_ticket = QueueTicket.objects.get(pk=triaged["queue_ticket_id"])
    assert triage_ticket.status == "WAITING" and triage_ticket.ticket_no == booked["ticket_no"]
    assert triage_ticket.priority == 8 and triage_ticket.checked_in_at is not None
