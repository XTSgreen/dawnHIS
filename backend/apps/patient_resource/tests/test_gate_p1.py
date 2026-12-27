"""患者资源权限与分诊边界回归测试。"""

import json
from datetime import timedelta
from uuid import uuid4

import pytest
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.kernel import facade as kernel
from apps.kernel.models import AuditLog, EventLog, OutboxEvent
from apps.patient_resource import facade
from apps.patient_resource.models import (
    ActiveBedOccupancy, Encounter, Patient, QueueTicket, Registration, SlotHold, TriageRecord,
)
from .helpers import (
    STRONG, future, make_bed, make_department, make_encounter, make_schedule, make_user, register_patient,
)

RED = {"gcs": 7, "spo2": 88, "sbp": 60, "hr": 140, "rr": 30, "temp": 36.5}
NORMAL = {"gcs": 15, "spo2": 98, "sbp": 120, "hr": 80, "rr": 16, "temp": 36.8}


def _all_log_text():
    rows = [json.dumps(x, ensure_ascii=False, default=str) for x in AuditLog.objects.values_list("detail_json", flat=True)]
    rows += [json.dumps(x, ensure_ascii=False, default=str) for x in EventLog.objects.values_list("payload_json", flat=True)]
    rows += [json.dumps(x, ensure_ascii=False, default=str) for x in OutboxEvent.objects.values_list("payload_json", flat=True)]
    return "\n".join(rows)


@pytest.mark.django_db(transaction=True)
def test_p1_3_p1_4_snapshots_and_reason_pii_redaction():
    ed = make_department("ED")
    admin = make_user("p13_admin", "sys_admin", ed)
    ipd = make_user("p13_ipd", "inpatient_doc", ed)
    mra = make_user("p13_mra", "sys_admin", ed)
    reviewer = make_user("p13_rev", "sys_admin", ed)
    p1 = register_patient(admin, "P13000001", name="张三隐私")
    p2 = register_patient(admin, "P13000002", name="李四隐私")
    src = Patient.objects.get(pk=p1["patient_id"])
    src_identifier = src.patientidentifier_set.first()
    src_identifier.delete()
    from apps.patient_resource.models import PatientIdentifier
    kind, issuer, normalized = facade.normalize_identifier("PHONE", "13800001234", "")
    PatientIdentifier.objects.create(
        patient=src, id_type=kind, issuer=issuer,
        normalized_hash=facade.identifier_hash(kind, issuer, normalized), value_enc=b"x",
    )
    with override_settings(PATIENT_MEDICAL_RECORDS_ADMINS=[str(mra.pk)], PATIENT_MPI_REVIEWERS=[str(reviewer.pk)]):
        req = facade.request_merge(p1["patient_id"], p2["patient_id"], "张三隐私 11010519491231002X 13800001234",
                                   actor=mra, idempotency_key="p13-merge-req")
        applied = facade.approve_merge(req["merge_request_id"], STRONG, expected_version=req["version"],
                                       actor=reviewer, idempotency_key="p13-merge-ok")
    assert applied["status"] == "APPLIED"
    audit = AuditLog.objects.filter(action="approve_merge").order_by("-seq").first()
    assert audit.detail_json["before"]["source_status"] == "ACTIVE"
    assert audit.detail_json["after"]["source_status"] == "MERGED_REDIRECT"
    assert audit.detail_json["before_hash"] and audit.detail_json["after_hash"]

    enc = make_encounter(admin, p2["patient_id"], "ED", mode="INPATIENT", key="p13-enc")
    bed1, bed2 = make_bed("ED", "M1"), make_bed("ED", "M2")
    occ = facade.admit_to_bed(p2["patient_id"], bed1.pk, enc["encounter_id"], actor=ipd,
                              idempotency_key="p13-admit")
    facade.transfer_bed(occ["occupancy_id"], bed2.pk, "患者李四隐私 11010519491231002X 13800001234",
                        occ["version"], actor=ipd, idempotency_key="p13-transfer")
    blob = _all_log_text()
    for secret in ("张三隐私", "李四隐私", "11010519491231002X", "13800001234"):
        assert secret not in blob
    transfer_audit = AuditLog.objects.filter(action="transfer_bed").order_by("-seq").first()
    assert transfer_audit.detail_json["before"]["source_bed_id"] and transfer_audit.detail_json["after"]["target_bed_id"]
    assert transfer_audit.detail_json["reason_hash"] and "reason" not in transfer_audit.detail_json
    transfer_outbox = OutboxEvent.objects.filter(topic="BedTransferred").order_by("-id").first()
    assert transfer_outbox and "reason" not in transfer_outbox.payload_json


