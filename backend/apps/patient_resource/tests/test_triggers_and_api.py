"""数据库触发器反例、锁序守卫与 REST API 端到端安全测试。"""

from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.kernel import facade as kernel
from apps.patient_resource import facade
from apps.patient_resource.models import (
    ActiveBedOccupancy, Bed, BedOccupancyHistory, DischargeRecord, DoctorSchedule, EmpiMergeRequest,
    Encounter, GreenChannelApproval, GreenChannelGrant, GreenChannelUsage, Patient, PatientAlias,
    QueueCallLog, QueueTicket,
)
from .helpers import (
    STRONG, future, make_bed, make_department, make_encounter, make_schedule, make_user, register_patient,
)

BASE = "/api/v3/patient-resource"
RED = {"gcs": 7, "spo2": 88, "sbp": 60, "hr": 140, "rr": 30, "temp": 36.5}
PII, NORMAL = ("11010519491231002X", "13800001234"), {"gcs": 15, "spo2": 98, "sbp": 120, "hr": 80, "rr": 16, "temp": 36.8}


def _raw_error(sql, params):
    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(sql, params)
    return str(exc.value)


@pytest.mark.django_db(transaction=True)
def test_immutable_tables_reject_update_and_delete():
    ed = make_department("ED")
    admin = make_user("tg_admin", "sys_admin", ed)
    p1 = register_patient(admin, "TG000001")
    p2 = register_patient(admin, "TG000002")
    pid, pid2 = UUID(p1["patient_id"]), UUID(p2["patient_id"])
    enc_id = UUID(make_encounter(admin, pid, "ED", mode="INPATIENT", key="tg-enc")["encounter_id"])
    now = timezone.now()
    merge = EmpiMergeRequest.objects.create(
        source_id=pid, target_id=pid2, requester_id=admin.pk, reason="合并测试",
    )
    alias = PatientAlias.objects.create(
        alias_mrn="ALIAS-TG-0001", canonical_patient_id=pid2, merge=merge, merged_at=now,
    )
    ticket = QueueTicket.objects.create(
        encounter_id=enc_id, patient_id=pid, department_code="ED", ticket_no=1,
        priority=0, enqueued_at=now, status="WAITING",
    )
    call_log = QueueCallLog.objects.create(
        ticket=ticket, call_seq=1, actor_id=admin.pk, room_id="R1", called_at=now,
        outcome="CALLED", lease_expires_at=now + timedelta(minutes=5),
    )
    bed = make_bed("ED", "TG1")
    history = BedOccupancyHistory.objects.create(
        occupancy_id=uuid4(), patient_id=pid, encounter_id=enc_id, bed_id=bed.pk,
        from_status="", to_status="RESERVED", event_type="RESERVED_CREATED",
        occurred_at=now, snapshot={}, payload_hash="a" * 64,
    )
    record = DischargeRecord.objects.create(
        occupancy_id=uuid4(), encounter_id=enc_id, disposition="HOME",
        discharged_at=now - timedelta(seconds=1),
    )
    approval = GreenChannelApproval.objects.create(
        encounter_id=enc_id, patient_id=pid, requested_by=uuid4(), scope=["lab"], reason="r",
        valid_until=now + timedelta(hours=1), status="ACTIVE",
    )
    grant = GreenChannelGrant.objects.create(
        approval=approval, encounter_id=enc_id, scope=["lab"],
        granted_at=now - timedelta(seconds=5), expires_at=now + timedelta(hours=1), status="ACTIVE",
    )
    usage = GreenChannelUsage.objects.create(
        grant=grant, target_type="lab", target_id=uuid4(), consumed_at=now,
    )
    targets = [
        ("patientalias", alias.pk, "alias_mrn"), ("queuecalllog", call_log.pk, "outcome"),
        ("bedoccupancyhistory", history.pk, "reason"), ("dischargerecord", record.pk, "disposition"),
        ("greenchannelusage", usage.pk, "target_type"),
    ]
    for table, pk, column in targets:
        sql_table = f"patient_resource_{table}"
        msg = _raw_error(f'UPDATE "{sql_table}" SET "{column}" = "{column}" WHERE id = %s', [pk.hex])
        assert "immutable" in msg.lower(), msg
        msg = _raw_error(f'DELETE FROM "{sql_table}" WHERE id = %s', [pk.hex])
        assert "immutable" in msg.lower(), msg


