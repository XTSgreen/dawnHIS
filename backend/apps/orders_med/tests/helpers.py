"""模块 05 测试公共构建器与业务夹具。"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from django.utils import timezone

from apps.kernel.models import Department, StaffUser
from apps.orders_med import facade
from apps.orders_med.models import DrugCatalog, DrugInventoryBatch, PatientAllergy
from apps.patient_resource import facade as pr

STRONG = "Prod#Admin2026x"
CLINICAL_ROLES = {"outpatient_doc", "inpatient_doc", "nurse", "pharmacist"}


def key(prefix="k"):
    return f"{prefix}-{uuid4().hex[:14]}"


def make_department(code="ED", name=None):
    dept, _ = Department.objects.get_or_create(code=code, defaults={"name": name or code})
    return dept


def make_user(username, role="outpatient_doc", department=None, **extra):
    if role in CLINICAL_ROLES and "license_no" not in extra:
        extra["license_no"] = "LIC-2026-0001"
    extra.setdefault("display_name", username)
    return StaffUser.objects.create_user(
        username=username, password=STRONG, staff_no=f"EMP-{username}", role=role,
        department=department, **extra,
    )


def register_patient(admin, identifier="MED000001", name="测试患者", birth_date="1990-01-01",
                     department_code="ED", key_suffix=None):
    return pr.match_or_register_patient(
        [{"id_type": "PASSPORT", "issuer": "CN", "value": identifier}], name, birth_date, "M",
        channel="STAFF", actor=admin, department_code=department_code,
        idempotency_key=key_suffix or f"om-reg-{identifier}",
    )


def setup_med(prefix="m", mode="OUTPATIENT"):
    ed = make_department("ED", "急诊科")
    opd = make_department("OPD", "门诊部")
    admin = make_user(f"{prefix}_admin", "sys_admin", ed)
    director = make_user(f"{prefix}_director", "ops_director", ed)
    doc = make_user(f"{prefix}_doc", "outpatient_doc" if mode != "INPATIENT" else "inpatient_doc", ed)
    other_doc = make_user(f"{prefix}_other", "outpatient_doc", opd)
    nurse = make_user(f"{prefix}_nurse", "nurse", ed)
    nurse2 = make_user(f"{prefix}_nurse2", "nurse", ed)
    pharmacist = make_user(f"{prefix}_pharm", "pharmacist", ed)
    other_pharm = make_user(f"{prefix}_pharm2", "pharmacist", opd)
    patient = register_patient(
        admin, f"{prefix.upper()}P00001", name=f"{prefix}患者隐私姓名",
        department_code="ED", key_suffix=f"{prefix}-reg",
    )
    encounter = pr.create_encounter(
        patient["patient_id"], "ED", mode=mode, attending_id=doc.pk, actor=admin,
        idempotency_key=key(f"{prefix}-enc"),
    )
    return {
        "prefix": prefix, "ed": ed, "opd": opd, "admin": admin, "director": director,
        "doc": doc, "other_doc": other_doc, "nurse": nurse, "nurse2": nurse2,
        "pharmacist": pharmacist, "other_pharm": other_pharm, "patient": patient,
        "patient_id": patient["patient_id"], "patient_name": patient.get("name", ""),
        "mrn": patient.get("mrn", ""), "encounter_id": encounter["encounter_id"],
        "encounter": encounter, "mode": mode,
    }


def make_catalog(code="DRUG-A", **kwargs):
    defaults = {
        "drug_name": kwargs.pop("drug_name", code),
        "dose_min": Decimal("0"),
        "dose_max": Decimal("100"),
        "daily_max_dose": Decimal("0"),
        "unit": "mg",
        "requires_skin_test": False,
        "min_interval_minutes": 0,
        "prn_max_per_day": 0,
        "interaction_drug_codes": [],
        "cross_reaction_groups": [],
        "allergy_group": "",
        "status": "ACTIVE",
    }
    for field in ("dose_min", "dose_max", "daily_max_dose"):
        if field in kwargs and not isinstance(kwargs[field], Decimal):
            kwargs[field] = Decimal(str(kwargs[field]))
    defaults.update(kwargs)
    return DrugCatalog.objects.create(drug_code=code, **defaults)


def add_allergy(ctx, allergen_code, reaction="皮疹"):
    return PatientAllergy.objects.create(
        patient_id=ctx["patient_id"], allergen_code=allergen_code, allergen_name=allergen_code,
        reaction=reaction, status="ACTIVE", version=1,
    )


def make_batch(drug_code="DRUG-A", warehouse_id=None, batch_no="B1", expiry_date=None,
               on_hand="100", reserved="0", status="AVAILABLE", ctx=None):
    if warehouse_id is None:
        warehouse_id = "IPD_PHARM" if ctx and ctx.get("mode") == "INPATIENT" else "OPD_PHARM"
    if expiry_date is None:
        expiry_date = timezone.localdate() + timedelta(days=30)
    return DrugInventoryBatch.objects.create(
        drug_code=drug_code, warehouse_id=warehouse_id, batch_no=batch_no,
        expiry_date=expiry_date, on_hand=Decimal(str(on_hand)),
        reserved=Decimal(str(reserved)), status=status, version=1,
    )


def make_active_order(ctx, drug_code="DRUG-A", dose="10", freq_code="QD", **order_kwargs):
    payload = {
        "dose": dose, "dose_unit": order_kwargs.pop("dose_unit", "mg"),
        "route": order_kwargs.pop("route", "PO"), "freq_code": freq_code,
        "order_type": order_kwargs.pop("order_type", "DRUG"),
        "start_at": order_kwargs.pop("start_at", None),
        "end_at": order_kwargs.pop("end_at", None),
        "min_interval_minutes": order_kwargs.pop("min_interval_minutes", 0),
        "window_seconds": order_kwargs.pop("window_seconds", 0),
        "max_doses": order_kwargs.pop("max_doses", None),
        "total_doses": order_kwargs.pop("total_doses", None),
        "max_daily_dose": order_kwargs.pop("max_daily_dose", 0),
        "prn_max_per_day": order_kwargs.pop("prn_max_per_day", 0),
        "indication_codes": order_kwargs.pop("indication_codes", None),
        "authorized_qty": order_kwargs.pop("authorized_qty", None),
    }
    payload.update(order_kwargs)
    draft = facade.draft_order(
        ctx["encounter_id"], drug_code, actor=ctx["doc"], idempotency_key=key("draft"),
        **payload,
    )
    verified = facade.verify_order(
        draft["order_id"], expected_version=draft["version"], opinion="核验通过",
        actor=ctx["doc"], idempotency_key=key("verify"),
    )
    return facade.activate_order(
        draft["order_id"], expected_version=verified["version"],
        actor=ctx["doc"], idempotency_key=key("activate"),
    )


def make_plans(ctx, order_id, **plan_kwargs):
    return facade.generate_execution_plans(
        order_id, actor=ctx["doc"], idempotency_key=key("plans"), **plan_kwargs,
    )


def review_approved(ctx, order_id, expected_version=None):
    if expected_version is None:
        order = facade.get_order(order_id, actor=ctx["pharmacist"])
        expected_version = order["version"]
    return facade.review_order(
        order_id, decision="APPROVED", opinion="审方通过", expected_version=expected_version,
        actor=ctx["pharmacist"], idempotency_key=key("review"),
    )


def make_dispensed_order(ctx, drug_code="DRUG-A", dose="10", total_doses=1,
                         plan_kwargs=None, order_kwargs=None, batches=None, qty=None):
    order_kwargs = dict(order_kwargs or {})
    order_kwargs.setdefault("total_doses", total_doses)
    order = make_active_order(ctx, drug_code, dose=dose, **order_kwargs)
    review_approved(ctx, order["order_id"], expected_version=order["version"])
    plans_result = make_plans(ctx, order["order_id"], **(plan_kwargs or {}))
    if batches is None:
        batches = [make_batch(drug_code, ctx=ctx, on_hand=Decimal(dose) * int(total_doses or 1) + Decimal("50"))]
    dispense_qty = qty if qty is not None else order["authorized_qty"]
    dispense = facade.dispense_order(
        order["order_id"], qty=dispense_qty, actor=ctx["pharmacist"],
        idempotency_key=key("dispense"),
    )
    for batch in batches:
        batch.refresh_from_db()
    return {
        "order": facade.get_order(order["order_id"], actor=ctx["doc"]),
        "plans": plans_result["plans"],
        "plan": plans_result["plans"][0] if plans_result["plans"] else None,
        "dispense": dispense,
        "lines": dispense["lines"],
        "batches": batches,
        "batch": batches[0],
    }


def complete_skin_test(ctx, plan_id, drug_code=None, result="NEGATIVE",
                       signer_a=None, signer_b=None):
    ordered = facade.order_skin_test(
        plan_id, drug_code=drug_code, actor=ctx["nurse"], idempotency_key=key("skin-order"),
    )
    recorded = facade.record_skin_test(
        ordered["skin_test_id"], result, actor=ctx["nurse"], idempotency_key=key("skin-record"),
    )
    facade.dual_sign_skin_test(
        recorded["skin_test_id"], password=STRONG, expected_version=recorded["version"],
        actor=signer_a or ctx["nurse"], idempotency_key=key("skin-sign-a"),
    )
    signed = facade.dual_sign_skin_test(
        ordered["skin_test_id"], password=STRONG,
        actor=signer_b or ctx["nurse2"], idempotency_key=key("skin-sign-b"),
    )
    return signed


def issue_token(ctx, order, plan_id, override_type="WINDOW_OVERRIDE", requester=None,
                ttl_seconds=300, password=STRONG, actor=None, key_value=None):
    return facade.issue_override_approval(
        order["patient_id"], order["encounter_id"], order["order_id"], plan_id,
        override_type, "CLINICAL_NECESSITY",
        requester_id=(requester or ctx["nurse"]).pk, ttl_seconds=ttl_seconds,
        password=password, session_id=f"sess-{uuid4().hex[:8]}",
        actor=actor or ctx["doc"], idempotency_key=key_value or key("token"),
    )
