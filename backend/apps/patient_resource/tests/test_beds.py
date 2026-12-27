"""床位单床唯一、预留占用释放、原子转床与离院召回测试。"""

from datetime import timedelta
from uuid import UUID

import pytest
from django.utils import timezone

from apps.kernel import facade as kernel
from apps.kernel.models import OutboxEvent
from apps.patient_resource import facade
from apps.patient_resource.models import (
    ActiveBedOccupancy, Bed, BedOccupancyHistory, BedTransfer, DischargeRecall, DischargeRecord, Encounter,
)
from apps.patient_resource.services import bed_lifecycle as bed_lifecycle_service
from .helpers import make_bed, make_department, make_encounter, make_user, register_patient


@pytest.mark.django_db(transaction=True)
def test_single_active_bed_triple_uniqueness():
    ed = make_department("ED")
    admin = make_user("b_admin", "sys_admin", ed)
    doc = make_user("b_doc", "inpatient_doc", ed)
    p1 = register_patient(admin, "BED000001", name="甲")
    p2 = register_patient(admin, "BED000002", name="乙")
    bed1, bed2 = make_bed("ED", "U01"), make_bed("ED", "U02")
    enc_a = make_encounter(admin, p1["patient_id"], "ED", mode="INPATIENT", key="bu-a")["encounter_id"]
    enc_b = make_encounter(admin, p1["patient_id"], "ED", mode="INPATIENT", key="bu-b")["encounter_id"]
    enc_p2 = make_encounter(admin, p2["patient_id"], "ED", mode="INPATIENT", key="bu-p2")["encounter_id"]

    occ = facade.admit_to_bed(
        p1["patient_id"], bed1.pk, enc_a, actor=doc, idempotency_key="bu-admit",
    )
    assert occ["status"] == "OCCUPIED" and occ["bed_status"] == "OCCUPIED"
    with pytest.raises(kernel.DomainError) as exc:
        facade.admit_to_bed(p1["patient_id"], bed2.pk, enc_b, actor=doc, idempotency_key="bu-dup-patient")
    assert exc.value.code == "PATIENT_ALREADY_ADMITTED_409"
    with pytest.raises(kernel.DomainError) as exc:
        facade.admit_to_bed(p2["patient_id"], bed1.pk, enc_p2, actor=doc, idempotency_key="bu-dup-bed")
    assert exc.value.code == "BED_OCCUPIED_409"
    with pytest.raises(kernel.DomainError) as exc:
        facade.admit_to_bed(p1["patient_id"], bed2.pk, enc_a, actor=doc, idempotency_key="bu-dup-enc")
    assert exc.value.code == "ENCOUNTER_OCCUPIED_409"
    assert ActiveBedOccupancy.objects.count() == 1