@pytest.mark.django_db(transaction=True)
def test_p1_5_p1_6_queue_session_version_binding():
    ed = make_department("ED")
    admin = make_user("p15_admin", "sys_admin", ed)
    doc = make_user("p15_doc", "outpatient_doc", ed)
    p1 = register_patient(admin, "P15000001")
    enc = make_encounter(admin, p1["patient_id"], "ED", key="p15-enc")
    facade.enqueue_ticket(enc["encounter_id"], department_code="ED", actor=admin, idempotency_key="p15-enq")
    for session, device in (("", "dev"), ("S", ""), ("  ", "dev")):
        with pytest.raises(kernel.DomainError) as exc:
            facade.call_next(doctor_id=doc.pk, room_id="R1", session_id=session, device_hash=device,
                             department_code="ED", actor=doc, idempotency_key=f"p15-bad-{session}-{device}")
        assert exc.value.status_code == 422
    called = facade.call_next(doctor_id=doc.pk, room_id="R1", session_id="P15S", device_hash="p15-dev",
                              department_code="ED", actor=doc, idempotency_key="p15-call")
    for session, device in (("", "p15-dev"), ("P15S", "")):
        with pytest.raises(kernel.DomainError) as exc:
            facade.accept_ticket(called["ticket_id"], called["lease_token"], called["version"],
                                 session_id=session, device_hash=device, actor=doc,
                                 idempotency_key=f"p15-acc-bad-{session}-{device}")
        assert exc.value.status_code == 422
    with pytest.raises(kernel.DomainError) as exc:
        facade.accept_ticket(called["ticket_id"], called["lease_token"], None, session_id="P15S",
                             device_hash="p15-dev", actor=doc, idempotency_key="p15-acc-no-ver")
    assert exc.value.code == "IF_MATCH_REQUIRED_428"
    accepted = facade.accept_ticket(called["ticket_id"], called["lease_token"], called["version"],
                                    session_id="P15S", device_hash="p15-dev", actor=doc,
                                    idempotency_key="p15-accept")
    with pytest.raises(kernel.DomainError) as exc:
        facade.complete_ticket(called["ticket_id"], None, actor=doc, idempotency_key="p15-comp-no-ver")
    assert exc.value.code == "IF_MATCH_REQUIRED_428"
    done = facade.complete_ticket(called["ticket_id"], accepted["version"], actor=doc,
                                  idempotency_key="p15-complete")
    assert done["status"] == "COMPLETED"

    # HTTP 弱 ETag 与缺失 If-Match
    enc2 = make_encounter(admin, p1["patient_id"], "ED", key="p15-enc2")
    client = APIClient()
    client.force_authenticate(admin)
    weak = client.post(f"/api/v3/patient-resource/encounters/{enc2['encounter_id']}/close",
                       {"status": "CLOSED"}, format="json", HTTP_IF_MATCH="W/\"0\"",
                       HTTP_IDEMPOTENCY_KEY="p15-weak")
    assert weak.status_code == 422
    missing = client.post(f"/api/v3/patient-resource/encounters/{enc2['encounter_id']}/close",
                          {"status": "CLOSED"}, format="json", HTTP_IDEMPOTENCY_KEY="p15-missing")
    assert missing.status_code == 428 and missing.json()["code"] == "IF_MATCH_REQUIRED_428"


