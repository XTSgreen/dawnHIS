"""跨模块受控词表、别名归一化与剂量/包装单位换算契约。"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation


ID_TYPES: tuple[str, ...] = (
    "NATIONAL_ID", "CN_ID", "PASSPORT", "PHONE", "HK_ID", "MO_ID", "TW_ID", "OTHER",
)
ID_TYPE_ALIASES: dict[str, str] = {
    "ID_CARD": "NATIONAL_ID",
    "IDENTITY_CARD": "NATIONAL_ID",
    "ID_NUMBER": "NATIONAL_ID",
}

CONSULT_DECISIONS: tuple[str, ...] = ("ACCEPT", "REJECT")
CONSULT_DECISION_ALIASES: dict[str, str] = {
    "ACCEPT": "ACCEPT",
    "ACCEPTED": "ACCEPT",
    "REJECT": "REJECT",
    "REJECTED": "REJECT",
    "DECLINE": "REJECT",
    "DECLINED": "REJECT",
}

ORDER_FREQUENCIES: tuple[str, ...] = (
    "STAT", "TEMP", "FIXED_TIMES", "INTERVAL", "PRN",
)
ORDER_FREQUENCY_ALIASES: dict[str, str] = {
    "STAT": "STAT",
    "ONCE": "STAT",
    "IMMEDIATE": "STAT",
    "TEMP": "TEMP",
    "TEMP_ORDER": "TEMP",
    "FIXED_TIMES": "FIXED_TIMES",
    "FIXED_TIME": "FIXED_TIMES",
    "FIXED": "FIXED_TIMES",
    "INTERVAL": "INTERVAL",
    "PRN": "PRN",
}

PRESCRIPTION_REVIEW_DECISIONS: tuple[str, ...] = ("APPROVED", "REJECTED")
PRESCRIPTION_REVIEW_ALIASES: dict[str, str] = {
    "APPROVE": "APPROVED",
    "APPROVED": "APPROVED",
    "REJECT": "REJECTED",
    "REJECTED": "REJECTED",
    "RETURN": "REJECTED",
}

RETURN_DISPOSITIONS: tuple[str, ...] = ("RESTOCKABLE", "SCRAP")
RETURN_DISPOSITION_ALIASES: dict[str, str] = {
    "RESTOCK": "RESTOCKABLE",
    "RESTOCKABLE": "RESTOCKABLE",
    "SCRAP": "SCRAP",
    "SCRAPPED": "SCRAP",
    "DISCARD": "SCRAP",
}

CRITICAL_VALUE_LEVELS: tuple[str, ...] = (
    "LOW", "HIGH", "CRITICAL_LOW", "CRITICAL_HIGH", "CRITICAL", "PANIC",
)
CRITICAL_LEVELS = CRITICAL_VALUE_LEVELS
CRITICAL_VALUE_LEVEL_ALIASES: dict[str, str] = {
    "L": "LOW",
    "LOW": "LOW",
    "H": "HIGH",
    "HIGH": "HIGH",
    "CRITICAL_LOW": "CRITICAL_LOW",
    "CRITICAL_HIGH": "CRITICAL_HIGH",
    "CRITICAL": "CRITICAL",
    "PANIC": "PANIC",
    "HH": "CRITICAL_HIGH",
    "LL": "CRITICAL_LOW",
}

DEPARTMENT_CODES: tuple[str, ...] = (
    "CARD", "RESP", "ED", "FIN", "PHARM", "LAB", "RAD", "OPS", "RES", "ADMIN",
)
DEPARTMENT_CODE_ALIASES: dict[str, str] = {
    "CARDIOLOGY": "CARD", "CARDIAC": "CARD", "心内科": "CARD",
    "RESPIRATORY": "RESP", "RESPIRATION": "RESP", "呼吸内科": "RESP",
    "EMERGENCY": "ED", "急诊科": "ED",
    "FINANCE": "FIN", "财务收费科": "FIN",
    "PHARMACY": "PHARM", "药房": "PHARM",
    "LABORATORY": "LAB", "检验科": "LAB",
    "RADIOLOGY": "RAD", "IMAGING": "RAD", "影像科": "RAD",
    "OPERATIONS": "OPS", "院办运营科": "OPS",
    "RESEARCH": "RES", "病案科研科": "RES",
    "ADMINISTRATION": "ADMIN",
}

UNIT_ALIASES: dict[str, str] = {
    "MCG": "mcg", "UG": "mcg", "μG": "mcg",
    "MG": "mg", "G": "g", "KG": "kg",
    "ML": "ml", "L": "l",
    "TAB": "tablet", "TABLET": "tablet", "片": "tablet",
    "CAP": "capsule", "CAPSULE": "capsule", "粒": "capsule",
    "BOX": "box", "盒": "box", "支": "vial", "VIAL": "vial",
}

HL7_PAYLOAD_FIELDS: tuple[str, ...] = (
    "raw_payload", "raw", "raw_message", "message", "payload", "body",
)
HL7_RAW_FIELD_ALIASES: tuple[str, ...] = HL7_PAYLOAD_FIELDS
HL7_RAW_FIELDS: tuple[str, ...] = HL7_PAYLOAD_FIELDS
STANDARD_DEPARTMENT_CODES: tuple[str, ...] = DEPARTMENT_CODES


def normalize_id_type(value) -> str:
    text = str(value or "").strip().upper()
    return ID_TYPE_ALIASES.get(text, text)


def normalize_consult_decision(value, accept=None) -> str | None:
    if value is None and accept is not None:
        value = "ACCEPT" if accept else "REJECT"
    text = str(value or "").strip().upper()
    return CONSULT_DECISION_ALIASES.get(text)


def normalize_order_frequency(value) -> str:
    text = str(value or "").strip().upper()
    if text in ORDER_FREQUENCY_ALIASES:
        return ORDER_FREQUENCY_ALIASES[text]
    if text.startswith("Q") and text.endswith("H") and text[1:-1].isdigit():
        return "INTERVAL"
    if text in {"QD", "BID", "TID", "QID"}:
        return "FIXED_TIMES"
    return text


def normalize_review_decision(value) -> str:
    text = str(value or "").strip().upper()
    return PRESCRIPTION_REVIEW_ALIASES.get(text, text)


def normalize_return_disposition(value) -> str:
    text = str(value or "").strip().upper()
    return RETURN_DISPOSITION_ALIASES.get(text, text)


def normalize_critical_level(value) -> str:
    text = str(value or "").strip().upper()
    return CRITICAL_VALUE_LEVEL_ALIASES.get(text, text)


def normalize_department_code(value) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    upper = text.upper()
    return DEPARTMENT_CODE_ALIASES.get(text, DEPARTMENT_CODE_ALIASES.get(upper, upper))


def normalize_unit(value) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    return UNIT_ALIASES.get(text, UNIT_ALIASES.get(text.upper(), text.lower()))


def _decimal(value, field: str) -> Decimal:
    if value is None or isinstance(value, bool):
        raise ValueError(f"{field} 无效")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field} 无效") from exc
    if not number.is_finite() or number <= 0:
        raise ValueError(f"{field} 必须为正数")
    return number


def convert_dose_to_dispense_qty(
    dose,
    dose_unit,
    *,
    pack_strength=None,
    pack_strength_unit=None,
    units_per_package=None,
) -> Decimal:
    """临床剂量换算为包装/计价数量：剂量 / 单包装强度 / 每包装制剂单位数。"""
    dosage = _decimal(dose, "临床剂量")
    unit = normalize_unit(dose_unit)
    if pack_strength is None and units_per_package is None:
        return dosage
    strength = _decimal(pack_strength, "包装强度") if pack_strength is not None else Decimal("1")
    if pack_strength is not None:
        strength_unit = normalize_unit(pack_strength_unit or unit)
        if unit and strength_unit and unit != strength_unit:
            raise ValueError("临床剂量单位与包装强度单位不一致")
    units = (
        _decimal(units_per_package, "每包装单位数")
        if units_per_package is not None else Decimal("1")
    )
    return dosage / strength / units


convert_dose_to_package_qty = convert_dose_to_dispense_qty
convert_dose_to_pack_qty = convert_dose_to_dispense_qty
normalize_identifier_type = normalize_id_type
canonicalize_id_type = normalize_id_type
normalize_consult_response = normalize_consult_decision
normalize_frequency = normalize_order_frequency
normalize_critical_value_level = normalize_critical_level
normalize_dose_unit = normalize_unit
normalize_department = normalize_department_code


def convert_dispense_qty_to_dose(
    packages,
    *,
    pack_strength,
    pack_strength_unit=None,
    units_per_package=None,
) -> tuple[Decimal, str]:
    """包装/计价数量反算临床剂量与单位，用于发药/计费数量口径统一。"""
    package_qty = _decimal(packages, "包装数量")
    strength = _decimal(pack_strength, "包装强度")
    units = (
        _decimal(units_per_package, "每包装单位数")
        if units_per_package is not None else Decimal("1")
    )
    return package_qty * strength * units, normalize_unit(pack_strength_unit)


def pick_hl7_payload_field(data) -> tuple[str | None, object]:
    if not isinstance(data, dict):
        return None, None
    for key in HL7_PAYLOAD_FIELDS:
        if data.get(key) is not None:
            return key, data[key]
    return None, None


def vocabulary_catalog() -> dict:
    return {
        "id_types": list(ID_TYPES),
        "id_type_aliases": dict(ID_TYPE_ALIASES),
        "consult_decisions": list(CONSULT_DECISIONS),
        "consult_decision_aliases": dict(CONSULT_DECISION_ALIASES),
        "order_frequencies": list(ORDER_FREQUENCIES),
        "order_frequency_aliases": dict(ORDER_FREQUENCY_ALIASES),
        "prescription_review_decisions": list(PRESCRIPTION_REVIEW_DECISIONS),
        "prescription_review_aliases": dict(PRESCRIPTION_REVIEW_ALIASES),
        "return_dispositions": list(RETURN_DISPOSITIONS),
        "return_disposition_aliases": dict(RETURN_DISPOSITION_ALIASES),
        "critical_value_levels": list(CRITICAL_VALUE_LEVELS),
        "department_codes": list(DEPARTMENT_CODES),
        "department_code_aliases": dict(DEPARTMENT_CODE_ALIASES),
        "units": dict(UNIT_ALIASES),
        "hl7_payload_fields": list(HL7_PAYLOAD_FIELDS),
    }
