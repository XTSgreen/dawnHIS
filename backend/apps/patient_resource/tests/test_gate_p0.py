"""患者资源安全闸门回归测试。"""

from datetime import timedelta
from uuid import uuid4

import pytest
from django.test import override_settings
from django.utils import timezone

from apps.kernel import facade as kernel
from apps.patient_resource import facade
from apps.patient_resource.models import (
    ActiveBedOccupancy, DischargeRecord, Encounter, QueueTicket, Registration, TriageRecord,
)
from .helpers import (
    STRONG, future, make_bed, make_department, make_encounter, make_identity_context, make_schedule,
    make_user, register_patient,
)

RED = {"gcs": 7, "spo2": 88, "sbp": 60, "hr": 140, "rr": 30, "temp": 36.5}
NORMAL = {"gcs": 15, "spo2": 98, "sbp": 120, "hr": 80, "rr": 16, "temp": 36.8}


@pytest.mark.django_db(transaction=True)
def test_p0_1_idor_facade_and_attending_validation():
    ed, opd = make_department("ED"), make_department("OPD", "门诊")
    admin = make_user("p01_admin", "sys_admin", ed)
    ed_doc = make_user("p01_eddoc", "outpatient_doc", ed)
    opd_doc = make_user("p01_opddoc", "outpatient_doc", opd)
    nurse = make_user("p01_nurse", "nurse", ed)
    patient = register_patient(admin, "P01000001")
    pid = patient["patient_id"]
    make_encounter(admin, pid, "ED", mode="EMERGENCY", key="p01-ed")

    assert not hasattr(facade, "create_patient") and not hasattr(facade, "mark_merged")
    with pytest.raises(kernel.DomainError) as exc:
        facade.get_patient(pid, actor=opd_doc)
    assert exc.value.code == "FORBIDDEN_403"
    with pytest.raises(kernel.DomainError) as exc:
        facade.create_encounter(pid, "OPD", attending_id=opd_doc.pk, actor=opd_doc,
                                idempotency_key="p01-idor")
    assert exc.value.code == "FORBIDDEN_403"
    with pytest.raises(kernel.DomainError) as exc:
        facade.create_encounter(pid, "ED", status="IN_CONSULTATION", actor=admin,
                                idempotency_key="p01-status")
    assert exc.value.code == "ENCOUNTER_STATUS_INVALID_422"
    with pytest.raises(kernel.DomainError) as exc:
        facade.create_encounter(pid, "ED", attending_id=nurse.pk, actor=admin, idempotency_key="p01-att-nurse")
    assert exc.value.code == "ATTENDING_INVALID_422"
    with pytest.raises(kernel.DomainError) as exc:
        facade.create_encounter(pid, "ED", attending_id=opd_doc.pk, actor=admin, idempotency_key="p01-att-dept")
    assert exc.value.code == "ATTENDING_INVALID_422"
    bed = make_bed("ED", "P011")
    with pytest.raises(kernel.DomainError) as exc:
        facade.admit_to_bed(pid, bed.pk, actor=opd_doc, idempotency_key="p01-admit-idor")
    assert exc.value.code == "FORBIDDEN_403"
    assert Encounter.objects.filter(patient_id=pid, department_code="OPD").count() == 0
    created = facade.create_encounter(pid, "ED", status="PLANNED", attending_id=ed_doc.pk, actor=admin,
                                      idempotency_key="p01-ok")
    assert created["status"] == "PLANNED"


