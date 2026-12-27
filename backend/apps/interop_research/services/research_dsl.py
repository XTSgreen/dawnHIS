"""科研自然语言受限 CriteriaDSL 确定性编译与校验。"""

from __future__ import annotations

import re

from apps.kernel import facade as kernel

from dawn_his.exceptions import DomainError

from .common import canonical_json, digest_text

SCHEMA_VERSION = 1
ALLOWED_FIELDS = {
    "age", "sex", "gender", "diagnosis", "diagnosis_code", "condition", "condition_code",
    "department", "department_code", "visit_type", "encounter_type", "medication", "drug_code",
    "lab", "lab_code", "test_code", "time_window", "patient_id",
}
FORBIDDEN_FIELDS = {
    "name", "patient_name", "mrn", "id_card", "id_number", "phone", "mobile",
    "address", "email", "patient_no", "contact", "insurance_no", "document_no",
}
ALLOWED_OPS = {
    "eq", "ne", "gt", "gte", "lt", "lte", "in", "contains", "between",
    "=", "==", ">", ">=", "<", "<=", "!=",
}
UNIT_DAYS = {"天": 1, "日": 1, "周": 7, "月": 30, "年": 365, "day": 1, "days": 1,
             "week": 7, "weeks": 7, "month": 30, "months": 30, "year": 365, "years": 365}
VAGUE_TERMS = (
    "最近", "近期", "近年", "近来", "年老", "老年", "年轻", "年长", "严重",
    "明显", "较多", "较少", "大量", "少量", "一些", "若干", "适当", "大概",
    "recently", "elderly", "young", "severe", "significant", "many", "few",
    "some", "around",
)
SQL_PATTERNS = (
    r"\bselect\b", r"\binsert\b", r"\bupdate\b", r"\bdelete\b", r"\bdrop\b",
    r"\balter\b", r"\btruncate\b", r"\bunion\b", r"\bjoin\b", r"\bwhere\b",
    r"\bfrom\s+\w+", r"\bcreate\s+table\b", r"\bexec(?:ute)?\b", r"\beval\b",
    r"sqlite_master", r"pg_catalog", r"information_schema",
    r"<\s*/?\s*script", r"javascript:", r"os\.system", r"subprocess",
    r"\.\./", r";", r"--", r"/\*",
)
DIRECT_TERMS = (
    r"(?<![a-zA-Z])name(?![a-zA-Z])", r"\bmrn\b", r"\bid_card\b", r"\bphone\b",
    r"\baddress\b", r"\bemail\b", r"\bpatient_name\b", r"\bpatient_id\b",
    r"\bpatient_no\b", r"姓名", r"身份证", r"手机号", r"联系电话", r"住址",
    r"家庭地址", r"病历号", r"证件号",
)
CONDITION_MAP = {
    "糖尿病": "E11", "2型糖尿病": "E11", "diabetes": "E11",
    "高血压": "I10", "hypertension": "I10",
    "冠心病": "I25", "coronary": "I25",
    "哮喘": "J45", "asthma": "J45",
    "慢阻肺": "J44", "copd": "J44",
    "肺炎": "J18", "pneumonia": "J18",
    "脑梗死": "I63", "stroke": "I63",
    "慢性肾病": "N18", "肾病": "N18",
}
DEPARTMENT_MAP = {
    "心内科": "CARDIOLOGY", "心血管内科": "CARDIOLOGY", "cardiology": "CARDIOLOGY",
    "急诊": "ED", "急诊科": "ED", "emergency": "ED",
    "儿科": "PEDIATRICS", "pediatrics": "PEDIATRICS",
    "内分泌": "ENDOCRINOLOGY", "内分泌科": "ENDOCRINOLOGY",
    "呼吸科": "RESPIRATORY", "呼吸内科": "RESPIRATORY",
    "消化科": "GASTROENTEROLOGY", "神经内科": "NEUROLOGY",
    "妇产科": "OBGYN", "肿瘤科": "ONCOLOGY", "外科": "GENERAL_SURGERY",
}


