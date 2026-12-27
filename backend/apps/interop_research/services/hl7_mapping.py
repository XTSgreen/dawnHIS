"""HL7 ADT/ORM/ORU 白名单映射：仅经上游门面、身份隔离、去重与停嘱迟到。"""

from __future__ import annotations

from datetime import datetime, timezone as dt_timezone
from uuid import UUID

from apps.diagnostics import facade as diagnostics
from apps.kernel import facade as kernel
from apps.orders_med import facade as orders
from apps.patient_resource import facade as pr
from dawn_his.exceptions import DomainError

from ..models import HL7Mapping
from .common import canonical_json, digest_json, digest_text, now_utc, uuid_or_none
from .hl7_parser import (
    HL7MessageError, find_segment, hl7_components, hl7_repetitions, hl7_value,
    segments_by_name,
)

ACTIVE_ENCOUNTER_STATUSES = {"ACTIVE", "REGISTERED", "IN_PROGRESS", "PLANNED", "ARRIVED", "IN_CONSULTATION"}
ID_TYPE_MAP = {"MR": "MRN", "MRN": "MRN", "PI": "MRN", "PN": "MRN",
               "SS": "SSN", "SSN": "SSN", "NI": "ID_CARD", "ID": "ID_CARD",
               "ID_CARD": "ID_CARD", "INS": "INSURANCE", "INSURANCE": "INSURANCE"}


def parse_hl7_ts(raw):
    text = str(raw or "").strip()
    if not text:
        return None
    if "T" in text or "-" in text:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt_timezone.utc)
            return parsed.astimezone(dt_timezone.utc)
        except ValueError:
            return None
    tz = dt_timezone.utc
    if len(text) > 4 and text[-5] in "+-":
        sign = 1 if text[-5] == "+" else -1
        offset = text[-4:]
        if offset.isdigit():
            hours, minutes = int(offset[:2]), int(offset[2:])
            from datetime import timedelta
            tz = dt_timezone(sign * timedelta(hours=hours, minutes=minutes))
            text = text[:-5]
    frac = "0"
    if "." in text:
        text, frac = text.split(".", 1)
    digits = text[:14]
    if not digits.isdigit() or len(digits) < 8:
        return None
    year = int(digits[0:4])
    try:
        parsed = datetime(year, int(digits[4:6]), int(digits[6:8]),
                          int(digits[8:10]) if len(digits) >= 10 else 0,
                          int(digits[10:12]) if len(digits) >= 12 else 0,
                          int(digits[12:14]) if len(digits) >= 14 else 0,
                          int((frac + "000000")[:6]), tzinfo=tz)
    except ValueError:
        return None
    return parsed.astimezone(dt_timezone.utc)


def _component_list(field, rep_index):
    if not field:
        return []
    try:
        return [comp[0] if comp else "" for comp in field["repetitions"][rep_index]]
    except (IndexError, KeyError, TypeError):
        return []


def _identifiers(parsed):
    pid = find_segment(parsed, "PID")
    if pid is None:
        return []
    field = (pid.get("fields") or {}).get("3")
    reps = (field or {}).get("repetitions") or []
    result = []
    for index, _rep in enumerate(reps):
        comps = _component_list(field, index)
        value = (comps[0] if comps else "") or ""
        if not str(value).strip():
            continue
        raw_type = (comps[4] if len(comps) > 4 else "") or ""
        issuer = (comps[3] if len(comps) > 3 else "") or ""
        id_type = ID_TYPE_MAP.get(str(raw_type).strip().upper(), str(raw_type).strip().upper() or "MRN")
        result.append({"id_type": id_type, "value": str(value).strip(), "issuer": str(issuer).strip()})
    return result