@pytest.mark.django_db(transaction=True)
def test_p0_2_green_channel_consume_boundaries():
    ed, opd = make_department("ED"), make_department("OPD", "门诊")
    admin = make_user("p02_admin", "sys_admin", ed)
    nurse = make_user("p02_nurse", "nurse", ed)
    opd_nurse = make_user("p02_opd_nurse", "nurse", opd)
    front = make_user("p02_front", "front_desk", ed)
    approver = make_user("p02_appr", "ops_director", ed)
    patient = register_patient(admin, "P02000001")
    enc = make_encounter(admin, patient["patient_id"], "ED", mode="EMERGENCY", key="p02-enc")
    enc_id = enc["encounter_id"]
    req = facade.request_green_channel(enc_id, "胸痛", ["lab", "registration"], expected_duration_seconds=900,
                                       actor=nurse, idempotency_key="p02-req")
    with override_settings(PATIENT_ED_APPROVERS=[str(approver.pk)]):
        appr = facade.approve_green_channel(req["approval_id"], "APPROVED", password=STRONG,
                                            expected_version=req["version"], actor=approver,
                                            idempotency_key="p02-appr")
    grant = facade.activate_green_channel(req["approval_id"], expected_version=appr["version"], actor=nurse,
                                          idempotency_key="p02-act")
    target = str(uuid4())
    with pytest.raises(kernel.DomainError) as exc:
        facade.consume_green_channel(grant["grant_id"], "lab", target, encounter_id=enc_id,
                                     actor=opd_nurse, idempotency_key="p02-cross-dept")
    assert exc.value.code == "FORBIDDEN_403"
    with pytest.raises(kernel.DomainError):
        facade.consume_green_channel(grant["grant_id"], "lab", target, actor=nurse,
                                     idempotency_key="p02-no-enc")
    with pytest.raises(kernel.DomainError) as exc:
        facade.consume_green_channel(grant["grant_id"], "lab", target, encounter_id=str(uuid4()),
                                     actor=nurse, idempotency_key="p02-wrong-enc")
    assert exc.value.code == "GREEN_PATIENT_MISMATCH_409"
    used = facade.consume_green_channel(grant["grant_id"], "lab", target, encounter_id=enc_id,
                                        consumed_by=str(approver.pk), actor=nurse, idempotency_key="p02-spoof-by")
    assert used["consumed_by"] == str(nurse.pk)
    with pytest.raises(kernel.DomainError) as exc:
        facade.consume_green_channel(grant["grant_id"], "registration", str(uuid4()), encounter_id=enc_id,
                                     actor=nurse, idempotency_key="p02-missing-target")
    assert exc.value.code == "NOT_FOUND_404"
    with pytest.raises(kernel.DomainError) as exc:
        facade.consume_green_channel(grant["grant_id"], "registration", str(uuid4()), encounter_id=enc_id,
                                     actor=front, idempotency_key="p02-missing-target-2")
    assert exc.value.code == "NOT_FOUND_404"


@pytest.mark.django_db(transaction=True)
def test_p0_3_discharge_auth_and_nurse_precheck():
    ed, opd = make_department("ED"), make_department("OPD", "门诊")
    admin = make_user("p03_admin", "sys_admin", ed)
    ipd = make_user("p03_ipd", "inpatient_doc", ed)
    other_ipd = make_user("p03_ipd_opd", "inpatient_doc", opd)
    opd_doc = make_user("p03_opd", "outpatient_doc", ed)
    nurse = make_user("p03_nurse", "nurse", ed)
    ops = make_user("p03_ops", "ops_director", ed)
    front = make_user("p03_front", "front_desk", ed)
    patient = register_patient(admin, "P03000001")
    enc = make_encounter(admin, patient["patient_id"], "ED", mode="INPATIENT", key="p03-enc")
    bed = make_bed("ED", "P031")
    occ = facade.admit_to_bed(patient["patient_id"], bed.pk, enc["encounter_id"], actor=ipd,
                              idempotency_key="p03-admit")
    for actor, key in ((nurse, "p03-n"), (opd_doc, "p03-od"), (admin, "p03-ad"), (ops, "p03-op"),
                       (front, "p03-f"), (other_ipd, "p03-oi")):
        with pytest.raises(kernel.DomainError) as exc:
            facade.discharge_patient(occ["occupancy_id"], "HOME", expected_version=occ["version"],
                                     actor=actor, idempotency_key=key)
        assert exc.value.code == "FORBIDDEN_403"
    pre = facade.precheck_discharge(occ["occupancy_id"], actor=nurse)
    assert pre["ready"] is True and pre["read_only"] is True
    assert Encounter.objects.get(pk=enc["encounter_id"]).status == "ACTIVE"
    assert DischargeRecord.objects.count() == 0
    done = facade.discharge_patient(occ["occupancy_id"], "HOME", expected_version=occ["version"], actor=ipd,
                                    idempotency_key="p03-ok")
    assert done["encounter_status"] == "DISCHARGED" and done["status"] == "RELEASED"