def validate_criteria(criteria, *, source_text=""):
    if not isinstance(criteria, dict):
        _invalid("criteria 必须为受限 DSL 对象")
    raw_text = canonical_json(criteria).lower()
    _scan_forbidden(raw_text)
    if source_text:
        _scan_forbidden(str(source_text).lower())
    conditions = criteria.get("conditions")
    if conditions is None and criteria.get("field"):
        conditions = [criteria]
    if not isinstance(conditions, list) or not conditions:
        _invalid("criteria 缺少白名单条件")
    clean = []
    for cond in conditions:
        if not isinstance(cond, dict):
            _invalid("条件节点必须为声明式对象")
        field = str(cond.get("field") or "").strip().lower()
        if not field or field in FORBIDDEN_FIELDS or field not in ALLOWED_FIELDS:
            _invalid(f"字段不在白名单: {field or 'empty'}")
        op = str(cond.get("op") or "eq").strip().lower()
        if op not in ALLOWED_OPS:
            _invalid(f"算子不在白名单: {op}")
        value = cond.get("value")
        if value is None or (isinstance(value, str) and not value.strip()):
            _invalid("条件值不能为空")
        if field == "age":
            try:
                number = float(value)
            except (TypeError, ValueError):
                _invalid("年龄必须为数值")
            if number < 0 or number > 130:
                _invalid("年龄超出范围")
            value = int(number) if number.is_integer() else number
        if field in ("sex", "gender"):
            field = "sex"
            value = _normalize_sex(str(value))
            if not value:
                _invalid("性别编码非法")
        if field in ("diagnosis", "condition", "diagnosis_code", "condition_code"):
            field = "diagnosis"
            value = CONDITION_MAP.get(str(value).lower(), CONDITION_MAP.get(str(value), str(value)))
        if field in ("department", "department_code"):
            field = "department"
            value = DEPARTMENT_MAP.get(str(value).lower(), DEPARTMENT_MAP.get(str(value), str(value)))
            value = kernel.registry.vocabularies.normalize_department_code(str(value))
            if not re.match(r"^[A-Za-z0-9_\-]{1,32}$", str(value)):
                value = digest_text(str(value))[:8].upper()
        if field == "time_window":
            value = int(float(value))
            if value <= 0:
                _invalid("时间窗必须大于 0")
        item = {"field": field, "op": op, "value": value}
        if "unit" in cond:
            item["unit"] = str(cond["unit"])
        clean.append(item)
    logic = str(criteria.get("logic") or "AND").upper()
    if logic not in ("AND", "OR"):
        _invalid("组合逻辑仅支持 AND/OR")
    result = {
        "schema_version": SCHEMA_VERSION,
        "logic": logic,
        "conditions": clean,
        "source": str(criteria.get("source") or "rules")[:64],
    }
    if criteria.get("note"):
        result["note"] = str(criteria["note"])[:200]
    return result


def parse_natural_language(text, *, criteria=None, source="rules"):
    if criteria is not None:
        return validate_criteria(criteria)
    raw = str(text or "").strip()
    if not raw:
        _invalid("自然语言描述不能为空")
    lower = raw.lower()
    _scan_forbidden(lower)
    ambiguities = [term for term in VAGUE_TERMS if term in lower]
    if ambiguities:
        raise DomainError(
            "RES_NL_AMBIGUOUS", "纳排条件存在歧义，需要人工澄清", 409,
            {"ambiguities": ambiguities, "requires_confirmation": True},
        )
    conditions = []
    logic = "OR" if ("或" in raw or re.search(r"\bor\b", lower)) else "AND"
    _parse_age(raw, conditions)
    _parse_sex(lower, conditions)
    _parse_department(raw, lower, conditions)
    _parse_conditions(lower, conditions)
    _parse_drug(raw, conditions)
    _parse_lab(raw, conditions)
    _parse_time_window(raw, conditions)
    _parse_visit_type(raw, conditions)
    if not conditions:
        _invalid("未识别到白名单内的结构化条件")
    criteria_obj = {
        "schema_version": SCHEMA_VERSION,
        "logic": logic,
        "conditions": conditions,
        "source": source,
    }
    return validate_criteria(criteria_obj, source_text=raw)


def _invalid(message):
    raise DomainError("RES_NL_SCHEMA_INVALID", message, 422,
                      {"reason": "SCHEMA_OR_FORBIDDEN"})


def _scan_forbidden(text):
    for pattern in SQL_PATTERNS + DIRECT_TERMS:
        if re.search(pattern, text, flags=re.IGNORECASE):
            _invalid("包含禁止的 SQL/脚本/表/直接标识字段")


def _normalize_sex(value):
    text = str(value or "").strip().lower()
    if text in ("m", "male", "男", "男性"):
        return "M"
    if text in ("f", "female", "女", "女性"):
        return "F"
    if text in ("other", "other_sex"):
        return "OTHER"
    return ""


