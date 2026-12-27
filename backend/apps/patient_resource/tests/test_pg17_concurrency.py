"""双引擎直接 SQL 反例与真实 PG17 多线程并发矩阵测试。"""
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from django.db import DatabaseError, connection, connections, transaction
from django.test import override_settings
from django.utils import timezone

from apps.kernel import facade as kernel
from apps.patient_resource import facade
from apps.patient_resource.models import (
    ActiveBedOccupancy, Bed, BedOccupancyHistory, DischargeRecord, EmpiMergeRequest, Encounter,
    GreenChannelGrant, GreenChannelUsage, Patient, PatientAlias, PatientIdentifier, QueueTicket,
    ScheduleSlot, SlotHold,
)
from .helpers import STRONG, make_bed, make_department, make_encounter, make_schedule, make_user, register_patient


def _raw_error(sql, params):
    with pytest.raises(DatabaseError) as exc:
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute(sql, params)
    return str(exc.value)


def _parallel(calls):
    def run(call):
        try:
            return ("ok", call())
        except kernel.DomainError as exc:
            return ("err", exc.code, exc.status_code)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=len(calls)) as pool:
        return list(pool.map(run, calls))


def _split(results):
    return [r for r in results if r[0] == "ok"], [r for r in results if r[0] == "err"]


@pytest.mark.django_db(transaction=True)
def test_direct_sql_guards_both_engines():
    ed = make_department("ED")
    admin = make_user("raw_admin", "sys_admin", ed)
    doc = make_user("raw_doc", "outpatient_doc", ed)
    ipd = make_user("raw_ipd", "inpatient_doc", ed)
    nurse = make_user("raw_nurse", "nurse", ed)
    approver = make_user("raw_appr", "ops_director", ed)
    now = timezone.now()

    p1 = register_patient(admin, "RAW000001")
    enc1 = make_encounter(admin, p1["patient_id"], "ED", mode="INPATIENT", key="raw-enc1")
    enc1_id, enc1_hex = UUID(enc1["encounter_id"]), UUID(enc1["encounter_id"]).hex
    bed1 = make_bed("ED", "RW1")
    occ = facade.admit_to_bed(p1["patient_id"], bed1.pk, enc1_id, actor=ipd, idempotency_key="raw-admit")
    assert occ["status"] == "OCCUPIED"
    for target in ("RESERVED", "AVAILABLE"):
        msg = _raw_error("UPDATE patient_resource_bed SET status = %s WHERE id = %s", [target, bed1.pk.hex])
        assert "bed_parent_status" in msg
    DischargeRecord.objects.create(
        occupancy_id=UUID(occ["occupancy_id"]), encounter_id=enc1_id, disposition="HOME",
        discharged_at=now - timedelta(seconds=1),
    )
    msg = _raw_error(
        "UPDATE patient_resource_encounter SET status = 'DISCHARGED', ended_at = %s WHERE id = %s",
        [now.isoformat(), enc1_hex],
    )
    assert "encounter_terminal_bed" in msg
    assert Encounter.objects.get(pk=enc1_id).status == "ACTIVE"
    assert Bed.objects.get(pk=bed1.pk).status == "OCCUPIED"

    p2 = register_patient(admin, "RAW000002")
    enc2 = make_encounter(admin, p2["patient_id"], "ED", key="raw-enc2")
    QueueTicket.objects.create(
        encounter_id=UUID(enc2["encounter_id"]), patient_id=UUID(p2["patient_id"]), department_code="ED",
        ticket_no=1, priority=0, enqueued_at=now, status="IN_CONSULTATION",
    )
    msg = _raw_error(
        "UPDATE patient_resource_encounter SET status = 'CLOSED', ended_at = %s WHERE id = %s",
        [now.isoformat(), UUID(enc2["encounter_id"]).hex],
    )
    assert "encounter_terminal_ticket" in msg

    p3 = register_patient(admin, "RAW000003")
    enc3 = make_encounter(admin, p3["patient_id"], "ED", mode="EMERGENCY", key="raw-enc3")
    req = facade.request_green_channel(
        enc3["encounter_id"], "红队反例", ["lab"], expected_duration_seconds=900, actor=nurse,
        idempotency_key="raw-gc-req",
    )
    with override_settings(PATIENT_ED_APPROVERS=[str(approver.pk)]):
        appr = facade.approve_green_channel(
            req["approval_id"], "APPROVED", password=STRONG, expected_version=req["version"], actor=approver,
            idempotency_key="raw-gc-appr",
        )
    grant = facade.activate_green_channel(
        req["approval_id"], expected_version=appr["version"], actor=nurse, idempotency_key="raw-gc-act",
    )
    cast = "::jsonb" if connection.vendor == "postgresql" else ""
    widened = json.dumps(["lab", "pharmacy"])
    msg = _raw_error(
        f"UPDATE patient_resource_greenchannelapproval SET scope = %s{cast} WHERE id = %s",
        [widened, UUID(req["approval_id"]).hex],
    )
    assert "approval_frozen" in msg
    msg = _raw_error(
        f"UPDATE patient_resource_greenchannelgrant SET scope = %s{cast} WHERE id = %s",
        [widened, UUID(grant["grant_id"]).hex],
    )
    assert "grant_frozen" in msg
    revoked = facade.revoke_green_channel(
        grant["grant_id"], "撤销", expected_version=grant["version"], actor=nurse, idempotency_key="raw-gc-rev",
    )
    assert revoked["status"] == "REVOKED"
    usage_sql = (
        "INSERT INTO patient_resource_greenchannelusage "
        "(id, created_at, grant_id, target_type, target_id, consumed_at) "
        "VALUES (%s, %s, %s, %s, %s, %s)"
    )
    msg = _raw_error(
        usage_sql,
        [uuid4().hex, now.isoformat(), UUID(grant["grant_id"]).hex, "lab", uuid4().hex, now.isoformat()],
    )
    assert "usage_insert_guard" in msg
    assert GreenChannelUsage.objects.filter(grant_id=grant["grant_id"]).count() == 0
    assert GreenChannelGrant.objects.get(pk=grant["grant_id"]).status == "REVOKED"

    p4 = register_patient(admin, "RAW000004")
    sched = make_schedule(admin, doc, "ED", capacity=2, key="raw-sched")
    slot_id = sched["slots"][0]["slot_id"]
    facade.hold_slot(slot_id, p4["patient_id"], "STAFF", 300, actor=admin, idempotency_key="raw-hold")
    updated = ScheduleSlot.objects.get(pk=slot_id)
    assert updated.used == 1
    msg = _raw_error(
        "UPDATE patient_resource_scheduleslot SET capacity = capacity + 1 WHERE id = %s", [UUID(slot_id).hex],
    )
    assert "slot_capacity" in msg
    msg = _raw_error(
        "UPDATE patient_resource_scheduleslot SET used = used + 1 WHERE id = %s", [UUID(slot_id).hex],
    )
    assert "count" in msg
    _raw_error(
        "UPDATE patient_resource_scheduleslot SET used = capacity + 1 WHERE id = %s", [UUID(slot_id).hex],
    )
    assert ScheduleSlot.objects.get(pk=slot_id).used == 1