@pytest.mark.django_db(transaction=True)
def test_p0_4_close_encounter_workflow_guards():
    ed = make_department("ED")
    admin = make_user("p04_admin", "sys_admin", ed)
    doc = make_user("p04_doc", "outpatient_doc", ed)
    nurse = make_user("p04_nurse", "nurse", ed)
    p1 = register_patient(admin, "P04000001")
    enc = make_encounter(admin, p1["patient_id"], "ED", mode="INPATIENT", key="p04-enc")
    enc_id = enc["encounter_id"]
    with pytest.raises(kernel.DomainError) as exc:
        facade.close_encounter(enc_id, status="DISCHARGED", expected_version=enc["version"], actor=admin,
                               idempotency_key="p04-dis")
    assert exc.value.code == "DISCHARGE_MUST_USE_WORKFLOW_409"
    bed = make_bed("ED", "P041")
    facade.reserve_bed(bed.pk, p1["patient_id"], enc_id, actor=admin, idempotency_key="p04-res")
    with pytest.raises(kernel.DomainError) as exc:
        facade.close_encounter(enc_id, status="CLOSED", expected_version=enc["version"], actor=admin,
                               idempotency_key="p04-bed")
    assert exc.value.code == "ENCOUNTER_HAS_ACTIVE_BED_409"

    p2 = register_patient(admin, "P04000002")
    enc2 = make_encounter(admin, p2["patient_id"], "ED", key="p04-enc2")
    t2 = facade.enqueue_ticket(enc2["encounter_id"], department_code="ED", actor=admin,
                               idempotency_key="p04-enq2")
    closed = facade.close_encounter(enc2["encounter_id"], status="CLOSED", expected_version=enc2["version"],
                                    actor=admin, idempotency_key="p04-close2")
    assert closed["status"] == "CLOSED"
    assert QueueTicket.objects.get(pk=t2["ticket_id"]).status == "CANCELLED"

    p3 = register_patient(admin, "P04000003")
    enc3 = make_encounter(admin, p3["patient_id"], "ED", key="p04-enc3")
    facade.enqueue_ticket(enc3["encounter_id"], department_code="ED", actor=admin,
                          idempotency_key="p04-enq3")
    facade.call_next(doctor_id=doc.pk, room_id="R1", session_id="P04S", device_hash="p04-dev",
                     department_code="ED", actor=doc, idempotency_key="p04-call")
    with pytest.raises(kernel.DomainError) as exc:
        facade.close_encounter(enc3["encounter_id"], status="CLOSED", expected_version=enc3["version"],
                               actor=admin, idempotency_key="p04-active-ticket")
    assert exc.value.code == "ENCOUNTER_HAS_ACTIVE_TICKET_409"
    assert nurse.pk


@pytest.mark.django_db(transaction=True)
def test_p0_5_closed_encounter_cannot_call_or_accept():
    ed = make_department("ED")
    admin = make_user("p05_admin", "sys_admin", ed)
    doc = make_user("p05_doc", "outpatient_doc", ed)
    p1 = register_patient(admin, "P05000001")
    enc1 = make_encounter(admin, p1["patient_id"], "ED", key="p05-enc1")
    facade.enqueue_ticket(enc1["encounter_id"], department_code="ED", actor=admin,
                          idempotency_key="p05-enq1")
    called = facade.call_next(doctor_id=doc.pk, room_id="R1", session_id="P05S", device_hash="p05-dev",
                              department_code="ED", actor=doc, idempotency_key="p05-call")
    # 数据库触发器阻止带 CALLED 票据直接关闭就诊；此处仅构造历史遗留矛盾状态以验证服务层防线。
    QueueTicket.objects.filter(pk=called["ticket_id"]).update(status="WAITING")
    Encounter.objects.filter(pk=enc1["encounter_id"]).update(status="CLOSED", ended_at=timezone.now())
    QueueTicket.objects.filter(pk=called["ticket_id"]).update(status="CALLED")
    with pytest.raises(kernel.DomainError) as exc:
        facade.accept_ticket(called["ticket_id"], called["lease_token"], called["version"], session_id="P05S",
                             device_hash="p05-dev", actor=doc, idempotency_key="p05-accept")
    assert exc.value.code == "ENCOUNTER_NOT_ACTIVE_409"
    assert QueueTicket.objects.get(pk=called["ticket_id"]).status == "CALLED"

    p2 = register_patient(admin, "P05000002")
    enc2 = make_encounter(admin, p2["patient_id"], "ED", key="p05-enc2")
    facade.enqueue_ticket(enc2["encounter_id"], department_code="ED", actor=admin,
                          idempotency_key="p05-enq2")
    Encounter.objects.filter(pk=enc2["encounter_id"]).update(status="CLOSED", ended_at=timezone.now())
    with pytest.raises(kernel.DomainError) as exc:
        facade.call_next(doctor_id=doc.pk, room_id="R2", session_id="P05S2", device_hash="p05-dev2",
                         department_code="ED", actor=doc, idempotency_key="p05-call2")
    assert exc.value.code == "ENCOUNTER_NOT_ACTIVE_409"


