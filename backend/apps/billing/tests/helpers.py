"""模块 07 测试夹具：科室、员工、患者、就诊、收费目录与跨模块证据。"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from django.utils import timezone

from apps.diagnostics import facade as diag
from apps.kernel.models import Department, StaffUser
from apps.orders_med import facade as orders
from apps.orders_med.models import DrugCatalog, DrugInventoryBatch
from apps.patient_resource import facade as pr

from apps.billing.models import FeeCatalogItem

STRONG = "Prod#Admin2026x"
CLINICAL = {"outpatient_doc", "inpatient_doc", "nurse", "pharmacist"}


def key(prefix="k"):
    return f"{prefix}-{uuid4().hex[:14]}"


def make_department(code="ED", name=None):
    dept, _ = Department.objects.get_or_create(code=code, defaults={"name": name or code})
    return dept


def make_user(username, role="front_desk", department=None, **extra):
    if role in CLINICAL and "license_no" not in extra:
        extra["license_no"] = "LIC-2026-0001"
    extra.setdefault("display_name", username)
    return StaffUser.objects.create_user(
        username=username, password=STRONG, staff_no=f"EMP-{username}-{uuid4().hex[:6]}",
        role=role, department=department, **extra,
    )


def register_patient(admin, identifier, name, department_code="ED"):
    return pr.match_or_register_patient(
        [{"id_type": "PASSPORT", "issuer": "CN", "value": identifier}], name,
        "1990-01-01", "M", channel="STAFF", actor=admin,
        department_code=department_code, idempotency_key=key("reg"),
    )


def make_catalog(code="DRUG-A", unit_price="100.00", charge_kind="DRUG", is_active=True):
    return FeeCatalogItem.objects.create(
        code=code, name=code, charge_kind=charge_kind,
        unit_price=Decimal(str(unit_price)), is_active=is_active, version=1,
    )


def setup_billing(prefix="b", mode="OUTPATIENT"):
    ed = make_department("ED", "急诊科")
    opd = make_department("OPD", "门诊部")
    admin = make_user(f"{prefix}_admin", "sys_admin", ed)
    director = make_user(f"{prefix}_director", "ops_director", ed)
    cashier = make_user(f"{prefix}_cashier", "front_desk", ed)
    doc = make_user(f"{prefix}_doc", "outpatient_doc", ed)
    other_doc = make_user(f"{prefix}_doc2", "outpatient_doc", opd)
    nurse = make_user(f"{prefix}_nurse", "nurse", ed)
    nurse2 = make_user(f"{prefix}_nurse2", "nurse", ed)
    tech = make_user(f"{prefix}_tech", "technician", ed)
    pharmacist = make_user(f"{prefix}_pharm", "pharmacist", ed)
    researcher = make_user(f"{prefix}_research", "researcher", opd)
    patient = register_patient(admin, f"{uuid4().hex[:12].upper()}", f"{prefix}患者")
    encounter = pr.create_encounter(
        patient["patient_id"], "ED", mode=mode, attending_id=doc.pk, actor=admin,
        idempotency_key=key(f"{prefix}-enc"),
    )
    other_patient = register_patient(admin, f"{uuid4().hex[:12].upper()}", f"{prefix}其他患者")
    other_encounter = pr.create_encounter(
        other_patient["patient_id"], "OPD", mode=mode, attending_id=other_doc.pk, actor=admin,
        idempotency_key=key(f"{prefix}-enc2"),
    )
    return {
        "prefix": prefix, "ed": ed, "opd": opd, "admin": admin, "director": director,
        "cashier": cashier, "doc": doc, "other_doc": other_doc, "nurse": nurse,
        "nurse2": nurse2, "tech": tech, "pharmacist": pharmacist,
        "researcher": researcher, "patient": patient,
        "patient_id": patient["patient_id"], "mrn": patient.get("mrn", ""),
        "encounter_id": encounter["encounter_id"], "encounter": encounter,
        "other_patient": other_patient, "other_patient_id": other_patient["patient_id"],
        "other_encounter_id": other_encounter["encounter_id"],
    }


def make_drug_catalog(code="DRUG-A"):
    return DrugCatalog.objects.create(
        drug_code=code, drug_name=code, dose_min=Decimal("0"),
        dose_max=Decimal("1000"), daily_max_dose=Decimal("0"), unit="mg",
        status="ACTIVE", version=1,
    )


def make_order(ctx, drug_code="DRUG-A", dose="10", total_doses=1, freq_code="TEMP"):
    make_drug_catalog(drug_code)
    draft = orders.draft_order(
        ctx["encounter_id"], drug_code, dose, freq_code=freq_code,
        max_doses=int(total_doses) + 2, total_doses=int(total_doses),
        actor=ctx["doc"], idempotency_key=key("draft"),
    )
    verified = orders.verify_order(
        draft["order_id"], expected_version=draft["version"], opinion="ok",
        actor=ctx["doc"], idempotency_key=key("verify"),
    )
    return orders.activate_order(
        draft["order_id"], expected_version=verified["version"], actor=ctx["doc"],
        idempotency_key=key("activate"),
    )


def make_dispensed_order(ctx, drug_code="DRUG-A", dose="10", total_doses=1):
    make_drug_catalog(drug_code)
    draft = orders.draft_order(
        ctx["encounter_id"], drug_code, dose, freq_code="TEMP",
        max_doses=int(total_doses) + 2, total_doses=int(total_doses),
        actor=ctx["doc"], idempotency_key=key("draft"),
    )
    verified = orders.verify_order(
        draft["order_id"], expected_version=draft["version"], opinion="ok",
        actor=ctx["doc"], idempotency_key=key("verify"),
    )
    order = orders.activate_order(
        draft["order_id"], expected_version=verified["version"], actor=ctx["doc"],
        idempotency_key=key("activate"),
    )
    orders.review_order(
        order["order_id"], decision="APPROVED", opinion="通过",
        expected_version=order["version"], actor=ctx["pharmacist"],
        idempotency_key=key("review"),
    )
    orders.generate_execution_plans(
        order["order_id"], actor=ctx["doc"], idempotency_key=key("plans"),
    )
    batch = DrugInventoryBatch.objects.create(
        drug_code=drug_code, warehouse_id="OPD_PHARM", batch_no=f"B-{uuid4().hex[:6]}",
        expiry_date=timezone.localdate() + timedelta(days=30),
        on_hand=Decimal("100"), reserved=Decimal("0"), status="AVAILABLE", version=1,
    )
    dispense = orders.dispense_order(
        order["order_id"], qty=order["authorized_qty"], actor=ctx["pharmacist"],
        idempotency_key=key("dispense"),
    )
    return {"order": order, "batch": batch, "dispense": dispense}


def make_applied_specimen(ctx, order_id=None, barcode=None):
    barcode = barcode or f"BC-{uuid4().hex[:10].upper()}"
    return diag.apply_specimen(
        order_id or ctx.get("order_id"), patient_id=ctx["patient_id"],
        encounter_id=ctx["encounter_id"], item_codes=["K"], barcode=barcode,
        actor=ctx["nurse"], idempotency_key=key("apply"),
    )


def make_rejected_specimen(ctx, order_id=None):
    applied = make_applied_specimen(ctx, order_id=order_id)
    barcode = applied["barcode"]
    collected = diag.collect_specimen(
        applied["specimen_id"], barcode=barcode, actor=ctx["nurse"],
        idempotency_key=key("collect"),
    )
    diag.handover_specimen(collected["specimen_id"], actor=ctx["nurse"],
                           idempotency_key=key("handover"))
    received = diag.receive_specimen(
        collected["specimen_id"], barcode=barcode, actor=ctx["tech"],
        idempotency_key=key("receive"),
    )
    return diag.reject_specimen(
        received["specimen_id"], reason_code="HEMOLYSIS", reason_text="溶血",
        actor=ctx["tech"], idempotency_key=key("reject"),
    )


def make_collected_specimen(ctx, order_id=None):
    applied = make_applied_specimen(ctx, order_id=order_id)
    return diag.collect_specimen(
        applied["specimen_id"], barcode=applied["barcode"], actor=ctx["nurse"],
        idempotency_key=key("collect"),
    )