def _parse_age(raw, conditions):
    patterns = [
        (r"(?:年龄\s*)?(?:大于等于|不小于|至少|不低于|≥|>=)\s*(\d+)", "gte"),
        (r"(\d+)\s*(?:岁|周岁)?\s*(?:及)?以上", "gte"),
        (r"(?:年龄\s*)?(?:大于|超过|高于|>)\s*(\d+)", "gt"),
        (r"(\d+)\s*岁?\s*以上", "gte"),
        (r"(?:年龄\s*)?(?:小于等于|不大于|不超过|≤|<=)\s*(\d+)", "lte"),
        (r"(\d+)\s*(?:岁|周岁)?\s*(?:及)?以下", "lte"),
        (r"(?:年龄\s*)?(?:小于|低于|不足|<)\s*(\d+)", "lt"),
        (r"(?:older\s+than|over|at least)\s*(\d+)", "gt"),
        (r"(?:under|below|younger\s+than)\s*(\d+)", "lt"),
        (r"\bage\s*(>=|>|<=|<|=)\s*(\d+)", "age_op"),
    ]
    for pattern, op in patterns:
        match = re.search(pattern, raw, flags=re.IGNORECASE)
        if match:
            if op == "age_op":
                value = int(match.group(2))
                op = {"=": "eq", ">": "gt", ">=": "gte", "<": "lt", "<=": "lte"}[match.group(1)]
            else:
                value = int(match.group(1))
            conditions.append({"field": "age", "op": op, "value": value})
            return


def _parse_sex(lower, conditions):
    if re.search(r"(?<![a-z])(?:female|woman)(?![a-z])|女性|女", lower):
        conditions.append({"field": "sex", "op": "eq", "value": "F"})
    elif re.search(r"(?<![a-z])(?:male|man)(?![a-z])|男性|男", lower):
        conditions.append({"field": "sex", "op": "eq", "value": "M"})


def _parse_department(raw, lower, conditions):
    for token, code in DEPARTMENT_MAP.items():
        if token in lower or token in raw:
            conditions.append({"field": "department", "op": "eq", "value": code})
            return
    match = re.search(
        r"(?:department_code|department|科室编码|科室)\s*[:=]?\s*['\"]?([A-Za-z0-9_\-]{2,32})",
        raw, re.IGNORECASE,
    )
    if match:
        code = DEPARTMENT_MAP.get(match.group(1).lower(), match.group(1).upper())
        conditions.append({"field": "department", "op": "eq", "value": code})


def _parse_conditions(lower, conditions):
    matched = []
    for token, code in sorted(CONDITION_MAP.items(), key=lambda x: -len(x[0])):
        if token in lower and code not in matched:
            matched.append(code)
    if matched:
        for code in matched:
            conditions.append({"field": "diagnosis", "op": "eq", "value": code})
        return
    match = re.search(
        r"(?:diagnosis_code|condition_code|诊断编码|诊断为?|诊断|condition|diagnosis)"
        r"\s*[:=]?\s*['\"]?([A-Za-z][A-Za-z0-9.\-]{1,15})",
        lower,
    )
    if match:
        conditions.append({"field": "diagnosis", "op": "eq", "value": match.group(1).upper()})


def _parse_drug(raw, conditions):
    match = re.search(r"(?:服用|用药|使用|medication|drug)\s*[:=]?\s*([A-Za-z0-9_\-]{2,40})", raw, re.IGNORECASE)
    if match:
        conditions.append({"field": "medication", "op": "eq", "value": match.group(1)})


def _parse_lab(raw, conditions):
    match = re.search(r"(?:检验|化验|检查|lab|test)\s*[:=]?\s*([A-Za-z0-9_\-]{2,40})", raw, re.IGNORECASE)
    if match:
        token = match.group(1)
        if token.upper() not in ("INPATIENT", "OUTPATIENT"):
            conditions.append({"field": "lab", "op": "eq", "value": token})


def _parse_time_window(raw, conditions):
    match = re.search(r"(?:近|过去|within|last)\s*(\d+)\s*(天|日|周|月|年|days?|weeks?|months?|years?)",
                      raw, re.IGNORECASE)
    if not match:
        match = re.search(r"(\d+)\s*(天|日|周|月|年)(?:内|之内|以内)", raw)
    if match:
        unit = match.group(2).lower()
        days = int(match.group(1)) * UNIT_DAYS.get(unit, 1)
        conditions.append({"field": "time_window", "op": "lte", "value": days, "unit": "days"})


def _parse_visit_type(raw, conditions):
    if "住院" in raw or "inpatient" in raw.lower():
        conditions.append({"field": "visit_type", "op": "eq", "value": "INPATIENT"})
    elif "门诊" in raw or "outpatient" in raw.lower():
        conditions.append({"field": "visit_type", "op": "eq", "value": "OUTPATIENT"})
    elif "急诊" in raw or "emergency" in raw.lower():
        conditions.append({"field": "visit_type", "op": "eq", "value": "EMERGENCY"})