@pytest.mark.django_db(transaction=True)
def test_p0_6_retriage_downgrade_requires_independent_reviewer():
    ed, opd = make_department("ED"), make_department("OPD", "门诊")
    admin = make_user("p06_admin", "sys_admin", ed)
    doc1 = make_user("p06_doc1", "outpatient_doc", ed)
    doc2 = make_user("p06_doc2", "outpatient_doc", ed)
    other_doc = make_user("p06_other", "outpatient_doc", opd)
    nurse = make_user("p06_nurse", "nurse", ed)
    patient = register_patient(admin, "P06000001")
    enc = make_encounter(admin, patient["patient_id"], "ED", mode="EMERGENCY", key="p06-enc")
    tri = facade.triage_patient(enc["encounter_id"], 1, RED, "胸痛", actor=doc1, idempotency_key="p06-tri")
    for kwargs, key in (
        ({"reviewer_id": None, "reviewer_password": None}, "p06-no-rev"),
        ({"reviewer_id": doc1.pk, "reviewer_password": STRONG}, "p06-self"),
        ({"reviewer_id": nurse.pk, "reviewer_password": STRONG}, "p06-nurse"),
        ({"reviewer_id": other_doc.pk, "reviewer_password": STRONG}, "p06-other-dept"),
        ({"reviewer_id": doc2.pk, "reviewer_password": "bad"}, "p06-bad-pwd"),
    ):
        with pytest.raises(kernel.DomainError) as exc:
            facade.re_triage(tri["triage_id"], 5, NORMAL, "", "PII降级原因", expected_version=tri["version"],
                             actor=doc1, idempotency_key=key, **kwargs)
        assert exc.value.code == "TRIAGE_DOWNGRADE_FORBIDDEN_409"
    ok = facade.re_triage(tri["triage_id"], 5, NORMAL, "", "医师复核降级", expected_version=tri["version"],
                          reviewer_id=doc2.pk, reviewer_password=STRONG, actor=doc1, idempotency_key="p06-ok")
    assert ok["downgraded"] is True and str(ok["reviewed_by"]) == str(doc2.pk)
    from apps.kernel.models import AuditLog
    audit = AuditLog.objects.filter(action="re_triage").order_by("-seq").first()
    assert audit and audit.detail_json["reason_hash"] and "PII降级原因" not in str(audit.detail_json)


@pytest.mark.django_db(transaction=True)
def test_p0_7_emergency_triage_and_server_priority():
    ed = make_department("ED")
    admin = make_user("p07_admin", "sys_admin", ed)
    doc = make_user("p07_doc", "outpatient_doc", ed)
    nurse = make_user("p07_nurse", "nurse", ed)
    front = make_user("p07_front", "front_desk", ed)
    p1 = register_patient(admin, "P07000001")
    enc = make_encounter(admin, p1["patient_id"], "ED", mode="EMERGENCY", key="p07-enc")
    with pytest.raises(kernel.DomainError) as exc:
        facade.enqueue_ticket(enc["encounter_id"], department_code="ED", actor=front,
                              idempotency_key="p07-no-tri")
    assert exc.value.code == "TRIAGE_REQUIRED_409"
    with pytest.raises(kernel.DomainError) as exc:
        facade.enqueue_ticket(enc["encounter_id"], department_code="ED", priority=9, actor=front,
                              idempotency_key="p07-client-priority")
    assert exc.value.code == "PRIORITY_CLIENT_FORBIDDEN_422"

    p2 = register_patient(admin, "P07000002")
    sched = make_schedule(admin, doc, "ED", capacity=2, key="p07-sched")
    slot_id = sched["slots"][0]["slot_id"]
    hold = facade.hold_slot(slot_id, p2["patient_id"], "STAFF", 300, actor=admin, idempotency_key="p07-hold")
    book = facade.book_registration(hold["hold_id"], hold["hold_token"], encounter_mode="EMERGENCY",
                                    actor=admin, idempotency_key="p07-book")
    assert book["pending_triage"] is True and book["ticket_id"] is None
    assert not QueueTicket.objects.filter(encounter_id=book["encounter_id"], status="WAITING").exists()
    tri = facade.triage_patient(book["encounter_id"], 5, RED, actor=nurse, idempotency_key="p07-tri")
    assert tri["level"] == 1 and tri["queue_ticket_id"]
    ticket = QueueTicket.objects.get(pk=tri["queue_ticket_id"])
    assert ticket.status == "WAITING" and ticket.priority == 9