@pytest.mark.django_db(transaction=True)
def test_p1_7_recall_admit_creates_dedicated_encounter_atomically():
    ed = make_department("ED")
    admin = make_user("p17_admin", "sys_admin", ed)
    ipd = make_user("p17_ipd", "inpatient_doc", ed)
    p1 = register_patient(admin, "P17000001")
    enc = make_encounter(admin, p1["patient_id"], "ED", mode="INPATIENT", key="p17-enc")
    bed1, bed2, broken = make_bed("ED", "R1"), make_bed("ED", "R2"), make_bed("ED", "R3")
    occ = facade.admit_to_bed(p1["patient_id"], bed1.pk, enc["encounter_id"], actor=ipd,
                              idempotency_key="p17-admit")
    facade.discharge_patient(occ["occupancy_id"], "HOME", expected_version=occ["version"], actor=ipd,
                             idempotency_key="p17-disch")
    recall = facade.create_discharge_recall(enc["encounter_id"], "复诊", actor=ipd, idempotency_key="p17-recall")
    other = make_encounter(admin, p1["patient_id"], "ED", mode="INPATIENT", key="p17-other")
    with pytest.raises(kernel.DomainError) as exc:
        facade.recall_admit(recall["recall_id"], bed2.pk, new_encounter_id=other["encounter_id"],
                            actor=ipd, idempotency_key="p17-bind-other")
    assert exc.value.code == "RECALL_ENCOUNTER_INVALID_422"
    broken.status = "MAINTENANCE"
    broken.save(update_fields=["status"])
    before_count = Encounter.objects.count()
    with pytest.raises(kernel.DomainError) as exc:
        facade.recall_admit(recall["recall_id"], broken.pk, actor=ipd, idempotency_key="p17-fail")
    assert exc.value.code == "BED_OUT_OF_SERVICE_409"
    assert Encounter.objects.count() == before_count
    ok = facade.recall_admit(recall["recall_id"], bed2.pk, actor=ipd, idempotency_key="p17-ok")
    new_enc = Encounter.objects.get(pk=ok["new_encounter_id"])
    assert str(new_enc.previous_encounter_id) == enc["encounter_id"]
    assert Encounter.objects.count() == before_count + 1


@pytest.mark.django_db(transaction=True)
def test_p1_8_starvation_full_sort_beyond_200():
    ed = make_department("ED")
    admin = make_user("p18_admin", "sys_admin", ed)
    doc = make_user("p18_doc", "outpatient_doc", ed)
    old_patient = register_patient(admin, "P18000001")
    enc_old = make_encounter(admin, old_patient["patient_id"], "ED", key="p18-enc-old")
    old_ticket = facade.enqueue_ticket(enc_old["encounter_id"], department_code="ED", actor=admin,
                                       idempotency_key="p18-old")
    QueueTicket.objects.filter(pk=old_ticket["ticket_id"]).update(
        enqueued_at=timezone.now() - timedelta(minutes=45),
    )
    many_patient = register_patient(admin, "P18000002")
    now = timezone.now()
    encounters = Encounter.objects.bulk_create([
        Encounter(patient_id=many_patient["patient_id"], department_code="ED", mode="OUTPATIENT",
                  status="ACTIVE", started_at=now)
        for _ in range(205)
    ])
    QueueTicket.objects.bulk_create([
        QueueTicket(encounter=enc, patient_id=many_patient["patient_id"], department_code="ED",
                    ticket_no=idx + 1, priority=9, enqueued_at=now, status="WAITING")
        for idx, enc in enumerate(encounters)
    ])
    picked = facade.call_next(doctor_id=doc.pk, room_id="R1", session_id="P18S", device_hash="p18-dev",
                              department_code="ED", actor=doc, idempotency_key="p18-call")
    assert picked["ticket_id"] == old_ticket["ticket_id"]


@pytest.mark.django_db(transaction=True)
def test_p1_10_expire_workers_system_only_and_db_clock():
    ed = make_department("ED")
    admin = make_user("p110_admin", "sys_admin", ed)
    for name in ("expire_holds", "expire_queue_leases", "expire_green_channels",
                 "expire_bed_reservations", "expire_recalls"):
        with pytest.raises(kernel.DomainError) as exc:
            getattr(facade, name)(actor=admin, idempotency_key=f"p110-{name}")
        assert exc.value.code == "FORBIDDEN_403"
    with pytest.raises(kernel.DomainError) as exc:
        facade.expire_holds(actor=facade.SYSTEM, now=timezone.now() + timedelta(hours=1),
                            idempotency_key="p110-now-arg")
    assert exc.value.code == "INVALID_REQUEST_422"