def resolve_patient(parsed, override_patient_id=None, identifiers_override=None):
    identifiers = identifiers_override or _identifiers(parsed)
    pid = find_segment(parsed, "PID")
    if override_patient_id is None:
        if pid is None or not identifiers:
            raise HL7MessageError("HL7_IDENTITY_UNKNOWN", "缺少可用的院内患者标识，需人工隔离")
    if override_patient_id:
        try:
            patient = pr.get_patient_full_ref(str(override_patient_id))
        except DomainError:
            patient = None
        if not patient:
            raise HL7MessageError("HL7_IDENTITY_UNKNOWN", "人工指定的患者不存在")
        return str(patient.get("patient_id") or patient.get("id") or override_patient_id), patient
    resolution = pr.resolve_external_identity(identifiers=identifiers)
    if resolution.get("status") != "MATCHED" or not resolution.get("patient"):
        reason = "多候选" if resolution.get("status") == "MULTIPLE" else "未映射"
        raise HL7MessageError("HL7_IDENTITY_UNKNOWN", f"外部标识{reason}，需人工隔离")
    patient = resolution["patient"]
    return str(patient.get("patient_id") or patient.get("id")), patient


def _patient_name(parsed):
    comps = hl7_components(parsed, "PID", 5)
    if not comps:
        return ""
    family = comps[0] if len(comps) > 0 else ""
    given = comps[1] if len(comps) > 1 else ""
    if not family and not given and len(comps) > 2:
        return comps[2]
    return f"{family}{given}" if family else given


def _patient_sex(parsed):
    raw = str(hl7_value(parsed, "PID", 8, default="") or "").strip().upper()
    return {"M": "M", "F": "F", "O": "OTHER", "U": "UNKNOWN"}.get(raw, raw[:20])


def resolve_encounter(parsed, patient_id):
    pv1 = find_segment(parsed, "PV1")
    if pv1 is not None:
        visit = str(hl7_value(parsed, "PV1", 19, default="") or "").strip()
        visit_uuid = uuid_or_none(visit)
        if visit_uuid is not None:
            try:
                enc = pr.get_encounter(str(visit_uuid))
            except DomainError:
                enc = None
            if enc:
                if str(enc.get("patient_id")) != str(patient_id):
                    raise HL7MessageError("HL7_PATIENT_MISMATCH", "PV1-19 就诊归属与患者不符")
                return str(enc.get("encounter_id") or visit_uuid), enc
    try:
        ref = pr.get_patient_encounter_ref(patient_id) or {}
    except DomainError:
        raise
    except Exception as exc:
        raise RuntimeError(exc) from exc
    encounters = ref.get("encounters") or []
    for item in encounters:
        if str(item.get("status") or "").upper() in ACTIVE_ENCOUNTER_STATUSES:
            return str(item.get("encounter_id")), item
    if encounters:
        return str(encounters[0].get("encounter_id")), encounters[0]
    return None, None


def _event_time(parsed, kind):
    if kind == "ADT":
        return parse_hl7_ts(hl7_value(parsed, "EVN", 6)) or parse_hl7_ts(
            hl7_value(parsed, "EVN", 2)) or parse_hl7_ts(hl7_value(parsed, "MSH", 7))
    if kind == "ORU":
        obx = find_segment(parsed, "OBX")
        return (parse_hl7_ts(hl7_value(parsed, "MSH", 7)) or
                (parse_hl7_ts(obx["fields"].get("14", {}).get("value") if obx else None)) or
                parse_hl7_ts(hl7_value(parsed, "OBR", 7)))
    return parse_hl7_ts(hl7_value(parsed, "MSH", 7))


def _inbox_event_time(inbox):
    try:
        parsed = inbox.parse_result.parsed_message
    except Exception:
        return None
    kind = parsed.get("message_type")
    return _event_time(parsed, kind)


def _prior_mappings(tenant_id, resource_types, business_key, *, exclude_inbox=None):
    qs = HL7Mapping.objects.filter(
        inbox__tenant_id=str(tenant_id), resource_type__in=tuple(resource_types),
        business_key=str(business_key), outcome="APPLIED",
    ).select_related("inbox").order_by("-created_at")
    if exclude_inbox is not None:
        qs = qs.exclude(inbox_id=exclude_inbox.pk)
    return list(qs[:30])