@pytest.mark.django_db(transaction=True)
def test_constraint_triggers_and_unique_reject_bad_rows():
    ed = make_department("ED")
    admin = make_user("cg_admin", "sys_admin", ed)
    doc = make_user("cg_doc", "outpatient_doc", ed)
    p1, p2, p3, p4 = (register_patient(admin, f"CG00000{i}") for i in range(1, 5))
    pid1, pid2, pid3, pid4 = (UUID(p["patient_id"]) for p in (p1, p2, p3, p4))
    enc1 = UUID(make_encounter(admin, pid1, "ED", mode="INPATIENT", key="cg-enc1")["encounter_id"])
    enc2 = UUID(make_encounter(admin, pid1, "ED", mode="INPATIENT", key="cg-enc2")["encounter_id"])
    enc3 = UUID(make_encounter(admin, pid3, "ED", mode="INPATIENT", key="cg-enc3")["encounter_id"])
    now = timezone.now()
    sched = make_schedule(admin, doc, "ED", capacity=1, key="cg-sched")
    sched_pk = DoctorSchedule.objects.get(pk=sched["schedule_id"]).pk
    overlap_sql = (
        "INSERT INTO patient_resource_doctorschedule "
        "(id, created_at, updated_at, version, doctor_id, department_code, start_at, end_at, "
        "capacity, status, next_ticket_no, room_id, cancel_before_seconds, allow_deferred_payment) "
        "SELECT %s, created_at, updated_at, 0, doctor_id, department_code, start_at, end_at, "
        "capacity, 'PUBLISHED', 1, room_id, cancel_before_seconds, allow_deferred_payment "
        "FROM patient_resource_doctorschedule WHERE id = %s"
    )
    assert "schedule_overlap" in _raw_error(overlap_sql, [uuid4().hex, sched_pk.hex]).lower()
    bad_bed = Bed.objects.create(ward_id=uuid4(), department_code="ED", code="MIS1", status="RESERVED")
    with pytest.raises(IntegrityError) as exc:
        with transaction.atomic():
            ActiveBedOccupancy.objects.create(
                patient_id=pid2, encounter_id=enc1, bed_id=bad_bed.pk, status="RESERVED", reserved_at=now,
            )
    assert "activebedoccupancy_consistent" in str(exc.value)
    with pytest.raises(IntegrityError) as exc:
        with transaction.atomic():
            GreenChannelApproval.objects.create(
                encounter_id=enc1, patient_id=pid1, requested_by=admin.pk, approved_by=admin.pk,
                scope=["lab"], reason="self", valid_until=now + timedelta(hours=1), status="REQUESTED",
            )
    assert "pr_green_distinct_reviewer" in str(exc.value)
    bed1, bed2 = make_bed("ED", "CG1"), make_bed("ED", "CG2")
    occ = facade.admit_to_bed(pid1, bed1.pk, enc1, actor=doc, idempotency_key="cg-admit")
    Bed.objects.filter(pk=bed2.pk).update(status="OCCUPIED")
    bed4 = Bed.objects.create(ward_id=uuid4(), department_code="ED", code="CG4", status="OCCUPIED")
    cols = (
        "id, created_at, updated_at, version, patient_id, encounter_id, bed_id, status, reserved_by, "
        "reserved_at, occupied_at, expires_at, admission_ref"
    )
    dup_sql = (
        f"INSERT INTO patient_resource_activebedoccupancy ({cols}) "
        "SELECT %s, created_at, updated_at, 0, %s, %s, %s, status, reserved_by, reserved_at, "
        "occupied_at, expires_at, admission_ref FROM patient_resource_activebedoccupancy WHERE id = %s"
    )
    occ_hex = occ["occupancy_id"].replace("-", "")
    cases = [(pid1, enc2, bed2.pk, "patient_id"), (pid3, enc3, bed1.pk, "bed_id"),
             (pid4, enc1, bed4.pk, "encounter_id")]
    for patient_id, encounter_id, bed_id, expected in cases:
        msg = _raw_error(dup_sql, [uuid4().hex, patient_id.hex, encounter_id.hex, bed_id.hex, occ_hex])
        assert expected in msg.lower() and (
            "UNIQUE constraint failed" in msg
            or "duplicate key value violates unique constraint" in msg
        ), msg


