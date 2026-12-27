"""模块 06 测试夹具：科室、员工、患者、就诊、活动医嘱与标本/报告。"""

from __future__ import annotations

import time
from decimal import Decimal
from uuid import uuid4

from apps.diagnostics import facade
from apps.kernel.models import Department, StaffUser
from apps.orders_med import facade as orders
from apps.orders_med.models import DrugCatalog
from apps.patient_resource import facade as pr

STRONG = "Prod#Admin2026x"
CLINICAL_ROLES = {"outpatient_doc", "inpatient_doc", "nurse", "pharmacist"}


def key(prefix="k"):
    return f"{prefix}-{uuid4().hex[:14]}"


def ts():
    return int(time.time())


def make_department(code="ED", name=None):
    dept, _ = Department.objects.get_or_create(code=code, defaults={"name": name or code})
    return dept


def make_user(username, role="outpatient_doc", department=None, **extra):
    if role in CLINICAL_ROLES and "license_no" not in extra:
        extra["license_no"] = "LIC-2026-0001"
    extra.setdefault("display_name", username)
    return StaffUser.objects.create_user(
        username=username, password=STRONG, staff_no=f"EMP-{username}-{uuid4().hex[:6]}",
        role=role, department=department, **extra,
    )


def register_patient(admin, identifier, name, department_code="ED"):
    return pr.match_or_register_patient(
        [{"id_type": "PASSPORT", "issuer": "CN", "value": identifier}],
        name, "1990-01-01", "M", channel="STAFF", actor=admin,
        department_code=department_code, idempotency_key=key("reg"),
    )


def setup_diag(prefix="d", mode="OUTPATIENT", order_status="ACTIVE"):
    ed = make_department("ED", "急诊科")
    opd = make_department("OPD", "门诊部")
    admin = make_user(f"{prefix}_admin", "sys_admin", ed)
    tech = make_user(f"{prefix}_tech", "technician", ed)
    doc = make_user(f"{prefix}_doc", "outpatient_doc", ed)
    other_doc = make_user(f"{prefix}_other", "outpatient_doc", opd)
    other_ed_doc = make_user(f"{prefix}_other_ed", "outpatient_doc", ed)
    nurse = make_user(f"{prefix}_nurse", "nurse", ed)
    nurse2 = make_user(f"{prefix}_nurse2", "nurse", ed)
    researcher = make_user(f"{prefix}_research", "researcher", opd)
    patient = register_patient(admin, f"{uuid4().hex[:12].upper()}", f"{prefix}患者")
    encounter = pr.create_encounter(
        patient["patient_id"], "ED", mode=mode, attending_id=doc.pk, actor=admin,
        idempotency_key=key(f"{prefix}-enc"),
    )
    drug_code = f"DRUG-{prefix.upper()}-{uuid4().hex[:6]}"
    DrugCatalog.objects.create(
        drug_code=drug_code, drug_name=drug_code, dose_min=Decimal("0"),
        dose_max=Decimal("1000"), daily_max_dose=Decimal("0"), unit="mg",
        status="ACTIVE", version=1,
    )
    draft = orders.draft_order(
        encounter["encounter_id"], drug_code, "10", freq_code="TEMP",
        max_doses=10, total_doses=1, actor=doc, idempotency_key=key("draft"),
    )
    verified = orders.verify_order(
        draft["order_id"], expected_version=draft["version"], opinion="ok",
        actor=doc, idempotency_key=key("verify"),
    )
    order = orders.activate_order(
        draft["order_id"], expected_version=verified["version"], actor=doc,
        idempotency_key=key("activate"),
    )
    if order_status == "DISCONTINUED":
        order = orders.discontinue_order(
            order["order_id"], reason_code="CLINICAL_CHANGE",
            expected_version=order["version"], actor=doc, idempotency_key=key("disc"),
        )
    return {
        "prefix": prefix, "ed": ed, "opd": opd, "admin": admin, "tech": tech,
        "doc": doc, "other_doc": other_doc, "other_ed_doc": other_ed_doc,
        "nurse": nurse, "nurse2": nurse2, "researcher": researcher,
        "patient": patient, "patient_id": patient["patient_id"],
        "mrn": patient.get("mrn", ""), "encounter_id": encounter["encounter_id"],
        "encounter": encounter, "order": order, "order_id": order["order_id"],
        "order_no": order["order_no"], "drug_code": drug_code,
    }


def make_applied(ctx, barcode=None, actor=None):
    return facade.apply_specimen(
        ctx["order_id"], patient_id=ctx["patient_id"], encounter_id=ctx["encounter_id"],
        item_codes=["K", "NA"], barcode=barcode, actor=actor or ctx["nurse"],
        idempotency_key=key("apply"),
    )


def make_received(ctx, barcode=None, barcode_on_apply=True):
    code = barcode or f"BC-{uuid4().hex[:10].upper()}"
    applied = facade.apply_specimen(
        ctx["order_id"], patient_id=ctx["patient_id"], encounter_id=ctx["encounter_id"],
        item_codes=["K", "NA"], barcode=code if barcode_on_apply else None,
        actor=ctx["nurse"], idempotency_key=key("apply"),
    )
    collected = facade.collect_specimen(
        applied["specimen_id"], barcode=code, actor=ctx["nurse"],
        idempotency_key=key("collect"),
    )
    if collected["barcode"] != code:
        raise AssertionError("barcode mismatch")
    facade.handover_specimen(collected["specimen_id"], actor=ctx["nurse"],
                             idempotency_key=key("handover"))
    received = facade.receive_specimen(
        collected["specimen_id"], barcode=code, actor=ctx["tech"],
        idempotency_key=key("receive"),
    )
    return received


def make_released_lab(ctx, result_json, specimen=None, actor=None):
    spec = specimen or make_received(ctx)
    draft = facade.create_lab_report(
        spec["specimen_id"], result_json, actor=actor or ctx["tech"],
        idempotency_key=key("lab-draft"),
    )
    verified = facade.verify_lab_report(
        draft["report_id"], expected_version=draft["version"],
        actor=actor or ctx["tech"], idempotency_key=key("lab-verify"),
    )
    released = facade.release_lab_report(
        verified["report_id"], expected_version=verified["version"],
        actor=actor or ctx["tech"], idempotency_key=key("lab-release"),
    )
    return {"specimen": spec, "report": released}


def register_sender(code, sender_type="LIS", secret="sender-secret", actor=None):
    return facade.register_external_sender(
        code, sender_type, shared_secret=secret, actor=actor,
    )


def signed_payload(secret, payload, timestamp=None):
    moment = timestamp if timestamp is not None else ts()
    return facade.sign_payload(secret, payload, moment), moment