@pytest.mark.django_db(transaction=True)
def test_pg_concurrent_hold_quota_and_patient_duplicate():
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL 17")
    ed = make_department("ED")
    admin = make_user("chq_admin", "sys_admin", ed)
    doc = make_user("chq_doc", "outpatient_doc", ed)
    patients = [register_patient(admin, f"CHQ00000{i}")["patient_id"] for i in range(1, 17)]
    sched = make_schedule(admin, doc, "ED", capacity=1, key="chq-sched")
    slot_id = sched["slots"][0]["slot_id"]
    calls = [
        (lambda i=i: facade.hold_slot(slot_id, patients[i], "STAFF", 300, actor=facade.SYSTEM,
                                      idempotency_key=f"chq-hold-{i}"))
        for i in range(16)
    ]
    ok, errs = _split(_parallel(calls))
    assert len(ok) == 1 and len(errs) == 15 and all(e[2] == 409 for e in errs), errs
    assert ScheduleSlot.objects.get(pk=slot_id).used == 1
    assert SlotHold.objects.filter(slot_id=slot_id, status="ACTIVE").count() == 1

    same = register_patient(admin, "CHS000001")["patient_id"]
    sched2 = make_schedule(admin, doc, "ED", capacity=10, key="chs-sched", offset=10800)
    slot2 = sched2["slots"][0]["slot_id"]
    calls = [
        (lambda i=i: facade.hold_slot(slot2, same, "STAFF", 300, actor=facade.SYSTEM,
                                      idempotency_key=f"chs-hold-{i}"))
        for i in range(10)
    ]
    ok, errs = _split(_parallel(calls))
    assert len(ok) == 1 and len(errs) == 9 and all(e[2] == 409 for e in errs), errs
    assert ScheduleSlot.objects.get(pk=slot2).used == 1
    assert SlotHold.objects.filter(slot_id=slot2, status="ACTIVE").count() == 1