def _prior_duplicate(tenant_id, resource_type, business_key, request_digest, exclude_inbox):
    qs = HL7Mapping.objects.filter(
        inbox__tenant_id=str(tenant_id), resource_type=resource_type,
        business_key=str(business_key), outcome="APPLIED",
        request_digest=request_digest,
    ).exclude(inbox_id=exclude_inbox.pk).order_by("-created_at")
    return qs.first()


def _is_stale(tenant_id, resource_types, business_key, event_time, inbox):
    if event_time is None:
        return False
    for prior in _prior_mappings(tenant_id, resource_types, business_key, exclude_inbox=inbox):
        prior_time = _inbox_event_time(prior.inbox)
        if prior_time is not None and prior_time > event_time:
            return True
    return False


def _mapping_dto(row):
    return {
        "id": str(row.pk), "mapping_id": str(row.pk), "inbox_id": str(row.inbox_id),
        "resource_type": row.resource_type, "target_id": str(row.target_id) if row.target_id else None,
        "target_module": row.target_module, "command_id": row.command_id,
        "outcome": row.outcome, "reason_code": row.reason_code,
        "business_key": row.business_key, "request_digest": row.request_digest,
    }


def record_mapping(inbox, *, resource_type, business_key, outcome, target_id=None,
                   target_module="", command_id="", request_digest=None, reason_code=""):
    business_key = str(business_key or "")[:128]
    request_digest = request_digest if request_digest and len(str(request_digest)) == 64 else digest_json({
        "inbox": str(inbox.pk), "resource_type": resource_type, "business_key": business_key,
        "outcome": outcome, "target_id": str(target_id or ""),
    })
    key_material = f"{inbox.pk}|{resource_type}|{business_key}"
    idem = digest_text(key_material)[:64]
    existing = (HL7Mapping.objects.filter(idempotency_key=idem).first() or
                HL7Mapping.objects.filter(inbox=inbox, resource_type=resource_type,
                                          business_key=business_key).first())
    if existing is not None:
        existing.target_id = uuid_or_none(target_id)
        existing.target_module = str(target_module or "")[:64]
        existing.command_id = str(command_id or "")[:128]
        existing.request_digest = request_digest
        existing.outcome = outcome
        existing.reason_code = str(reason_code or "")[:64]
        existing.business_key = business_key
        existing.version = int(existing.version) + 1
        existing.save(update_fields=["target_id", "target_module", "command_id", "request_digest",
                                     "outcome", "reason_code", "business_key", "version"])
        return existing
    return HL7Mapping.objects.create(
        inbox=inbox, resource_type=resource_type, target_id=uuid_or_none(target_id),
        target_module=str(target_module or "")[:64], command_id=str(command_id or "")[:128],
        idempotency_key=idem, request_digest=request_digest, outcome=outcome,
        reason_code=str(reason_code or "")[:64], business_key=business_key, version=0,
    )


def _summary(business_key="", *, stale=False, duplicate=False, late=False, error_code=None, extra=None):
    return {"business_key": str(business_key or "")[:128], "stale": stale, "duplicate": duplicate,
            "late_after_stop": late, "error_code": error_code, "extra": extra or {}}