@pytest.mark.django_db(transaction=True)
def test_reserve_occupy_release_flow_and_reservation_expiry():
    ed = make_department("ED")
    admin = make_user("br_admin", "sys_admin", ed)
    doc = make_user("br_doc", "inpatient_doc", ed)
    p1 = register_patient(admin, "BED000011")
    p2 = register_patient(admin, "BED000012")
    bed1, bed2 = make_bed("ED", "F01"), make_bed("ED", "F02")
    enc1 = make_encounter(admin, p1["patient_id"], "ED", mode="INPATIENT", key="br-enc1")["encounter_id"]
    enc2 = make_encounter(admin, p2["patient_id"], "ED", mode="INPATIENT", key="br-enc2")["encounter_id"]

    reserved = facade.reserve_bed(
        bed1.pk, p1["patient_id"], enc1, "ADM-REF-1", None, actor=doc, idempotency_key="br-reserve",
    )
    occ_id = reserved["occupancy_id"]
    assert reserved["status"] == "RESERVED" and Bed.objects.get(pk=bed1.pk).status == "RESERVED"
    assert BedOccupancyHistory.objects.filter(occupancy_id=occ_id, event_type="RESERVED_CREATED").count() == 1
    occupied = facade.occupy_bed(
        occ_id, reserved["version"], "ADM-REF-1", actor=doc, idempotency_key="br-occupy",
    )
    assert occupied["status"] == "OCCUPIED"
    assert Bed.objects.get(pk=bed1.pk).status == "OCCUPIED"
    assert BedOccupancyHistory.objects.filter(occupancy_id=occ_id).count() == 2
    released = facade.release_bed(
        occ_id, "", "出院前释放", occupied["version"], actor=doc, idempotency_key="br-release",
    )
    assert released["status"] == "RELEASED" and released["bed_status"] == "CLEANING"
    assert ActiveBedOccupancy.objects.filter(pk=occ_id).count() == 0
    assert Bed.objects.get(pk=bed1.pk).status == "CLEANING"
    history = BedOccupancyHistory.objects.filter(occupancy_id=occ_id)
    assert history.count() == 3
    assert history.filter(event_type="RELEASED", to_status="RELEASED").exists()

    # 预留超时回收：写历史、删活动行、床位恢复 AVAILABLE
    pending = facade.reserve_bed(
        bed2.pk, p2["patient_id"], enc2, "ADM-REF-2", None, actor=doc, idempotency_key="br-reserve2",
    )
    ActiveBedOccupancy.objects.filter(pk=pending["occupancy_id"]).update(
        expires_at=timezone.now() - timedelta(seconds=1),
    )
    expired = facade.expire_bed_reservations(
        limit=100, actor=facade.SYSTEM, idempotency_key="br-expire",
    )
    assert expired["expired"] == 1 and pending["occupancy_id"] in expired["occupancy_ids"]
    assert ActiveBedOccupancy.objects.filter(pk=pending["occupancy_id"]).count() == 0
    assert Bed.objects.get(pk=bed2.pk).status == "AVAILABLE"
    assert BedOccupancyHistory.objects.filter(
        occupancy_id=pending["occupancy_id"], event_type="RESERVED_EXPIRED", to_status="CANCELLED",
    ).exists()
    again = facade.expire_bed_reservations(actor=facade.SYSTEM, idempotency_key="br-expire-2")
    assert again["expired"] == 0