@pytest.mark.django_db(transaction=True)
def test_pg_concurrent_accept_single_lease():
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL 17")
    ed = make_department("ED")
    admin = make_user("cac_admin", "sys_admin", ed)
    doc = make_user("cac_doc", "outpatient_doc", ed)
    patient = register_patient(admin, "CAC000001")
    enc = make_encounter(admin, patient["patient_id"], "ED", key="cac-enc")
    facade.enqueue_ticket(enc["encounter_id"], department_code="ED", actor=admin, idempotency_key="cac-enq")
    called = facade.call_next(
        doctor_id=doc.pk, room_id="R1", session_id="CACS", device_hash="cac-dev", department_code="ED",
        actor=doc, idempotency_key="cac-call",
    )
    calls = [
        (lambda i=i: facade.accept_ticket(
            called["ticket_id"], called["lease_token"], called["version"], session_id="CACS",
            device_hash="cac-dev", actor=doc, idempotency_key=f"cac-acc-{i}",
        ))
        for i in range(8)
    ]
    ok, errs = _split(_parallel(calls))
    assert len(ok) == 1 and len(errs) == 7 and all(e[2] == 409 for e in errs), errs
    assert QueueTicket.objects.filter(pk=called["ticket_id"], status="IN_CONSULTATION").count() == 1
    assert Encounter.objects.get(pk=enc["encounter_id"]).status == "IN_CONSULTATION"


@pytest.mark.django_db(transaction=True)
def test_pg_concurrent_admit_same_patient_and_same_bed():
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL 17")
    ed = make_department("ED")
    admin = make_user("cad_admin", "sys_admin", ed)
    patient = register_patient(admin, "CAD000001")
    enc = make_encounter(admin, patient["patient_id"], "ED", mode="INPATIENT", key="cad-enc")
    beds = [make_bed("ED", f"AD{i:02d}") for i in range(10)]
    before = ActiveBedOccupancy.objects.count()
    calls = [
        (lambda i=i: facade.admit_to_bed(patient["patient_id"], beds[i].pk, enc["encounter_id"],
                                         actor=facade.SYSTEM, idempotency_key=f"cad-a-{i}"))
        for i in range(10)
    ]
    ok, errs = _split(_parallel(calls))
    assert len(ok) == 1 and len(errs) == 9 and all(e[2] == 409 for e in errs), errs
    assert ActiveBedOccupancy.objects.count() == before + 1
    occ = ActiveBedOccupancy.objects.get(patient_id=patient["patient_id"])
    assert occ.status == "OCCUPIED" and Bed.objects.get(pk=occ.bed_id).status == "OCCUPIED"

    target = make_bed("ED", "ADT0")
    pairs = []
    for idx in range(10):
        p = register_patient(admin, f"CAB00000{idx}")["patient_id"]
        e = make_encounter(admin, p, "ED", mode="INPATIENT", key=f"cab-e-{idx}")["encounter_id"]
        pairs.append((p, e))
    before = ActiveBedOccupancy.objects.count()
    calls = [
        (lambda i=i: facade.admit_to_bed(pairs[i][0], target.pk, pairs[i][1],
                                         actor=facade.SYSTEM, idempotency_key=f"cab-a-{i}"))
        for i in range(10)
    ]
    ok, errs = _split(_parallel(calls))
    assert len(ok) == 1 and len(errs) == 9 and all(e[2] == 409 for e in errs), errs
    assert ActiveBedOccupancy.objects.count() == before + 1
    assert ActiveBedOccupancy.objects.filter(bed_id=target.pk).count() == 1
    assert Bed.objects.get(pk=target.pk).status == "OCCUPIED"