def _process_adt(inbox, parsed, sender, overrides):
    event = parsed.get("trigger_event") or "A01"
    override_pid = (overrides or {}).get("patient_id")
    patient_id, _patient = resolve_patient(parsed, override_pid)
    identifiers = _identifiers(parsed)
    if override_pid and _patient and _patient.get("mrn"):
        identifiers = [{"id_type": "MRN", "value": str(_patient["mrn"]), "issuer": ""}]
    event_time = _event_time(parsed, "ADT")
    if _is_stale(inbox.tenant_id, ("ADT_EVENT",), patient_id, event_time, inbox):
        record_mapping(inbox, resource_type="ADT_EVENT", business_key=patient_id,
                       outcome="IGNORED", target_module="patient_resource",
                       command_id=f"adt:{event}:stale", reason_code="HL7_STALE_OR_OUT_OF_ORDER")
        return _summary(patient_id, stale=True, error_code="HL7_STALE_OR_OUT_OF_ORDER",
                        extra={"patient_id": patient_id, "event": event})
    encounter_id, _enc = resolve_encounter(parsed, patient_id)
    command = {
        "event": event, "identifiers": identifiers, "patient_id": patient_id,
        "name": _patient_name(parsed), "sex": _patient_sex(parsed),
        "birth_date": (str(hl7_value(parsed, "PID", 7, default="") or "")[:8] or None),
        "department_code": (hl7_components(parsed, "PV1", 3, occurrence=0) or [None])[0],
        "encounter_id": encounter_id,
        "mode": "INPATIENT" if str(hl7_value(parsed, "PV1", 2, default="")).upper().startswith("I") else "OUTPATIENT",
        "started_at": parse_hl7_ts(hl7_value(parsed, "PV1", 44)),
        "ended_at": parse_hl7_ts(hl7_value(parsed, "PV1", 45)),
    }
    if command["birth_date"]:
        raw = str(command["birth_date"])
        command["birth_date"] = f"{raw[0:4]}-{raw[4:6]}-{raw[6:8]}" if len(raw) == 8 and raw.isdigit() else None
    cleaned = {k: v for k, v in command.items() if v not in (None, "")}
    result = pr.apply_adt_command(command=cleaned)
    if result.get("stale"):
        record_mapping(inbox, resource_type="ADT_EVENT", business_key=patient_id,
                       outcome="IGNORED", target_id=encounter_id, target_module="patient_resource",
                       command_id=f"adt:{event}:stale", reason_code="HL7_STALE_OR_OUT_OF_ORDER")
        return _summary(patient_id, stale=True, error_code="HL7_STALE_OR_OUT_OF_ORDER",
                        extra={"patient_id": patient_id, "encounter_id": encounter_id, "event": event})
    patient_ref = result.get("patient") or {}
    patient_id = str(patient_ref.get("patient_id") or patient_ref.get("id") or patient_id)
    enc_ref = result.get("encounter") or {}
    encounter_id = str(enc_ref.get("encounter_id") or encounter_id or "") or None
    request_digest = digest_json({"event": event, "patient_id": patient_id,
                                  "encounter_id": str(encounter_id or ""),
                                  "control_id": parsed.get("control_id") or ""})
    command_id = f"adt:{event}:{parsed.get("control_id") or ""}"[:128]
    record_mapping(inbox, resource_type="ADT_EVENT", business_key=patient_id, outcome="APPLIED",
                   target_id=encounter_id or patient_id, target_module="patient_resource",
                   command_id=command_id, request_digest=request_digest)
    record_mapping(inbox, resource_type="PATIENT", business_key=patient_id, outcome="APPLIED",
                   target_id=patient_id, target_module="patient_resource",
                   command_id=command_id, request_digest=request_digest)
    if encounter_id:
        record_mapping(inbox, resource_type="ENCOUNTER", business_key=encounter_id, outcome="APPLIED",
                       target_id=encounter_id, target_module="patient_resource",
                       command_id=command_id, request_digest=request_digest)
    return _summary(patient_id, extra={"patient_id": patient_id, "encounter_id": encounter_id,
                                       "event": event, "updated": result.get("updated")})


def _orm_groups(parsed):
    groups = []
    current = None
    for segment in parsed.get("segments") or []:
        name = segment.get("name")
        if name == "ORC":
            current = {"orc": segment, "obr": None, "rxo": None}
            groups.append(current)
        elif name == "OBR":
            if current is None:
                current = {"orc": None, "obr": segment, "rxo": None}
                groups.append(current)
            elif current.get("obr") is None:
                current["obr"] = segment
        elif name == "RXO" and current is not None and current.get("rxo") is None:
            current["rxo"] = segment
    return groups


def _seg_value(segment, field_no, comp=0):
    if not segment:
        return ""
    field = (segment.get("fields") or {}).get(str(field_no))
    if not isinstance(field, dict):
        return ""
    try:
        return field["repetitions"][0][comp][0] or ""
    except (IndexError, KeyError, TypeError):
        return ""