@pytest.mark.django_db(transaction=True)
def test_lock_order_guard_rejects_reverse_locking():
    ed = make_department("ED")
    admin = make_user("lg_admin", "sys_admin", ed)
    p = register_patient(admin, "LG000001")
    pid = UUID(p["patient_id"])
    enc_id = UUID(make_encounter(admin, pid, "ED", key="lg-enc")["encounter_id"])
    bed = make_bed("ED", "LG1")
    ticket = QueueTicket.objects.create(
        encounter_id=enc_id, patient_id=pid, department_code="ED", ticket_no=1,
        priority=0, enqueued_at=timezone.now(), status="WAITING",
    )
    with pytest.raises(kernel.LockOrderViolationError) as exc:
        with transaction.atomic():
            kernel.lock_rows(QueueTicket, [ticket.pk])
            kernel.lock_rows(Encounter, [enc_id])
    assert exc.value.reason_code == "lock_order_violation"
    kernel.reset_guard_for_tests()
    with pytest.raises(kernel.LockOrderViolationError) as exc:
        with transaction.atomic():
            kernel.lock_rows(Bed, [bed.pk])
            kernel.lock_rows(Patient, [pid])
    assert exc.value.reason_code == "lock_order_violation"
    kernel.reset_guard_for_tests()


def _call(client, method, path, data=None, *, key=None, if_match=None, expect=200):
    kwargs = {"data": data, "format": "json"} if data is not None else {}
    if key is not None:
        kwargs["HTTP_IDEMPOTENCY_KEY"] = key
    if if_match is not None:
        kwargs["HTTP_IF_MATCH"] = str(if_match)
    response = getattr(client, method)(BASE + path, **kwargs)
    assert response.status_code == expect, (response.status_code, response.content)
    raw = response.content.decode("utf-8")
    assert all(secret not in raw for secret in PII), raw
    return response.json()


