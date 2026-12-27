"""演示医院基础主数据种子：科室、账号、终端、目录、库存、模板、AI 插槽与外部端点。"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal
from uuid import NAMESPACE_URL, uuid5

from django.conf import settings
from django.contrib.auth.hashers import check_password
from django.utils import timezone

from apps.ai_twin import facade as ai_twin
from apps.ai_twin.models import AIPluginSlot
from apps.billing import facade as billing
from apps.billing.models import FeeCatalogItem
from apps.diagnostics import facade as diagnostics
from apps.emr.models import NoteTemplate
from apps.interop_research.models import FHIRClient, HL7Sender
from apps.kernel import facade as kernel_facade
from apps.kernel.facade import DEMO_PASSWORD, DEMO_USERNAMES
from apps.kernel.models import Department, StaffUser
from apps.orders_med.models import (
    DrugCatalog, DrugInventoryBatch, Warehouse,
)
from apps.patient_resource.models import Bed
from apps.realtime import facade as realtime
from apps.realtime.models import WorkstationTerminal

DEPARTMENTS = (
    ("ED", "急诊科", "clinical"),
    ("CARD", "心内科", "clinical"),
    ("RESP", "呼吸内科", "clinical"),
    ("LAB", "检验科", "diagnostics"),
    ("RAD", "影像科", "diagnostics"),
    ("OPD_PHARM", "门诊药房", "pharmacy"),
    ("IPD_PHARM", "住院药房", "pharmacy"),
    ("FIN", "财务收费科", "finance"),
    ("MEDREC", "病案科研科", "research"),
    ("OPS", "院办运营科", "operations"),
)

STAFF_SPECS = {
    "sysadmin": {
        "role": "sys_admin", "dept": "OPS", "display_name": "系统管理员",
        "license_no": "", "stores": [],
    },
    "secauditor": {
        "role": "sec_auditor", "dept": "OPS", "display_name": "安全审计员",
        "license_no": "", "stores": [],
    },
    "frontdesk": {
        "role": "front_desk", "dept": "FIN", "display_name": "前台收费员",
        "license_no": "", "stores": [],
    },
    "outpatientdoc": {
        "role": "outpatient_doc", "dept": "CARD", "display_name": "门诊医生",
        "license_no": "110110202600001", "stores": [],
    },
    "inpatientdoc": {
        "role": "inpatient_doc", "dept": "RESP", "display_name": "住院医生",
        "license_no": "110110202600002", "stores": [],
    },
    "nurse": {
        "role": "nurse", "dept": "ED", "display_name": "责任护士",
        "license_no": "120110202600001", "stores": [],
    },
    "pharmacist": {
        "role": "pharmacist", "dept": "OPD_PHARM", "display_name": "临床药师",
        "license_no": "130110202600001", "stores": ["OPD_PHARM", "IPD_PHARM"],
    },
    "technician": {
        "role": "technician", "dept": "LAB", "display_name": "检验技师",
        "license_no": "", "stores": [],
    },
    "opsdirector": {
        "role": "ops_director", "dept": "OPS", "display_name": "运营总监",
        "license_no": "", "stores": [],
    },
    "researcher": {
        "role": "researcher", "dept": "MEDREC", "display_name": "科研人员",
        "license_no": "", "stores": [],
    },
}

DRUGS = (
    {
        "drug_code": "AMOX-500", "drug_name": "阿莫西林胶囊", "allergy_group": "PENICILLIN",
        "dose_max": "1000", "daily_max_dose": "3000", "unit": "mg", "route": "PO",
        "pack_dose": "500", "price": "18.50",
    },
    {
        "drug_code": "ATOR-20", "drug_name": "阿托伐他汀钙片", "allergy_group": "",
        "dose_max": "80", "daily_max_dose": "80", "unit": "mg", "route": "PO",
        "pack_dose": "20", "price": "35.00",
    },
    {
        "drug_code": "CEF-1G", "drug_name": "注射用头孢曲松钠", "allergy_group": "CEPHALOSPORIN",
        "dose_max": "2000", "daily_max_dose": "4000", "unit": "mg", "route": "IVGTT",
        "pack_dose": "1", "price": "120.00",
    },
    {
        "drug_code": "ASA-100", "drug_name": "阿司匹林肠溶片", "allergy_group": "",
        "dose_max": "300", "daily_max_dose": "300", "unit": "mg", "route": "PO",
        "pack_dose": "100", "price": "12.00",
    },
    {
        "drug_code": "SALB-INH", "drug_name": "沙丁胺醇吸入气雾剂", "allergy_group": "",
        "dose_max": "400", "daily_max_dose": "800", "unit": "ug", "route": "NEB",
        "pack_dose": "1", "price": "45.00",
    },
    {
        "drug_code": "OMEP-20", "drug_name": "奥美拉唑肠溶胶囊", "allergy_group": "",
        "dose_max": "40", "daily_max_dose": "80", "unit": "mg", "route": "PO",
        "pack_dose": "20", "price": "28.00",
    },
)

SERVICE_FEES = (
    ("REG-001", "门诊挂号费", "REGISTRATION", "15.00", "次"),
    ("CONSULT-CARD", "心内科诊察费", "SERVICE", "40.00", "次"),
    ("CONSULT-ED", "急诊诊察费", "SERVICE", "50.00", "次"),
    ("LAB-CBC", "血常规", "SERVICE", "30.00", "次"),
    ("LAB-TROP", "肌钙蛋白I", "SERVICE", "120.00", "次"),
    ("IMG-CT", "胸部CT平扫", "SERVICE", "300.00", "次"),
    ("BED-STD", "普通床位费", "BED", "80.00", "日"),
)

DIAGNOSTIC_CATALOG = (
    ("LAB-CBC", "血常规"),
    ("LAB-TROP", "肌钙蛋白I"),
    ("IMG-CT", "胸部CT平扫"),
)

NOTE_TEMPLATES = {
    "OUTPATIENT": ("门诊病历模板", ["chief_complaint", "assessment", "plan"]),
    "EMERGENCY": ("急诊病历模板", ["chief_complaint", "assessment", "plan"]),
    "PROGRESS": ("住院病程记录模板", ["chief_complaint", "assessment", "plan"]),
}

AI_SLOTS = (
    {
        "slot_key": "triage.redflag.rule", "mode": "RULE_ONLY", "fallback_mode": "RULE_ONLY",
        "owner": "dawn-demo", "purpose": "分诊危急规则",
    },
    {
        "slot_key": "orders.dose.safety.suggest", "mode": "AI_SHADOW", "fallback_mode": "RULE_ONLY",
        "owner": "dawn-demo", "purpose": "用药剂量安全提示",
    },
    {
        "slot_key": "emr.note.summary.suggest", "mode": "AI_HITL", "fallback_mode": "RULE_ONLY",
        "owner": "dawn-demo", "purpose": "病历摘要辅助",
    },
    {
        "slot_key": "research.nl_cohort", "mode": "AI_HITL", "fallback_mode": "RULE_ONLY",
        "owner": "dawn-demo", "purpose": "自然语言科研建队",
    },
)

def _seed_departments() -> dict[str, Department]:
    result: dict[str, Department] = {}
    for code, name, dept_type in DEPARTMENTS:
        dept, _ = Department.objects.get_or_create(
            code=code,
            defaults={"name": name, "dept_type": dept_type, "is_active": True},
        )
        changed = []
        if dept.name != name:
            dept.name = name
            changed.append("name")
        if dept.dept_type != dept_type:
            dept.dept_type = dept_type
            changed.append("dept_type")
        if not dept.is_active:
            dept.is_active = True
            changed.append("is_active")
        if changed:
            dept.save(update_fields=changed)
        result[code] = dept
    return result

def _seed_staff(depts: dict[str, Department]) -> dict[str, StaffUser]:
    users: dict[str, StaffUser] = {}
    for username in DEMO_USERNAMES:
        spec = STAFF_SPECS[username]
        dept = depts[spec["dept"]]
        user = StaffUser.objects.filter(username=username).first()
        if user is None:
            user = StaffUser.objects.create_user(
                username=username, password=DEMO_PASSWORD,
                staff_no=f"EMP-DEMO-{username.upper()}",
                role=spec["role"], display_name=spec["display_name"],
                department=dept, license_no=spec["license_no"],
                assigned_store_codes=list(spec["stores"]),
                is_demo_account=True, is_active=True,
                must_change_password=False,
            )
        else:
            user.role = spec["role"]
            user.display_name = spec["display_name"]
            user.department = dept
            user.license_no = spec["license_no"]
            user.assigned_store_codes = list(spec["stores"])
            user.is_demo_account = True
            user.is_active = True
            user.must_change_password = False
            if not check_password(DEMO_PASSWORD, user.password or ""):
                user.set_password(DEMO_PASSWORD)
            user.save()
        users[username] = user
    return users

def _seed_terminals() -> dict[str, WorkstationTerminal]:
    realtime.ensure_default_terminals()
    specs = kernel_facade.registry.terminals.DEFAULT_TERMINALS
    result: dict[str, WorkstationTerminal] = {}
    for code, name, ttype, dept in specs:
        is_public = ttype in {"KIOSK", "QUEUE_SCREEN", "PHARMACY_SCREEN"}
        terminal = WorkstationTerminal.objects.filter(terminal_code__iexact=code).first()
        if terminal is None:
            terminal = WorkstationTerminal.objects.create(
                terminal_code=code, name=name, terminal_type=ttype,
                department_code=dept, is_public=is_public, is_active=True,
            )
        else:
            terminal.terminal_code = code
            terminal.name = name
            terminal.terminal_type = ttype
            terminal.department_code = dept
            terminal.is_public = is_public
            terminal.is_active = True
            terminal.save()
        result[code] = terminal
    return result

def _seed_pharmacy(admin: StaffUser) -> None:
    for code, name in (("OPD_PHARM", "门诊药房"), ("IPD_PHARM", "住院药房")):
        Warehouse.objects.get_or_create(
            code=code,
            defaults={"name": name, "type": "PHARMACY", "status": "ACTIVE", "version": 1},
        )
    today = timezone.localdate()
    for code, name in DIAGNOSTIC_CATALOG:
        catalog = DrugCatalog.objects.filter(drug_code=code).first()
        if catalog is None:
            DrugCatalog.objects.create(
                drug_code=code, drug_name=name, unit="次", pack_dose=Decimal("1"),
                status="ACTIVE", version=1,
            )
        else:
            catalog.drug_name = name
            catalog.unit = "次"
            catalog.pack_dose = Decimal("1")
            catalog.status = "ACTIVE"
            catalog.save(update_fields=["drug_name", "unit", "pack_dose", "status", "updated_at"])
    for item in DRUGS:
        catalog = DrugCatalog.objects.filter(drug_code=item["drug_code"]).first()
        if catalog is None:
            DrugCatalog.objects.create(
                drug_code=item["drug_code"], drug_name=item["drug_name"],
                allergy_group=item["allergy_group"], cross_reaction_groups=[],
                interaction_drug_codes=[],
                dose_min=Decimal("0"), dose_max=Decimal(item["dose_max"]),
                daily_max_dose=Decimal(item["daily_max_dose"]),
                unit=item["unit"], route=item["route"], requires_skin_test=False,
                pack_dose=Decimal(str(item.get("pack_dose") or "1")),
                min_interval_minutes=0, prn_max_per_day=0, status="ACTIVE", version=1,
            )
        else:
            catalog.drug_name = item["drug_name"]
            catalog.status = "ACTIVE"
            catalog.pack_dose = Decimal(str(item.get("pack_dose") or "1"))
            catalog.save(update_fields=["drug_name", "status", "pack_dose", "updated_at"])
        for warehouse in ("OPD_PHARM", "IPD_PHARM"):
            for suffix, days, on_hand in (("A", 180, "2000.0000"), ("B", 365, "3000.0000")):
                batch_no = f"{item['drug_code']}-{suffix}"
                DrugInventoryBatch.objects.get_or_create(
                    drug_code=item["drug_code"], warehouse_id=warehouse,
                    batch_no=batch_no,
                    defaults={
                        "expiry_date": today + timedelta(days=days),
                        "on_hand": Decimal(on_hand), "reserved": Decimal("0"),
                        "status": "AVAILABLE", "version": 1,
                    },
                )

def _seed_fee_catalog(admin: StaffUser) -> None:
    specs = list(SERVICE_FEES) + [
        (item["drug_code"], item["drug_name"], "DRUG", item["price"], "盒")
        for item in DRUGS
    ]
    for code, name, kind, price, unit in specs:
        if FeeCatalogItem.objects.filter(code=code).exists():
            continue
        billing.create_catalog_item(
            actor=admin,
            code=code, name=name, charge_kind=kind,
            unit_price=Decimal(price), unit=unit, is_active=True,
        )

def _seed_templates() -> None:
    for code, (title, required) in NOTE_TEMPLATES.items():
        NoteTemplate.objects.get_or_create(
            code=code, version=1,
            defaults={
                "schema_json": {
                    "title": title,
                    "type": "object",
                    "required": list(required),
                    "properties": {name: {"type": "string"} for name in required},
                },
                "status": "PUBLISHED",
            },
        )

def _seed_ai_slots(admin: StaffUser) -> None:
    for spec in AI_SLOTS:
        if AIPluginSlot.objects.filter(slot_key=spec["slot_key"]).exists():
            continue
        ai_twin.register_slot(admin, {
            "slot_key": spec["slot_key"], "mode": spec["mode"],
            "fallback_mode": spec["fallback_mode"],
            "input_schema": {
                "type": "object",
                "properties": {"task": {"type": "string"}},
            },
            "output_schema": {"type": "object"},
            "data_scope": {}, "evidence_required": True,
            "min_confidence": "0.0000", "model_version": "dawn-med-14b-ft",
            "prompt_version": "v1", "timeout_ms": 3000, "cost_budget": "1.0000",
            "owner": spec["owner"], "whitelist_tags": [], "enabled": True,
        })

def _seed_external_endpoints(admin: StaffUser) -> None:
    for code, kind in (("LIS-DEMO", "LIS"), ("PACS-DEMO", "PACS")):
        if diagnostics.get_sender(code) is None:
            diagnostics.register_external_sender(
                code, kind, shared_secret=f"demo-{kind.lower()}-secret-2026",
                actor=admin,
            )
    FHIRClient.objects.get_or_create(
        client_id="dawn-demo-fhir",
        defaults={
            "tenant_id": "default", "display_name": "Dawn 演示 FHIR 客户端",
            "auth_mode": "OAUTH2_SMART", "cert_fingerprint": None,
            "smart_scopes": ["user/*.read", "user/*.write"],
            "enabled": True, "purpose_default": "CLINICAL", "version": 0,
        },
    )
    HL7Sender.objects.get_or_create(
        tenant_id="default", sender_code="LIS-DEMO",
        defaults={
            "facility": "LAB", "app": "LIS",
            "cert_fingerprint": "demo-lis-cert-fingerprint",
            "allowed_message_types": [
                "ADT^A01", "ADT^A04", "ADT^A08", "ADT^A02",
                "ORM^O01", "ORU^R01",
            ],
            "enabled": True, "version": 0,
        },
    )

def _seed_beds() -> list[Bed]:
    ward_id = uuid5(NAMESPACE_URL, "https://dawn-his.local/ward/RESP")
    beds: list[Bed] = []
    for index in range(1, 13):
        code = f"RESP-{index:02d}"
        bed, _ = Bed.objects.get_or_create(
            ward_id=ward_id, code=code,
            defaults={
                "department_code": "RESP", "bed_type": "STANDARD",
                "status": "AVAILABLE", "version": 1,
            },
        )
        beds.append(bed)
    return beds

def _seed_micro_plugins(admin: StaffUser) -> None:
    ai_twin.ensure_demo_cardiology_plugin(
        owner_id=str(admin.pk),
        owner_name=str(getattr(admin, "display_name", "") or "系统种子"),
        department_code="CARD",
    )


def seed_reference_data() -> dict:
    if not bool(getattr(settings, "DAWN_DEMO_MODE", False)):
        raise RuntimeError("生产模式禁止执行 seed_hospital")
    depts = _seed_departments()
    users = _seed_staff(depts)
    admin = users["sysadmin"]
    terminals = _seed_terminals()
    _seed_pharmacy(admin)
    _seed_fee_catalog(admin)
    _seed_templates()
    _seed_ai_slots(admin)
    _seed_micro_plugins(admin)
    _seed_external_endpoints(admin)
    beds = _seed_beds()
    return {
        "departments": depts, "users": users, "terminals": terminals,
        "beds": beds, "admin": admin,
    }


__all__ = ["seed_reference_data"]