def _process_orm(inbox, parsed, sender, overrides):
    patient_id, _patient = resolve_patient(parsed, (overrides or {}).get("patient_id"))
    encounter_id, _enc = resolve_encounter(parsed, patient_id)
    if not encounter_id:
        raise HL7MessageError("HL7_MAPPING_INVALID", "缺少可映射的就诊或 PV1-19")
    groups = _orm_groups(parsed)
    if not groups:
        raise HL7MessageError("HL7_MAPPING_INVALID", "缺少 ORC/OBR 医嘱段")
    results = []
    any_duplicate = True
    first_order_no = ""
    actor = str(sender.service_user_id) if sender.service_user_id else str(sender.pk)
    for group in groups:
        orc, obr, rxo = group.get("orc"), group.get("obr"), group.get("rxo")
        order_no = (_seg_value(orc, 2) or _seg_value(orc, 3) or
                    _seg_value(obr, 2) or _seg_value(obr, 3)).strip()
        if not order_no:
            raise HL7MessageError("HL7_MAPPING_INVALID", "缺少医嘱号 ORC-2/ORC-3/OBR-2/OBR-3")
        first_order_no = first_order_no or order_no
        existing = HL7Mapping.objects.filter(
            inbox=inbox, resource_type="ORDER", business_key=order_no[:128],
        ).first()
        if existing is not None and existing.outcome in ("APPLIED", "IGNORED"):
            results.append({"order_no": order_no, "order_id": str(existing.target_id) if existing.target_id else None,
                            "duplicate": existing.outcome == "IGNORED"})
            continue
        drug_code = _seg_value(rxo, 1, 0) or _seg_value(obr, 4, 0)
        if not drug_code:
            raise HL7MessageError("HL7_MAPPING_INVALID", "缺少医嘱项目/药品代码 RXO-1/OBR-4")
        dose = _seg_value(rxo, 2, 0) or _seg_value(obr, 6, 0) or "1"
        dose_unit = _seg_value(rxo, 4, 0) or "mg"
        route = _seg_value(rxo, 5, 0) or "PO"
        freq = _seg_value(rxo, 6, 0) or "QD"
        command = {
            "patient_id": patient_id, "encounter_id": encounter_id, "order_no": order_no,
            "drug_code": drug_code, "dose": dose, "dose_unit": dose_unit,
            "route": route, "freq_code": freq, "order_type": "DRUG", "actor_id": actor,
        }
        result = orders.submit_external_order(command=command)
        target_id = result.get("order_id") or result.get("id")
        duplicate = bool(result.get("duplicate"))
        if not duplicate:
            any_duplicate = False
        digest = digest_json({"order_no": order_no, "drug_code": drug_code, "dose": str(dose),
                              "patient_id": patient_id, "encounter_id": encounter_id})
        record_mapping(inbox, resource_type="ORDER", business_key=order_no[:128],
                       outcome="IGNORED" if duplicate else "APPLIED", target_id=target_id,
                       target_module="orders_med", command_id=f"orm:{order_no}"[:128],
                       request_digest=digest, reason_code="HL7_DUPLICATE" if duplicate else "")
        results.append({"order_no": order_no, "order_id": str(target_id) if target_id else None,
                        "duplicate": duplicate})
    all_duplicate = bool(results) and all(item.get("duplicate") for item in results)
    return _summary(first_order_no, duplicate=all_duplicate,
                    error_code="HL7_DUPLICATE" if all_duplicate else None,
                    extra={"patient_id": patient_id, "encounter_id": encounter_id,
                           "orders": results})


def process_message(inbox, parsed, sender, *, channel=None, overrides=None):
    code = str(parsed.get("message_code") or "")
    if code.startswith("ADT^"):
        return _process_adt(inbox, parsed, sender, overrides or {})
    if code == "ORM^O01":
        return _process_orm(inbox, parsed, sender, overrides or {})
    if code == "ORU^R01":
        from .hl7_oru import _process_oru
        return _process_oru(inbox, parsed, sender, overrides or {}, channel=channel)
    raise HL7MessageError("HL7_UNSUPPORTED_MESSAGE", "不支持的消息类型", ack_code="AR",
                          status_hint="REJECTED")