@pytest.mark.django_db(transaction=True)
def test_p1_11_payment_state_trust_boundaries():
    ed = make_department("ED")
    admin = make_user("p111_admin", "sys_admin", ed)
    doc = make_user("p111_doc", "outpatient_doc", ed)
    nurse = make_user("p111_nurse", "nurse", ed)
    approver = make_user("p111_appr", "ops_director", ed)
    start = future(7200)
    end = start + timedelta(hours=1)

    def book_hold(tag, patient, *, allow_deferred=False, capacity=1):
        offset = timedelta(hours=3 * int(tag))
        s_start, s_end = start + offset, end + offset
        sched = facade.publish_schedule(
            doc.pk, "ED", s_start, s_end,
            slots=[{"start_at": s_start, "end_at": s_end, "capacity": capacity}],
            allow_deferred_payment=allow_deferred, actor=admin, idempotency_key=f"p111-sched-{tag}",
        )
        slot_id = sched["slots"][0]["slot_id"]
        return facade.hold_slot(slot_id, patient["patient_id"], "STAFF", 300, actor=admin,
                                idempotency_key=f"p111-hold-{tag}")

    p1 = register_patient(admin, "P11100001")
    hold1 = book_hold("1", p1)
    for state in ("VERIFIED", "WAIVED"):
        with pytest.raises(kernel.DomainError) as exc:
            facade.book_registration(hold1["hold_id"], hold1["hold_token"], payment_state=state,
                                     actor=admin, idempotency_key=f"p111-forbid-{state}")
        assert exc.value.code == "PAYMENT_STATE_FORBIDDEN_403"
    reg1 = facade.book_registration(hold1["hold_id"], hold1["hold_token"], actor=admin,
                                    idempotency_key="p111-pending")
    assert reg1["payment_state"] == "PENDING"

    p2 = register_patient(admin, "P11100002")
    hold2 = book_hold("2", p2, allow_deferred=True)
    reg2 = facade.book_registration(hold2["hold_id"], hold2["hold_token"], actor=admin,
                                    idempotency_key="p111-deferred")
    assert reg2["payment_state"] == "DEFERRED"

    p3 = register_patient(admin, "P11100003")
    hold3 = book_hold("3", p3)
    with pytest.raises(kernel.DomainError) as exc:
        facade.book_registration(hold3["hold_id"], hold3["hold_token"], payment_state="VERIFIED",
                                 actor=facade.SYSTEM, idempotency_key="p111-sys-no-ref")
    assert exc.value.code == "PAYMENT_STATE_FORBIDDEN_403"
    reg3 = facade.book_registration(hold3["hold_id"], hold3["hold_token"], payment_state="VERIFIED",
                                    payment_receipt_ref="RCPT-P111", actor=facade.SYSTEM,
                                    idempotency_key="p111-sys-ok")
    assert reg3["payment_state"] == "VERIFIED"

    p4 = register_patient(admin, "P11100004")
    enc4 = make_encounter(admin, p4["patient_id"], "ED", key="p111-enc4")
    req = facade.request_green_channel(enc4["encounter_id"], "免挂号", ["registration"],
                                       expected_duration_seconds=900, actor=nurse, idempotency_key="p111-gc-req")
    with override_settings(PATIENT_ED_APPROVERS=[str(approver.pk)]):
        appr = facade.approve_green_channel(req["approval_id"], "APPROVED", password=STRONG,
                                            expected_version=req["version"], actor=approver,
                                            idempotency_key="p111-gc-appr")
    grant = facade.activate_green_channel(req["approval_id"], expected_version=appr["version"], actor=nurse,
                                          idempotency_key="p111-gc-act")
    hold4 = book_hold("4", p4)
    with pytest.raises(kernel.DomainError) as exc:
        facade.book_registration(hold4["hold_id"], hold4["hold_token"], payment_state="WAIVED",
                                 encounter_id=enc4["encounter_id"], actor=admin,
                                 idempotency_key="p111-waive-no-grant")
    assert exc.value.code == "PAYMENT_STATE_FORBIDDEN_403"
    reg4 = facade.book_registration(hold4["hold_id"], hold4["hold_token"], payment_state="WAIVED",
                                    encounter_id=enc4["encounter_id"], green_grant_id=grant["grant_id"],
                                    actor=admin, idempotency_key="p111-waive-ok")
    assert reg4["payment_state"] == "WAIVED"