@pytest.mark.django_db(transaction=True)
def test_rest_api_end_to_end_security_and_idempotency():
    ed, opd = make_department("ED"), make_department("OPD", "门诊")
    admin, doc = make_user("api_admin", "sys_admin", ed), make_user("api_doc", "outpatient_doc", ed)
    ipd_doc = make_user("api_ipd_doc", "inpatient_doc", ed)
    nurse, front = make_user("api_nurse", "nurse", ed), make_user("api_front", "front_desk", ed)
    approver = make_user("api_approver", "ops_director", ed)
    other_doc = make_user("api_other", "outpatient_doc", opd)
    anon, adm, doc_c, ipd_c, nurse_c, front_c, approver_c, other_c = (APIClient() for _ in range(8))
    for client, user in ((adm, admin), (doc_c, doc), (ipd_c, ipd_doc), (nurse_c, nurse), (front_c, front),
                         (approver_c, approver), (other_c, other_doc)):
        client.force_authenticate(user)

    reg_body = {
        "identifiers": [{"id_type": "CN_ID", "issuer": "CN", "value": PII[0]},
                        {"id_type": "PHONE", "issuer": "", "value": PII[1]}],
        "name": "接口患者", "birth_date": "1990-01-01", "sex": "M", "department_code": "ED",
    }
    _call(anon, "post", "/patients/match-or-register", reg_body, key="api-anon", expect=401)
    reg = _call(adm, "post", "/patients/match-or-register", reg_body, key="api-reg", expect=201)
    pid = reg["patient_id"]
    assert _call(adm, "post", "/patients/match-or-register", reg_body, key="api-reg", expect=201) == reg
    mismatch = _call(adm, "post", "/patients/match-or-register", {**reg_body, "name": "他人"},
                     key="api-reg", expect=409)
    assert mismatch["code"] == "IDEMPOTENCY_MISMATCH_409"
    _call(adm, "get", f"/patients/{pid}")
    _call(anon, "get", f"/patients/{pid}", expect=401)
    _call(other_c, "get", f"/patients/{pid}", expect=403)

    enc = _call(adm, "post", "/encounters/", {
        "patient_id": pid, "department_code": "ED", "mode": "EMERGENCY", "attending_id": str(doc.pk),
    }, key="api-enc", expect=201)
    eid = enc["encounter_id"]
    _call(doc_c, "get", f"/encounters/{eid}")
    started = _call(adm, "post", f"/encounters/{eid}/start", {}, if_match=enc["version"], key="api-start")
    assert started["status"] == "IN_CONSULTATION"
    stale = _call(adm, "post", f"/encounters/{eid}/start", {}, if_match=enc["version"],
                  key="api-start-stale", expect=409)
    assert stale["code"] == "VERSION_STALE_409"
    bound = _call(adm, "post", f"/encounters/{eid}/attending", {"attending_id": str(doc.pk)},
                  if_match=started["version"], key="api-bind")
    assert bound["attending_id"] == str(doc.pk)
    _call(front_c, "post", "/triage/", {"encounter_id": eid, "level": 2, "vitals": RED},
          key="api-front-tri", expect=403)
    tri = _call(nurse_c, "post", "/triage/", {
        "encounter_id": eid, "level": 5, "vitals": RED, "chief_complaint": "胸痛",
    }, key="api-tri", expect=201)
    assert tri["level"] == 1 and tri["escalated"] is True
    retri = _call(nurse_c, "post", f"/triage/{tri['triage_id']}/re-triage", {
        "level": 5, "vitals": NORMAL, "chief_complaint": "", "reason": "复核",
        "reviewer_id": str(doc.pk), "reviewer_password": STRONG,
    }, if_match=tri["version"], key="api-retri")
    assert retri["downgraded"] is True

    gc = _call(nurse_c, "post", "/green-channels/", {
        "encounter_id": eid, "reason": "胸痛", "scope": ["lab", "pharmacy"],
        "expected_duration_seconds": 900,
    }, key="api-gc", expect=201)
    self_err = _call(nurse_c, "post", f"/green-channels/{gc['approval_id']}/approve",
                     {"password": STRONG}, if_match=gc["version"], key="api-gc-self", expect=403)
    assert self_err["code"] == "GREEN_SELF_APPROVAL_403"
    with override_settings(PATIENT_ED_APPROVERS=[str(approver.pk)]):
        appr = _call(approver_c, "post", f"/green-channels/{gc['approval_id']}/approve",
                     {"password": STRONG}, if_match=gc["version"], key="api-gc-appr")
        grant = _call(nurse_c, "post", f"/green-channels/{gc['approval_id']}/activate", {},
                      if_match=appr["version"], key="api-gc-act")
        consume = {"target_type": "lab", "target_id": str(uuid4()), "encounter_id": eid}
        used = _call(nurse_c, "post", f"/green-channel-grants/{grant['grant_id']}/consume", consume,
                     key="api-gc-consume")
        assert used["replayed"] is False
        again = _call(nurse_c, "post", f"/green-channel-grants/{grant['grant_id']}/consume", consume,
                      key="api-gc-consume-2")
        assert again["replayed"] is True and again["usage_id"] == used["usage_id"]
        revoked = _call(nurse_c, "post", f"/green-channel-grants/{grant['grant_id']}/revoke",
                        {"reason": "取消"}, if_match=grant["version"], key="api-gc-rev")
        assert revoked["status"] == "REVOKED"
        gc2 = _call(nurse_c, "post", "/green-channels/", {
            "encounter_id": eid, "reason": "待拒", "scope": ["lab"],
        }, key="api-gc2", expect=201)
        rejected = _call(approver_c, "post", f"/green-channels/{gc2['approval_id']}/reject",
                         {"decision_reason": "不符合", "password": STRONG},
                         if_match=gc2["version"], key="api-gc-reject")
        assert rejected["status"] == "REJECTED"

    start = future(3600)
    end = start + timedelta(hours=1)
    sched = _call(adm, "post", "/schedules/", {
        "doctor_id": str(doc.pk), "department_code": "ED", "start_at": start.isoformat(),
        "end_at": end.isoformat(), "room_id": "R1",
        "slots": [{"start_at": start.isoformat(), "end_at": end.isoformat(), "capacity": 1}],
    }, key="api-sched", expect=201)
    slot_id = sched["slots"][0]["slot_id"]
    _call(adm, "get", "/schedules/?department_code=ED")
    _call(adm, "get", f"/schedules/{sched['schedule_id']}")
    available = _call(adm, "get", "/slots/available?department_code=ED")
    assert any(item["slot_id"] == slot_id for item in available["results"])
    hold = _call(adm, "post", f"/slots/{slot_id}/hold", {
        "patient_id": pid, "channel": "STAFF", "hold_ttl_seconds": 300,
    }, key="api-hold", expect=201)
    book = _call(adm, "post", f"/holds/{hold['hold_id']}/book", {
        "hold_token": hold["hold_token"],
    }, key="api-book", expect=201)
    assert book["payment_state"] == "PENDING"
    reg_id = book["registration_id"]
    stale_cancel = _call(adm, "post", f"/registrations/{reg_id}/cancel", {}, if_match=99,
                         key="api-cancel-stale", expect=409)
    assert stale_cancel["code"] == "REG_VERSION_STALE_409"
    cancelled_reg = _call(adm, "post", f"/registrations/{reg_id}/cancel", {"reason": "改期"},
                          if_match=book["version"], key="api-cancel")
    assert cancelled_reg["status"] == "CANCELLED"

    ticket = _call(adm, "post", "/queue/tickets/", {
        "encounter_id": eid, "department_code": "ED", "room_id": "R2",
    }, key="api-ticket", expect=201)
    tid = ticket["ticket_id"]
    call_body = {"doctor_id": str(doc.pk), "room_id": "R2", "device_hash": "api-dev",
                 "department_code": "ED", "session_id": "api-s1"}
    called = _call(doc_c, "post", "/queue/call-next/", call_body, key="api-call")
    skipped = _call(doc_c, "post", f"/queue/tickets/{tid}/skip", {
        "reason": "未到", "lease_token": called["lease_token"],
    }, if_match=called["version"], key="api-skip")
    assert skipped["status"] == "SKIPPED"
    requeued = _call(adm, "post", f"/queue/tickets/{tid}/requeue", {"reason": "回流"},
                     if_match=skipped["version"], key="api-requeue")
    assert requeued["status"] == "WAITING"
    called2 = _call(doc_c, "post", "/queue/call-next/", {**call_body, "session_id": "api-s2"},
                    key="api-call2")
    assert called2["ticket_id"] == tid
    accept_body = {"lease_token": called2["lease_token"], "session_id": "api-s2", "device_hash": "api-dev"}
    accepted = _call(doc_c, "post", f"/queue/tickets/{tid}/accept", accept_body,
                     if_match=called2["version"], key="api-accept")
    assert accepted["status"] == "IN_CONSULTATION"
    lost = _call(doc_c, "post", f"/queue/tickets/{tid}/accept", accept_body,
                 if_match=called2["version"], key="api-accept-dup", expect=409)
    assert lost["code"] == "QUEUE_LEASE_LOST_409"
    completed = _call(doc_c, "post", f"/queue/tickets/{tid}/complete", {},
                      if_match=accepted["version"], key="api-complete")
    assert completed["status"] == "COMPLETED"

    bed1, bed2, bed3, bed4 = (make_bed("ED", f"A{i}") for i in range(1, 5))
    enc_bed = _call(adm, "post", "/encounters/", {
        "patient_id": pid, "department_code": "ED", "mode": "INPATIENT",
    }, key="api-enc-bed", expect=201)
    admit = _call(ipd_c, "post", "/occupancies/admit", {
        "patient_id": pid, "bed_id": str(bed1.pk), "encounter_id": enc_bed["encounter_id"],
    }, key="api-admit", expect=201)
    occ_id = admit["occupancy_id"]
    active = _call(adm, "get", f"/active-occupancy?patient_id={pid}")
    assert active["occupancy"]["occupancy_id"] == occ_id
    _call(adm, "get", f"/occupancy-history?patient_id={pid}")
    stale_tr = _call(ipd_c, "post", f"/occupancies/{occ_id}/transfer", {
        "target_bed_id": str(bed2.pk), "reason": "转床",
    }, if_match=0, key="api-tr-stale", expect=409)
    assert stale_tr["code"] == "OCCUPANCY_STALE_409"
    moved = _call(ipd_c, "post", f"/occupancies/{occ_id}/transfer", {
        "target_bed_id": str(bed2.pk), "reason": "转床",
    }, if_match=admit["version"], key="api-tr")
    assert moved["old_bed_id"] == str(bed1.pk) and moved["target_bed_id"] == str(bed2.pk)
    discharged = _call(ipd_c, "post", f"/occupancies/{moved['occupancy_id']}/discharge", {
        "disposition": "HOME",
    }, if_match=moved["version"], key="api-dis")
    assert discharged["encounter_status"] == "DISCHARGED"
    recall = _call(ipd_c, "post", "/recalls/", {
        "source_encounter_id": enc_bed["encounter_id"], "reason": "复诊",
    }, key="api-recall", expect=201)
    _call(adm, "get", f"/recalls/?patient_id={pid}")
    readmit = _call(ipd_c, "post", f"/recalls/{recall['recall_id']}/admit", {
        "bed_id": str(bed3.pk),
    }, key="api-recall-admit", expect=201)
    assert readmit["recall_status"] == "CLOSED"
    assert readmit["new_encounter_id"] != enc_bed["encounter_id"]

    p2 = register_patient(admin, "API000002", name="乙")
    enc2 = make_encounter(admin, p2["patient_id"], "ED", mode="INPATIENT", key="api-enc2")["encounter_id"]
    bed5 = make_bed("ED", "A5")
    occ2 = _call(ipd_c, "post", "/occupancies/admit", {
        "patient_id": p2["patient_id"], "bed_id": str(bed5.pk), "encounter_id": enc2,
    }, key="api-admit2", expect=201)
    _call(ipd_c, "post", f"/occupancies/{occ2['occupancy_id']}/discharge", {
        "disposition": "HOME",
    }, if_match=occ2["version"], key="api-dis2")
    recall2 = _call(ipd_c, "post", "/recalls/", {
        "source_encounter_id": enc2, "reason": "取消召回",
    }, key="api-recall2", expect=201)
    recall_cancelled = _call(ipd_c, "post", f"/recalls/{recall2['recall_id']}/cancel",
                             {"reason": "患者取消"}, if_match=recall2["version"], key="api-recall-cancel")
    assert recall_cancelled["status"] == "CANCELLED"
    enc_res = _call(adm, "post", "/encounters/", {
        "patient_id": p2["patient_id"], "department_code": "ED", "mode": "INPATIENT",
    }, key="api-enc-res", expect=201)
    reserved = _call(ipd_c, "post", "/occupancies/reserve", {
        "bed_id": str(bed4.pk), "patient_id": p2["patient_id"], "encounter_id": enc_res["encounter_id"],
    }, key="api-reserve", expect=201)
    occupied = _call(ipd_c, "post", f"/occupancies/{reserved['occupancy_id']}/occupy", {},
                     if_match=reserved["version"], key="api-occupy")
    released = _call(ipd_c, "post", f"/occupancies/{reserved['occupancy_id']}/release",
                     {"reason": "取消入院"}, if_match=occupied["version"], key="api-release")
    assert released["status"] == "RELEASED" and released["bed_status"] == "CLEANING"
    closed = _call(adm, "post", f"/encounters/{enc_res['encounter_id']}/close", {"status": "CLOSED"},
                   if_match=enc_res["version"], key="api-close")
    assert closed["status"] == "CLOSED"
