"""科研导出策略版本、字段白名单与摘要辅助。"""

from __future__ import annotations

from django.conf import settings

from .common import digest_text

DEIDENT_POLICY_VERSION = "DEIDENT_V1"
POLICY_ALIASES = {"", DEIDENT_POLICY_VERSION, "v1", "V1", "deident_v1", "deident-v1", "1"}
APPROVER_ROLES = {
    "sys_admin", "sec_auditor", "ops_director", "privacy_officer",
    "data_manager", "compliance_officer", "compliance", "dpo",
}
ALLOWED_FIELDS = {
    "subject_id", "pseudonym", "patient_pseudonym", "sex", "gender", "age",
    "age_group", "birth_year", "department", "department_code", "insurance_type",
    "diagnosis", "diagnosis_code", "condition_code", "condition", "medication",
    "medication_code", "drug_code", "lab_code", "test_code", "encounter_type",
    "visit_type", "order_type", "specimen_type", "report_type", "report_status",
    "visit_date", "admission_date", "discharge_date", "event_date", "created_at",
    "updated_at", "visit_count", "status",
}
FORBIDDEN_FIELDS = {
    "name", "patient_name", "mrn", "id_card", "id_number", "phone", "mobile",
    "address", "email", "patient_id", "patient_no", "contact", "insurance_no",
    "cert_no", "document_no", "barcode", "accession_no", "身份证", "姓名",
    "手机号", "地址", "病历号",
}


def _fields_digest(fields):
    return digest_text(",".join(sorted(str(x) for x in fields)))


def _normalize_policy(value):
    text = str(value or "").strip()
    if text in POLICY_ALIASES:
        return DEIDENT_POLICY_VERSION
    return text


def _current_policy_version():
    return _normalize_policy(getattr(settings, "RESEARCH_DEIDENT_POLICY_VERSION", DEIDENT_POLICY_VERSION))