@pytest.mark.django_db(transaction=True)
def test_transfer_bed_lock_order_conflict_and_rollback(monkeypatch):
    ed = make_department("ED")
    admin = make_user("bt_admin", "sys_admin", ed)
    doc = make_user("bt_doc", "inpatient_doc", ed)
    p1 = register_patient(admin, "BED000021")
    p2 = register_patient(admin, "BED000022")
    p3 = register_patient(admin, "BED000023")
    bed1, bed2, bed3, bed4, bed5 = (make_bed("ED", f"T0{i}") for i in range(1, 6))
    enc1 = make_encounter(admin, p1["patient_id"], "ED", mode="INPATIENT", key="bt-enc1")["encounter_id"]
    enc2 = make_encounter(admin, p2["patient_id"], "ED", mode="INPATIENT", key="bt-enc2")["encounter_id"]
    enc3 = make_encounter(admin, p3["patient_id"], "ED", mode="INPATIENT", key="bt-enc3")["encounter_id"]
    occ = facade.admit_to_bed(p1["patient_id"], bed1.pk, enc1, actor=doc, idempotency_key="bt-admit1")
    facade.admit_to_bed(p2["patient_id"], bed3.pk, enc2, actor=doc, idempotency_key="bt-admit2")

    with pytest.raises(kernel.DomainError) as exc:
        facade.transfer_bed(occ["occupancy_id"], bed1.pk, "同床", occ["version"], actor=doc,
                            idempotency_key="bt-same")
    assert exc.value.code == "TRANSFER_SAME_BED_422"
    with pytest.raises(kernel.DomainError) as exc:
        facade.transfer_bed(occ["occupancy_id"], bed3.pk, "目标占用", occ["version"], actor=doc,
                            idempotency_key="bt-busy")
    assert exc.value.code in {"TARGET_BED_UNAVAILABLE_409", "BED_OCCUPIED_409"}
    assert ActiveBedOccupancy.objects.filter(pk=occ["occupancy_id"], bed_id=bed1.pk).exists()
    assert Bed.objects.get(pk=bed1.pk).status == "OCCUPIED"

    calls = []
    original_lock_rows = kernel.lock_rows

    def spy_lock_rows(model, pks, **kwargs):
        calls.append((model.__name__, list(pks)))
        return original_lock_rows(model, pks, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(kernel, "lock_rows", spy_lock_rows)
        transferred = facade.transfer_bed(
            occ["occupancy_id"], bed2.pk, "需要单间", occ["version"],
            actor=doc, idempotency_key="bt-transfer",
        )
    assert [name for name, _ in calls] == ["Patient", "Encounter", "Bed", "ActiveBedOccupancy"]
    assert calls[2][1] == sorted([bed1.pk, bed2.pk])
    assert transferred["bed_status"] == "OCCUPIED" and transferred["old_bed_status"] == "CLEANING"
    assert ActiveBedOccupancy.objects.filter(pk=occ["occupancy_id"]).count() == 0
    new_occ = ActiveBedOccupancy.objects.get(patient_id=p1["patient_id"])
    assert new_occ.bed_id == bed2.pk and new_occ.status == "OCCUPIED"
    assert Bed.objects.get(pk=bed1.pk).status == "CLEANING"
    assert Bed.objects.get(pk=bed2.pk).status == "OCCUPIED"
    assert BedTransfer.objects.filter(pk=transferred["transfer_id"]).exists()
    events = set(BedOccupancyHistory.objects.filter(patient_id=p1["patient_id"]).values_list("event_type", flat=True))
    assert {"TRANSFER_OUT", "TRANSFER_IN"} <= events

    # 故障注入：旧占用删除、床位更新后新占用落库失败，整事务完整回滚
    occ3 = facade.admit_to_bed(p3["patient_id"], bed4.pk, enc3, actor=doc, idempotency_key="bt-admit3")

    def boom(*args, **kwargs):
        raise kernel.DomainError("INJECTED_FAILURE", "故障注入", 409)

    with monkeypatch.context() as mp:
        mp.setattr(bed_lifecycle_service, "_create_occupancy", boom)
        with pytest.raises(kernel.DomainError) as exc:
            facade.transfer_bed(
                occ3["occupancy_id"], bed5.pk, "故障注入", occ3["version"],
                actor=doc, idempotency_key="bt-transfer-fail",
            )
    assert exc.value.code == "INJECTED_FAILURE"
    assert ActiveBedOccupancy.objects.filter(
        pk=occ3["occupancy_id"], patient_id=p3["patient_id"], bed_id=bed4.pk, status="OCCUPIED",
    ).exists()
    assert Bed.objects.get(pk=bed4.pk).status == "OCCUPIED"
    assert Bed.objects.get(pk=bed5.pk).status == "AVAILABLE"
    assert not BedOccupancyHistory.objects.filter(bed_id=bed4.pk, event_type="TRANSFER_OUT").exists()
    assert not BedTransfer.objects.filter(patient_id=p3["patient_id"]).exists()


@pytest.mark.django_db(transaction=True)
def test_discharge_and_recall_lifecycle():
    ed = make_department("ED")
    admin = make_user("bd_admin", "sys_admin", ed)
    doc = make_user("bd_doc", "inpatient_doc", ed)
    p1 = register_patient(admin, "BED000031")
    p2 = register_patient(admin, "BED000032")
    p3 = register_patient(admin, "BED000033")
    bed1, bed2, bed3, bed4 = (make_bed("ED", f"D0{i}") for i in range(1, 5))
    enc1 = make_encounter(admin, p1["patient_id"], "ED", mode="INPATIENT", key="bd-enc1")["encounter_id"]
    occ = facade.admit_to_bed(p1["patient_id"], bed1.pk, enc1, actor=doc, idempotency_key="bd-admit")

    with pytest.raises(kernel.DomainError) as exc:
        facade.create_discharge_recall(enc1, "未离院召回", actor=doc, idempotency_key="bd-recall-active")
    assert exc.value.code == "ENCOUNTER_NOT_DISCHARGED_409"

    discharged = facade.discharge_patient(
        occ["occupancy_id"], "HOME", actor=doc, expected_version=occ["version"], idempotency_key="bd-discharge",
    )
    assert discharged["status"] == "RELEASED" and discharged["encounter_status"] == "DISCHARGED"
    assert discharged["bed_status"] == "CLEANING"
    assert ActiveBedOccupancy.objects.filter(pk=occ["occupancy_id"]).count() == 0
    enc_obj = Encounter.objects.get(pk=enc1)
    assert enc_obj.status == "DISCHARGED" and enc_obj.ended_at is not None
    assert Bed.objects.get(pk=bed1.pk).status == "CLEANING"
    record = DischargeRecord.objects.get(pk=discharged["discharge_id"])
    assert str(record.occupancy_id) == occ["occupancy_id"] and record.disposition == "HOME"
    assert OutboxEvent.objects.filter(topic="PatientDischarged").exists()
    assert BedOccupancyHistory.objects.filter(occupancy_id=occ["occupancy_id"], event_type="DISCHARGE").exists()

    recall = facade.create_discharge_recall(enc1, "术后复诊", actor=doc, idempotency_key="bd-recall1")
    assert recall["status"] == "OPEN"
    with pytest.raises(kernel.DomainError) as exc:
        facade.create_discharge_recall(enc1, "重复", actor=doc, idempotency_key="bd-recall-dup")
    assert exc.value.code == "RECALL_DUPLICATE_OPEN_409"
    with pytest.raises(kernel.DomainError) as exc:
        facade.recall_admit(
            recall["recall_id"], bed2.pk, new_encounter_id=enc1, actor=doc, idempotency_key="bd-reuse-enc",
        )
    assert exc.value.code == "RECALL_ENCOUNTER_INVALID_422"
    admitted = facade.recall_admit(
        recall["recall_id"], bed2.pk, actor=doc, idempotency_key="bd-recall-admit",
    )
    assert admitted["recall_status"] == "CLOSED" and admitted["bed_status"] == "OCCUPIED"
    assert admitted["new_encounter_id"] != enc1
    new_enc = Encounter.objects.get(pk=admitted["new_encounter_id"])
    assert new_enc.previous_encounter_id == UUID(enc1) and new_enc.status == "ACTIVE"
    assert ActiveBedOccupancy.objects.filter(
        patient_id=p1["patient_id"], encounter_id=admitted["new_encounter_id"], bed_id=bed2.pk, status="OCCUPIED",
    ).exists()

    # 取消召回与到期回收
    enc2 = make_encounter(admin, p2["patient_id"], "ED", mode="INPATIENT", key="bd-enc2")["encounter_id"]
    bed_p2 = make_bed("ED", "D05")
    occ_p2 = facade.admit_to_bed(p2["patient_id"], bed_p2.pk, enc2, actor=doc, idempotency_key="bd-admit-p2")
    facade.discharge_patient(occ_p2["occupancy_id"], "HOME", expected_version=occ_p2["version"], actor=doc,
                             idempotency_key="bd-discharge-p2")
    recall2 = facade.create_discharge_recall(enc2, "复诊取消", actor=doc, idempotency_key="bd-recall2")
    cancelled = facade.cancel_recall(
        recall2["recall_id"], "患者拒绝", recall2["version"], actor=doc, idempotency_key="bd-cancel2",
    )
    assert cancelled["status"] == "CANCELLED"
    with pytest.raises(kernel.DomainError) as exc:
        facade.cancel_recall(recall2["recall_id"], cancelled["version"], actor=doc,
                             idempotency_key="bd-cancel2-again")
    assert exc.value.code == "RECALL_ALREADY_CLOSED_409"
    recall3 = facade.create_discharge_recall(enc2, "到期", actor=doc, idempotency_key="bd-recall3")
    DischargeRecall.objects.filter(pk=recall3["recall_id"]).update(due_at=timezone.now() - timedelta(seconds=1))
    expired = facade.expire_recalls(limit=100, actor=facade.SYSTEM, idempotency_key="bd-expire-recall")
    assert recall3["recall_id"] in expired["recall_ids"]
    assert DischargeRecall.objects.get(pk=recall3["recall_id"]).status == "EXPIRED"

    # 残留占床时召回入床与新建召回均被单床唯一校验拦截
    enc3 = make_encounter(admin, p3["patient_id"], "ED", mode="INPATIENT", key="bd-enc3")["encounter_id"]
    bed_p3 = make_bed("ED", "D06")
    occ_p3 = facade.admit_to_bed(p3["patient_id"], bed_p3.pk, enc3, actor=doc, idempotency_key="bd-admit-p3")
    facade.discharge_patient(occ_p3["occupancy_id"], "HOME", expected_version=occ_p3["version"], actor=doc,
                             idempotency_key="bd-discharge-p3")
    recall4 = facade.create_discharge_recall(enc3, "召回前占床", actor=doc, idempotency_key="bd-recall4")
    enc3b = make_encounter(admin, p3["patient_id"], "ED", mode="INPATIENT", key="bd-enc3b")["encounter_id"]
    facade.admit_to_bed(p3["patient_id"], bed3.pk, enc3b, actor=doc, idempotency_key="bd-admit3")
    with pytest.raises(kernel.DomainError) as exc:
        facade.recall_admit(recall4["recall_id"], bed4.pk, actor=doc, idempotency_key="bd-recall4-admit")
    assert exc.value.code == "RECALL_PATIENT_OCCUPIED_409"
    with pytest.raises(kernel.DomainError) as exc:
        facade.create_discharge_recall(enc3, "仍有活动占床", actor=doc, idempotency_key="bd-recall4-dup")
    assert exc.value.code == "RECALL_PATIENT_OCCUPIED_409"
    assert not ActiveBedOccupancy.objects.filter(bed_id=bed4.pk).exists()


@pytest.mark.django_db(transaction=True)
def test_admit_http_normalizes_blank_optional_uuid_fields():
    from rest_framework.test import APIClient
    ed = make_department("ED")
    admin = make_user("bn_admin", "sys_admin", ed)
    patient = register_patient(admin, "BED000041")
    bed = make_bed("ED", "BN01")
    client = APIClient()
    client.force_authenticate(admin)
    url = "/api/v3/patient-resource/occupancies/admit"
    body = {
        "patient_id": patient["patient_id"], "bed_id": str(bed.pk), "encounter_id": "",
        "attending_id": "", "department_code": "ED", "encounter_mode": "INPATIENT",
    }
    response = client.post(url, body, format="json", HTTP_IDEMPOTENCY_KEY="bn-admit-ok")
    assert response.status_code == 201, response.content
    assert response.json()["encounter_id"]
    assert Encounter.objects.filter(pk=response.json()["encounter_id"]).exists()
    patient2 = register_patient(admin, "BED000042")
    bed2 = make_bed("ED", "BN02")
    bad = client.post(
        url,
        {**body, "patient_id": patient2["patient_id"], "bed_id": str(bed2.pk),
         "attending_id": "not-a-uuid"},
        format="json", HTTP_IDEMPOTENCY_KEY="bn-admit-bad",
    )
    assert bad.status_code == 422
