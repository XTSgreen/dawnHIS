"""演示临床业务流种子：72 小时典型门急诊/住院/药房/医技/收费闭环。"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.utils import timezone

from apps.billing import facade as billing
from apps.diagnostics import facade as diagnostics
from apps.emr import facade as emr
from apps.kernel.facade import DEMO_PASSWORD
from apps.kernel.models import OutboxEvent
from apps.orders_med import facade as orders
from apps.patient_resource import facade as pr

from .dispense_orchestrator import dispense_with_billing_gate
from .outbox_projector import process_outbox_once
from .seed_data import seed_reference_data

PATIENTS = (
    ("P20260001", "张建国", "1958-05-12", "M"),
    ("P20260002", "李秀兰", "1965-08-20", "F"),
    ("P20260003", "王明", "1978-03-15", "M"),
    ("P20260004", "赵敏", "1990-11-02", "F"),
    ("P20260005", "陈伟", "1982-06-18", "M"),
    ("P20260006", "刘芳", "1975-01-25", "F"),
)


def _register_patients(admin) -> dict[str, dict[str, Any]]:
    patients: dict[str, dict[str, Any]] = {}
    for identifier, name, birth_date, sex in PATIENTS:
        dto = pr.match_or_register_patient(
            [{"id_type": "PASSPORT", "issuer": "CN", "value": identifier}],
            name, birth_date, sex, channel="STAFF", actor=admin,
            department_code="ED", idempotency_key=f"seed:patient:{identifier}",
        )
        patients[identifier] = dto
    return patients


def _make_encounter(admin, patient_id: str, dept: str, mode: str,
                    attending_id: Any, key: str) -> dict[str, Any]:
    return pr.create_encounter(
        patient_id, dept, mode=mode, attending_id=attending_id,
        actor=admin, idempotency_key=key,
    )


def _ensure_card_schedule(admin, doctor) -> str:
    existing = pr.list_schedules(
        department_code="CARD", doctor_id=doctor.pk, status="PUBLISHED", actor=admin,
    )
    if existing:
        return str(existing[0]["schedule_id"])
    now = timezone.now()
    start_at = now - timedelta(minutes=30)
    end_at = now + timedelta(hours=5)
    schedule = pr.publish_schedule(
        doctor.pk, "CARD", start_at, end_at,
        slots=[{"start_at": start_at, "end_at": end_at, "capacity": 20}],
        room_id="R1", actor=admin, idempotency_key="seed:schedule:card:1",
    )
    return str(schedule["schedule_id"])


def _seed_notes(users: dict, encounters: dict[str, str], patients: dict) -> None:
    outpatient = users["outpatientdoc"]
    inpatient = users["inpatientdoc"]
    draft = emr.save_note_draft(
        encounters["p2"], "OUTPATIENT",
        content_json={
            "chief_complaint": "反复胸闷 2 周",
            "assessment": "冠心病 稳定型心绞痛",
            "plan": "阿托伐他汀调脂，完善检验并门诊随访",
            "diagnoses": [{"code": "I25", "display": "冠心病"}],
        },
        actor=outpatient, idempotency_key="seed:note:p2:outpatient:draft",
    )
    if draft.get("status") == "DRAFT":
        emr.sign_note(
            draft["note_id"], expected_version=draft["version"],
            password=DEMO_PASSWORD, actor=outpatient,
            idempotency_key="seed:note:p2:outpatient:sign",
        )
    progress = emr.save_note_draft(
        encounters["p3"], "PROGRESS",
        content_json={
            "chief_complaint": "发热伴咳嗽 3 天",
            "assessment": "社区获得性肺炎",
            "plan": "头孢曲松抗感染，监测体温与炎症指标",
            "diagnoses": [{"code": "J18", "display": "肺炎"}],
        },
        actor=inpatient, idempotency_key="seed:note:p3:progress:draft",
    )
    if progress.get("status") == "DRAFT":
        emr.sign_note(
            progress["note_id"], expected_version=progress["version"],
            password=DEMO_PASSWORD, actor=inpatient,
            idempotency_key="seed:note:p3:progress:sign",
        )
    emr.save_note_draft(
        encounters["p4"], "OUTPATIENT",
        content_json={"chief_complaint": "头晕 1 天", "assessment": "待查", "plan": "观察"},
        actor=outpatient, idempotency_key="seed:note:p4:draft",
    )


def _activate_reviewed_order(doctor, pharmacist, encounter_id: str, drug_code: str,
                             dose: str, route: str, key: str) -> dict[str, Any]:
    draft = orders.draft_order(
        encounter_id, drug_code, dose, dose_unit="mg", route=route,
        freq_code="TEMP", max_doses=1, total_doses=1, max_daily_dose="0",
        actor=doctor, idempotency_key=f"{key}:draft",
    )
    verified = orders.verify_order(
        draft["order_id"], expected_version=draft["version"], opinion="演示核验通过",
        actor=doctor, idempotency_key=f"{key}:verify",
    )
    activated = orders.activate_order(
        draft["order_id"], expected_version=verified["version"],
        actor=doctor, idempotency_key=f"{key}:activate",
    )
    reviewed = orders.review_order(
        activated["order_id"], decision="APPROVED", opinion="演示审方通过",
        expected_version=activated["version"], actor=pharmacist,
        idempotency_key=f"{key}:review",
    )
    return reviewed


def _charge_and_settle(admin, encounter_id: str, source_id: str, charge_kind: str,
                       catalog_code: str, shift_id: str, key: str) -> dict[str, Any]:
    qty = "1"
    if charge_kind == "DRUG":
        qty = str(orders.get_order(source_id, actor=admin)["authorized_qty"])
    charge = billing.post_charge(
        encounter_id=encounter_id, source_type="EXECUTION_PLAN" if charge_kind != "DRUG" else "ORDER",
        source_id=source_id, charge_kind=charge_kind, catalog_code=catalog_code, qty=qty,
        shift_id=shift_id, actor=admin, idempotency_key=f"{key}:charge",
    )
    if charge.get("status") != "SETTLED":
        charge = billing.settle_charge(
            charge["charge_item_id"], actor=admin, idempotency_key=f"{key}:settle",
        )
    return charge


def _seed_diagnostics(technician, nurse, outpatient, order_id: str,
                      patient_id: str, encounter_id: str) -> None:
    barcode = "SPEC-DEMO-P2-001"
    specimen = diagnostics.apply_specimen(
        order_id, patient_id=patient_id, encounter_id=encounter_id,
        item_codes=["TROP", "K"], barcode=barcode, actor=technician,
        idempotency_key="seed:spec:p2:apply",
    )
    collected = diagnostics.collect_specimen(
        specimen["specimen_id"], barcode=barcode, actor=technician,
        idempotency_key="seed:spec:p2:collect",
    )
    diagnostics.handover_specimen(
        collected["specimen_id"], actor=technician,
        idempotency_key="seed:spec:p2:handover",
    )
    received = diagnostics.receive_specimen(
        collected["specimen_id"], barcode=barcode, actor=technician,
        idempotency_key="seed:spec:p2:receive",
    )
    draft = diagnostics.create_lab_report(
        received["specimen_id"],
        {
            "items": [
                {"item_code": "TROP", "value": "5.82", "unit": "ng/mL",
                 "flag": "CRITICAL", "reference_range": "<0.04"},
                {"item_code": "K", "value": "4.1", "unit": "mmol/L",
                 "flag": "NORMAL", "reference_range": "3.5-5.3"},
            ]
        },
        actor=technician, idempotency_key="seed:report:p2:draft",
    )
    verified = diagnostics.verify_lab_report(
        draft["report_id"], expected_version=draft["version"], actor=technician,
        idempotency_key="seed:report:p2:verify",
    )
    diagnostics.release_lab_report(
        verified["report_id"], expected_version=verified["version"], actor=technician,
        idempotency_key="seed:report:p2:release",
    )


def _seed_pharmacy_board_event() -> None:
    if OutboxEvent.objects.filter(
        topic="PHARMACY_CALLED", aggregate_type="seed_pharmacy_board",
        aggregate_id="P2",
    ).exists():
        return
    now = timezone.now()
    OutboxEvent.objects.create(
        topic="PHARMACY_CALLED",
        aggregate_type="seed_pharmacy_board",
        aggregate_id="P2",
        payload_json={
            "pickup_no": "P201", "masked_name": "李*兰",
            "department_code": "OPD_PHARM", "window_code": "2号窗",
            "room_or_window": "2号窗", "status": "CALLED",
            "called_at": now.isoformat(), "display_seq": 201,
        },
        status=OutboxEvent.STATUS_PENDING, retry_count=0,
        available_at=now, created_at=now,
    )


def seed_clinical_flows(reference: dict) -> dict[str, Any]:
    users = reference["users"]
    admin = users["sysadmin"]
    outpatient = users["outpatientdoc"]
    inpatient = users["inpatientdoc"]
    nurse = users["nurse"]
    pharmacist = users["pharmacist"]
    technician = users["technician"]
    frontdesk = users["frontdesk"]
    beds = reference["beds"]

    patients = _register_patients(admin)
    enc1 = _make_encounter(admin, patients["P20260001"]["patient_id"], "ED", "EMERGENCY", None, "seed:enc:p1-ed")
    enc2 = _make_encounter(admin, patients["P20260002"]["patient_id"], "CARD", "OUTPATIENT", outpatient.pk, "seed:enc:p2-card")
    enc3 = _make_encounter(admin, patients["P20260003"]["patient_id"], "RESP", "INPATIENT", inpatient.pk, "seed:enc:p3-resp")
    enc4 = _make_encounter(admin, patients["P20260004"]["patient_id"], "CARD", "OUTPATIENT", outpatient.pk, "seed:enc:p4-card")
    enc5 = _make_encounter(admin, patients["P20260005"]["patient_id"], "ED", "EMERGENCY", None, "seed:enc:p5-ed")
    enc6 = _make_encounter(admin, patients["P20260006"]["patient_id"], "CARD", "OUTPATIENT", outpatient.pk, "seed:enc:p6-card")
    encounters = {
        "p1": enc1["encounter_id"], "p2": enc2["encounter_id"], "p3": enc3["encounter_id"],
        "p4": enc4["encounter_id"], "p5": enc5["encounter_id"], "p6": enc6["encounter_id"],
    }

    # 急诊分诊 + 候诊叫号（公共看板投影来源）
    pr.triage_patient(
        encounters["p1"], 2,
        {"gcs": 15, "spo2": 95, "sbp": 135, "dbp": 82, "hr": 102, "rr": 22,
         "temp": 36.8, "pain": 4},
        chief_complaint="胸痛", reason="急诊预检分诊",
        actor=nurse, idempotency_key="seed:triage:p1",
    )
    pr.enqueue_ticket(
        encounters["p1"], department_code="ED", room_id="R2", ticket_no=101,
        actor=nurse, idempotency_key="seed:queue:p1:enqueue",
    )
    pr.call_next(
        doctor_id=nurse.pk, room_id="R2", session_id="seed-ed-session",
        department_code="ED", device_hash="seed-ed-device",
        actor=nurse, idempotency_key="seed:queue:p1:call",
    )
    schedule_id = _ensure_card_schedule(admin, outpatient)
    pr.enqueue_ticket(
        encounters["p2"], schedule_id=schedule_id, department_code="CARD",
        room_id="R1", ticket_no=102, actor=admin,
        idempotency_key="seed:queue:p2:enqueue",
    )
    pr.call_next(
        doctor_id=outpatient.pk, room_id="R1", session_id="seed-card-session",
        department_code="CARD", device_hash="seed-card-device",
        actor=outpatient, idempotency_key="seed:queue:p2:call",
    )

    # 在院占床（12 张床位中的第一张）
    pr.admit_to_bed(
        patients["P20260003"]["patient_id"], beds[0].pk,
        encounter_id=encounters["p3"], encounter_mode="INPATIENT",
        department_code="RESP", attending_id=inpatient.pk,
        admission_ref="ADM-DEMO-2026-001", actor=inpatient,
        idempotency_key="seed:admit:p3",
    )

    _seed_notes(users, encounters, patients)

    # 收费员班次 + 目录收费单
    shift = billing.open_shift(
        cashier_id=frontdesk.pk, opening_float="500.00",
        actor=frontdesk, idempotency_key="seed:shift:frontdesk:open",
    )
    shift_id = shift["shift_id"]

    order2 = _activate_reviewed_order(
        outpatient, pharmacist, encounters["p2"], "ATOR-20", "20", "PO", "seed:order:p2:ator",
    )
    _charge_and_settle(admin, encounters["p2"], order2["order_id"], "DRUG", "ATOR-20", shift_id, "seed:charge:p2:ator")
    dispense_with_billing_gate(
        pharmacist, order2["order_id"], warehouse_id="OPD_PHARM",
        idempotency_key="seed:dispense:p2:ator",
    )
    _charge_and_settle(admin, encounters["p2"], encounters["p2"], "SERVICE", "CONSULT-CARD", shift_id, "seed:charge:p2:consult")

    order3 = _activate_reviewed_order(
        inpatient, pharmacist, encounters["p3"], "CEF-1G", "1000", "IVGTT", "seed:order:p3:cef",
    )
    _charge_and_settle(admin, encounters["p3"], order3["order_id"], "DRUG", "CEF-1G", shift_id, "seed:charge:p3:cef")
    dispense_with_billing_gate(
        pharmacist, order3["order_id"], warehouse_id="IPD_PHARM",
        idempotency_key="seed:dispense:p3:cef",
    )
    _charge_and_settle(admin, encounters["p3"], encounters["p3"], "BED", "BED-STD", shift_id, "seed:charge:p3:bed")

    _seed_diagnostics(
        technician, nurse, outpatient, order2["order_id"],
        patients["P20260002"]["patient_id"], encounters["p2"],
    )
    _seed_pharmacy_board_event()

    outbox_result = process_outbox_once(limit=300)
    return {
        "patients": len(patients), "encounters": len(encounters),
        "order_ids": [order2["order_id"], order3["order_id"]],
        "shift_id": shift_id, "outbox": outbox_result,
    }


def seed_hospital(*, force: bool = False) -> dict[str, Any]:
    reference = seed_reference_data()
    clinical = seed_clinical_flows(reference)
    return {
        "demo_mode": True,
        "force": bool(force),
        "departments": len(reference["departments"]),
        "users": len(reference["users"]),
        "terminals": len(reference["terminals"]),
        "beds": len(reference["beds"]),
        **clinical,
    }


__all__ = ["seed_clinical_flows", "seed_hospital"]