@pytest.mark.django_db(transaction=True)
def test_p0_8_schedule_management_and_read_scope(monkeypatch):
    ed, opd = make_department("ED"), make_department("OPD", "门诊")
    admin = make_user("p08_admin", "sys_admin", ed)
    ed_doc = make_user("p08_eddoc", "outpatient_doc", ed)
    opd_doc = make_user("p08_opddoc", "outpatient_doc", opd)
    front = make_user("p08_front", "front_desk", ed)
    nurse = make_user("p08_nurse", "nurse", ed)
    ops = make_user("p08_ops", "ops_director", ed)
    start = future(7200)
    end = start + timedelta(hours=1)
    with pytest.raises(kernel.DomainError) as exc:
        facade.publish_schedule(ed_doc.pk, "ED", start, end, actor=front, idempotency_key="p08-front")
    assert exc.value.code == "FORBIDDEN_403"
    with pytest.raises(kernel.DomainError) as exc:
        facade.publish_schedule(ed_doc.pk, "ED", start, end, actor=nurse, idempotency_key="p08-nurse")
    assert exc.value.code == "FORBIDDEN_403"
    ops_opd = facade.publish_schedule(opd_doc.pk, "OPD", start + timedelta(hours=6),
                                      end + timedelta(hours=6), capacity=1, actor=ops,
                                      idempotency_key="p08-ops-dept")
    assert ops_opd["status"] == "PUBLISHED"
    with pytest.raises(kernel.DomainError) as exc:
        facade.publish_schedule(opd_doc.pk, "ED", start, end, actor=admin, idempotency_key="p08-doc-dept")
    assert exc.value.code == "SCHEDULE_DOCTOR_INVALID_422"
    with override_settings(PATIENT_SCHEDULE_MANAGERS=[str(front.pk)]):
        ok = facade.publish_schedule(ed_doc.pk, "ED", start, end, capacity=1, actor=front,
                                     idempotency_key="p08-mgr")
    assert ok["status"] == "PUBLISHED"
    opd_sched = facade.publish_schedule(opd_doc.pk, "OPD", start + timedelta(hours=2),
                                        end + timedelta(hours=2), capacity=1, actor=admin,
                                        idempotency_key="p08-opd")
    ed_sched = facade.publish_schedule(ed_doc.pk, "ED", start + timedelta(hours=3),
                                       end + timedelta(hours=3), capacity=1, actor=admin,
                                       idempotency_key="p08-ed")
    assert [s["schedule_id"] for s in facade.list_schedules(actor=opd_doc)] == [
        opd_sched["schedule_id"], ops_opd["schedule_id"],
    ]
    with pytest.raises(kernel.DomainError) as exc:
        facade.list_schedules(department_code="ED", actor=opd_doc)
    assert exc.value.code == "FORBIDDEN_403"
    with pytest.raises(kernel.DomainError) as exc:
        facade.list_available_slots(department_code="ED", actor=opd_doc)
    assert exc.value.code == "FORBIDDEN_403"
    with pytest.raises(kernel.DomainError) as exc:
        facade.get_schedule(ed_sched["schedule_id"], actor=opd_doc)
    assert exc.value.code == "FORBIDDEN_403"
    identity = make_identity_context(monkeypatch, identifier="P08SELF01", name="自助", birth_date="1990-01-01")
    self_actor = facade.verify_identity_token(identity["token"], identity["fingerprint"])
    public_slots = facade.list_available_slots(actor=self_actor)
    assert public_slots and all(
        not ({"used", "capacity", "version", "room_id", "doctor_id", "status"} & set(item))
        for item in public_slots
    )
    assert not ActiveBedOccupancy.objects.exists() and not Registration.objects.exists()
    assert not TriageRecord.objects.exists()