@pytest.mark.django_db(transaction=True)
def test_pg_concurrent_transfer_single_winner():
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL 17")
    ed = make_department("ED")
    admin = make_user("ctr_admin", "sys_admin", ed)
    patient = register_patient(admin, "CTR000001")
    enc = make_encounter(admin, patient["patient_id"], "ED", mode="INPATIENT", key="ctr-enc")
    old_bed = make_bed("ED", "TR00")
    targets = [make_bed("ED", f"TR{i:02d}") for i in range(1, 7)]
    occ = facade.admit_to_bed(patient["patient_id"], old_bed.pk, enc["encounter_id"],
                              actor=facade.SYSTEM, idempotency_key="ctr-admit")
    calls = [
        (lambda i=i: facade.transfer_bed(occ["occupancy_id"], targets[i].pk, "并发转床", occ["version"],
                                         actor=facade.SYSTEM, idempotency_key=f"ctr-x-{i}"))
        for i in range(6)
    ]
    ok, errs = _split(_parallel(calls))
    assert len(ok) == 1 and len(errs) == 5 and all(e[2] == 409 for e in errs), errs
    assert Bed.objects.get(pk=old_bed.pk).status == "CLEANING"
    active = ActiveBedOccupancy.objects.filter(patient_id=patient["patient_id"])
    assert active.count() == 1
    new_occ = active.get()
    assert new_occ.status == "OCCUPIED" and new_occ.bed_id in {bed.pk for bed in targets}
    assert Bed.objects.get(pk=new_occ.bed_id).status == "OCCUPIED"
    assert BedOccupancyHistory.objects.filter(occupancy_id=UUID(occ["occupancy_id"]),
                                               event_type="TRANSFER_OUT").count() == 1
    assert BedOccupancyHistory.objects.filter(patient_id=patient["patient_id"],
                                               event_type="TRANSFER_IN").count() == 1


@pytest.mark.django_db(transaction=True)
def test_pg_concurrent_discharge_and_merge():
    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL 17")
    ed = make_department("ED")
    admin = make_user("cdm_admin", "sys_admin", ed)
    ipd = make_user("cdm_ipd", "inpatient_doc", ed)
    requester = make_user("cdm_req", "sys_admin", ed)
    reviewer = make_user("cdm_rev", "sys_admin", ed)

    patient = register_patient(admin, "CDM000001")
    enc = make_encounter(admin, patient["patient_id"], "ED", mode="INPATIENT", key="cdm-enc")
    bed = make_bed("ED", "DM01")
    occ = facade.admit_to_bed(patient["patient_id"], bed.pk, enc["encounter_id"],
                              actor=ipd, idempotency_key="cdm-admit")
    calls = [
        (lambda i=i: facade.discharge_patient(occ["occupancy_id"], "HOME", expected_version=occ["version"],
                                              actor=ipd, idempotency_key=f"cdm-dis-{i}"))
        for i in range(6)
    ]
    ok, errs = _split(_parallel(calls))
    assert len(ok) == 1 and len(errs) == 5 and all(e[2] == 409 for e in errs), errs
    assert DischargeRecord.objects.filter(occupancy_id=UUID(occ["occupancy_id"])).count() == 1
    assert BedOccupancyHistory.objects.filter(occupancy_id=UUID(occ["occupancy_id"]),
                                               event_type="DISCHARGE").count() == 1
    assert not ActiveBedOccupancy.objects.filter(pk=occ["occupancy_id"]).exists()
    assert Encounter.objects.get(pk=enc["encounter_id"]).status == "DISCHARGED"
    assert Bed.objects.get(pk=bed.pk).status == "CLEANING"

    src = register_patient(admin, "CMS000001", name="合并源", key="cdm-src")
    tgt = register_patient(admin, "CMT000002", name="合并目标", key="cdm-tgt")
    src_obj = Patient.objects.get(pk=src["patient_id"])
    PatientIdentifier.objects.filter(patient=src_obj).delete()
    kind, issuer, normalized = facade.normalize_identifier("PHONE", "13800008888", "")
    PatientIdentifier.objects.create(
        patient=src_obj, id_type=kind, issuer=issuer,
        normalized_hash=facade.identifier_hash(kind, issuer, normalized), value_enc=b"x",
    )
    with override_settings(PATIENT_MEDICAL_RECORDS_ADMINS=[str(requester.pk)],
                           PATIENT_MPI_REVIEWERS=[str(reviewer.pk)]):
        req = facade.request_merge(src["patient_id"], tgt["patient_id"], "并发合并",
                                   actor=requester, idempotency_key="cdm-req")
        calls = [
            (lambda i=i: facade.approve_merge(req["merge_request_id"], STRONG,
                                              expected_version=req["version"], actor=reviewer,
                                              idempotency_key=f"cdm-app-{i}"))
            for i in range(6)
        ]
        ok, errs = _split(_parallel(calls))
    assert len(ok) == 1 and len(errs) == 5 and all(e[2] == 409 for e in errs), errs
    assert PatientAlias.objects.filter(merge_id=req["merge_request_id"]).count() == 1
    assert EmpiMergeRequest.objects.get(pk=req["merge_request_id"]).status == "APPLIED"
    assert Patient.objects.get(pk=src["patient_id"]).status == "MERGED_REDIRECT"
