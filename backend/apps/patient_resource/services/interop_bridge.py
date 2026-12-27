"""模块 09 桥接：患者/就诊只读 DTO、外部标识解析与 ADT 受控命令。"""

from __future__ import annotations

from datetime import date, datetime
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from ..models import Encounter, Patient, PatientIdentifier
from .common import db_now, error
from .empi import canonical_patient, identifier_hash, normalize_identifier, patient_dto

def utc_iso(value):
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


__all__ = [
    "apply_adt_command", "get_patient_encounter_ref", "get_patient_full_ref",
    "list_encounters_dto", "resolve_external_id", "resolve_external_identity",
    "search_patients_dto", "search_research_subjects",
]


def _uuid(value):
    if value in (None, ""):
        return None
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def _full_patient(row):
    dto = patient_dto(row)
    dto.update({
        "name": row.name, "department_code": row.department_code,
        "birth_date": row.birth_date.isoformat() if row.birth_date else None,
        "created_at": utc_iso(row.created_at), "updated_at": utc_iso(row.updated_at),
    })
    return dto


def get_patient_full_ref(patient_id):
    key = _uuid(patient_id)
    if key is None:
        return None
    row = Patient.objects.filter(pk=key).first()
    if row is None:
        return None
    return _full_patient(canonical_patient(row))


def search_patients_dto(
    *, mrn=None, identifier=None, id_type=None, issuer="", family=None, name=None,
    gender=None, sex=None, birthdate=None, birth_date=None, patient_id=None,
    department_code=None, limit=50, offset=0,
):
    limit = max(0, min(int(limit or 50), 200))
    offset = max(0, int(offset or 0))
    qs = Patient.objects.filter(status="ACTIVE")
    if patient_id not in (None, ""):
        key = _uuid(patient_id)
        qs = qs.filter(pk=key) if key else qs.none()
    if mrn:
        qs = qs.filter(mrn=str(mrn).strip())
    if identifier:
        text = str(identifier).strip()
        if "|" in text:
            parts = text.split("|", 1)
            id_type, identifier = (parts[0] or "MRN"), parts[1]
        else:
            identifier = text
    if identifier and not mrn:
        kind = str(id_type or "MRN").upper()
        if kind in ("MRN", "MR"):
            qs = qs.filter(mrn=str(identifier).strip())
        else:
            try:
                k, c, normalized = normalize_identifier(kind, str(identifier), str(issuer or ""))
                digest = identifier_hash(k, c, normalized)
                ids = PatientIdentifier.objects.filter(
                    id_type=k, issuer=c, status="ACTIVE", normalized_hash=digest,
                ).values_list("patient_id", flat=True)
                qs = qs.filter(pk__in=list(ids))
            except Exception:
                qs = qs.none()
    term = name or family
    if term:
        qs = qs.filter(name__icontains=str(term).strip())
    sex_value = sex or gender
    if sex_value:
        target = str(sex_value).strip().lower()
        mapping = {"male": "M", "m": "M", "男": "M", "female": "F", "f": "F", "女": "F"}
        qs = qs.filter(sex__iexact=mapping.get(target, str(sex_value)))
    bd = birthdate or birth_date
    if bd:
        try:
            qs = qs.filter(birth_date=date.fromisoformat(str(bd)[:10]))
        except ValueError:
            qs = qs.none()
    if department_code:
        qs = qs.filter(department_code=str(department_code))
    rows = list(qs.order_by("mrn", "id")[offset:offset + limit])
    total = qs.count()
    items = [_full_patient(canonical_patient(row)) for row in rows]
    return {"count": total, "total": total, "items": items}


def search_research_subjects(criteria=None, scope=None):
    """科研预览只读最小主体 DTO（仅内部最小字段，不写科研表）。"""
    criteria = criteria if isinstance(criteria, dict) else {}
    scope = scope if isinstance(scope, dict) else {}
    tenant = str(scope.get("tenant_id") or "default")
    rows = []
    for row in Patient.objects.filter(status="ACTIVE").order_by("id"):
        if tenant not in ("default", "", "*") and row.department_code and row.department_code != tenant:
            continue
        age = None
        if row.birth_date:
            today = date.today()
            age = today.year - row.birth_date.year - (
                (today.month, today.day) < (row.birth_date.month, row.birth_date.day)
            )
        if not _match_criteria(criteria, row, age):
            continue
        rows.append({
            "patient_id": str(row.pk), "pseudonym_hint": str(row.pk)[:8],
            "age": age, "sex": row.sex, "department_code": row.department_code,
            "birth_date": row.birth_date.isoformat() if row.birth_date else None,
            "mrn": row.mrn, "version": int(row.version),
            "created_at": utc_iso(row.created_at),
        })
    return {"total": len(rows), "subjects": rows}


def _match_criteria(criteria, row, age):
    conditions = criteria.get("conditions") if isinstance(criteria, dict) else None
    if not conditions and isinstance(criteria, dict) and criteria.get("field"):
        conditions = [criteria]
    logic = str((criteria or {}).get("logic") or "AND").upper() if isinstance(criteria, dict) else "AND"
    results = []
    for cond in conditions or []:
        if not isinstance(cond, dict):
            continue
        field = str(cond.get("field") or "").lower()
        op = str(cond.get("op") or "eq").lower()
        value = cond.get("value")
        if field == "age":
            if age is None:
                results.append(False)
            else:
                results.append(_compare(age, op, value))
        elif field in ("sex", "gender"):
            target = str(value).upper()
            actual = str(row.sex or "").upper()
            results.append(actual in ({target, "M" if target == "男" else "F" if target == "女" else target}))
        elif field in ("department_code", "department"):
            results.append(str(row.department_code or "") == str(value))
        elif field in ("patient_id",):
            results.append(str(row.pk) == str(value))
    if not results:
        return True
    return any(results) if logic == "OR" else all(results)


def _compare(actual, op, expected):
    try:
        if op in ("gt", ">"):
            return actual > float(expected)
        if op in ("gte", ">="):
            return actual >= float(expected)
        if op in ("lt", "<"):
            return actual < float(expected)
        if op in ("lte", "<="):
            return actual <= float(expected)
        if op in ("eq", "=", "=="):
            return actual == float(expected)
        if op in ("ne", "!="):
            return actual != float(expected)
    except (TypeError, ValueError):
        return False
    return False


def resolve_external_identity(id_type=None, value=None, issuer="", identifiers=None):
    """仅按已验证标识解析；返回 UNKNOWN/MATCHED/MULTIPLE，永不使用姓名。"""
    pairs = []
    if isinstance(identifiers, dict):
        pairs = [(identifiers.get("id_type"), identifiers.get("value"), identifiers.get("issuer", ""))]
    elif isinstance(identifiers, list):
        pairs = [(x.get("id_type"), x.get("value"), x.get("issuer", ""))
                 for x in identifiers if isinstance(x, dict)]
    elif id_type or value:
        pairs = [(id_type or "MRN", value, issuer or "")]
    if not pairs:
        return {"status": "UNKNOWN", "patient": None, "candidates": []}
    matched = {}
    for kind_raw, val, iss in pairs:
        kind = str(kind_raw or "MRN").upper()
        text = str(val or "").strip()
        if not text:
            continue
        if kind in ("MRN", "MR"):
            for row in Patient.objects.filter(mrn=text, status="ACTIVE")[:2]:
                matched[str(row.pk)] = row
            continue
        try:
            k, c, normalized = normalize_identifier(kind, text, str(iss or ""))
        except Exception:
            continue
        digest = identifier_hash(k, c, normalized)
        for pid in PatientIdentifier.objects.filter(
            id_type=k, issuer=c, status="ACTIVE", normalized_hash=digest,
        ).values_list("patient_id", flat=True)[:5]:
            row = Patient.objects.filter(pk=pid, status="ACTIVE").first()
            if row is not None:
                matched[str(row.pk)] = row
    if not matched:
        return {"status": "UNKNOWN", "patient": None, "candidates": []}
    if len(matched) > 1:
        return {"status": "MULTIPLE", "patient": None, "candidates": sorted(matched)}
    row = canonical_patient(next(iter(matched.values())))
    return {"status": "MATCHED", "patient": _full_patient(row), "candidates": [str(row.pk)]}


def resolve_external_id(identifier=None, *, id_type=None, value=None, issuer="", **kwargs):
    result = resolve_external_identity(id_type, value, issuer, identifiers=identifier or kwargs.get("identifiers"))
    if result["status"] == "MATCHED":
        return result["patient"]
    if result["status"] == "MULTIPLE":
        error("EMPI_MULTIPLE_MATCH_409", "外部标识匹配多个候选", 409)
    error("EMPI_NOT_FOUND_404", "未找到外部标识映射", 404)


def get_patient_encounter_ref(patient_id):
    key = _uuid(patient_id)
    if key is None:
        return None
    rows = list(Encounter.objects.filter(patient_id=key).order_by("-created_at")[:100])
    return {
        "patient_id": str(key),
        "encounters": [_encounter_ref(row) for row in rows],
        "count": len(rows),
    }


def list_encounters_dto(
    patient_id=None, encounter_id=None, status=None, start=None, end=None,
    department_code=None, attending_id=None, limit=100, offset=0,
):
    qs = Encounter.objects.all()
    if patient_id not in (None, ""):
        key = _uuid(patient_id)
        qs = qs.filter(patient_id=key) if key else qs.none()
    if encounter_id not in (None, ""):
        key = _uuid(encounter_id)
        qs = qs.filter(pk=key) if key else qs.none()
    if attending_id not in (None, ""):
        key = _uuid(attending_id)
        qs = qs.filter(attending_id=key) if key else qs.none()
    if status:
        values = status if isinstance(status, (list, tuple)) else [status]
        qs = qs.filter(status__in=[str(x).upper() for x in values])
    if department_code:
        qs = qs.filter(department_code=str(department_code))
    rows = list(qs.order_by("-created_at"))
    rows = [row for row in rows if _in_time(row.started_at or row.created_at, start, end)]
    total = len(rows)
    offset = max(0, int(offset or 0))
    limit = max(0, min(int(limit or 100), 200))
    return {"count": total, "total": total,
            "items": [_encounter_ref(row) for row in rows[offset:offset + limit]]}


def _encounter_ref(row):
    return {
        "encounter_id": str(row.pk), "patient_id": str(row.patient_id),
        "department_code": row.department_code,
        "attending_id": str(row.attending_id) if row.attending_id else None,
        "mode": row.mode, "status": row.status,
        "started_at": utc_iso(row.started_at), "ended_at": utc_iso(row.ended_at),
        "version": int(row.version), "created_at": utc_iso(row.created_at),
    }


def _in_time(value, start, end):
    if value is None:
        return True
    for bound, is_start in ((start, True), (end, False)):
        if bound in (None, ""):
            continue
        try:
            parsed = datetime.fromisoformat(str(bound).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
        except ValueError:
            continue
        moment = value if value.tzinfo else timezone.make_aware(value)
        if is_start and moment < parsed:
            return False
        if not is_start and moment > parsed:
            return False
    return True


def apply_adt_command(command=None, **kwargs):
    """ADT A01/A04/A08/A02 受控命令：仅基于已映射标识，不按姓名建档。"""
    data = dict(command) if isinstance(command, dict) else {}
    data.update(kwargs)
    event = str(data.get("event") or data.get("action") or data.get("trigger_event") or "A01").upper()
    event = event.split("^")[-1] if "^" in event else event
    event = event.replace("ADT", "").replace("_", "").strip() or "A01"
    identifiers = data.get("identifiers") or data.get("identifier")
    id_type = data.get("id_type") or data.get("identifier_type") or "MRN"
    value = data.get("value") or data.get("identifier_value") or data.get("patient_no") or data.get("mrn")
    resolution = resolve_external_identity(id_type, value, data.get("issuer", ""), identifiers=identifiers)
    if resolution["status"] == "UNKNOWN":
        error("HL7_IDENTITY_UNKNOWN", "外部标识未映射院内患者", 422)
    if resolution["status"] == "MULTIPLE":
        error("HL7_IDENTITY_UNKNOWN", "外部标识匹配多个候选", 422)
    patient_ref = resolution["patient"]
    patient = Patient.objects.get(pk=patient_ref["patient_id"])
    if str(data.get("patient_id") or "") not in ("", "None") and str(data["patient_id"]) != str(patient.pk):
        error("HL7_PATIENT_MISMATCH", "患者标识与院内映射不一致", 422)
    now = db_now()
    with transaction.atomic():
        if event in ("A08", "UPDATE"):
            changed = []
            name = str(data.get("name") or "").strip()
            if name and name != patient.name:
                patient.name = name[:120]
                changed.append("name")
            sex = str(data.get("sex") or "").strip()
            if sex and sex != patient.sex:
                patient.sex = sex[:20]
                changed.append("sex")
            bd = data.get("birth_date")
            if bd:
                try:
                    parsed = date.fromisoformat(str(bd)[:10])
                    if parsed != patient.birth_date:
                        patient.birth_date = parsed
                        changed.append("birth_date")
                except ValueError:
                    pass
            if changed:
                patient.version = int(patient.version) + 1
                patient.updated_at = now
                patient.save(update_fields=[*changed, "version", "updated_at"])
            enc = Encounter.objects.filter(patient=patient).order_by("-created_at").first()
            return {"event": "A08", "patient": _full_patient(patient),
                    "encounter": _encounter_ref(enc) if enc else None, "updated": changed}
        if event in ("A02", "DISCHARGE", "CLOSE"):
            enc_id = data.get("encounter_id")
            enc = None
            if enc_id:
                enc = Encounter.objects.filter(pk=_uuid(enc_id), patient=patient).first()
            if enc is None:
                enc = Encounter.objects.filter(patient=patient).order_by("-created_at").first()
            if enc is None:
                return {"event": "A02", "patient": _full_patient(patient), "encounter": None,
                        "stale": True}
            if enc.status in ("CLOSED", "CANCELLED", "DISCHARGED"):
                return {"event": "A02", "patient": _full_patient(patient),
                        "encounter": _encounter_ref(enc), "stale": True}
            ended = data.get("ended_at") or now
            enc.status = "CLOSED"
            enc.ended_at = ended
            enc.version = int(enc.version) + 1
            enc.updated_at = now
            enc.save(update_fields=["status", "ended_at", "version", "updated_at"])
            return {"event": "A02", "patient": _full_patient(patient),
                    "encounter": _encounter_ref(enc), "stale": False}
        enc_id = data.get("encounter_id")
        enc = Encounter.objects.filter(pk=_uuid(enc_id), patient=patient).first() if enc_id else None
        if enc is None:
            active = Encounter.objects.filter(
                patient=patient, status__in=("ACTIVE", "REGISTERED", "IN_PROGRESS", "PLANNED", "ARRIVED", "IN_CONSULTATION"),
            ).order_by("-created_at").first()
            if active is not None and event in ("A01", "A04", "REGISTER", "ADMIT"):
                enc = active
        if enc is None:
            mode = str(data.get("mode") or ("INPATIENT" if event in ("A01", "ADMIT") else "OUTPATIENT")).upper()
            dept = str(data.get("department_code") or patient.department_code or "ED")
            enc = Encounter.objects.create(
                patient=patient, department_code=dept[:32], mode=mode, status="ACTIVE",
                attending_id=None, started_at=data.get("started_at") or now,
            )
        elif event in ("A04", "A08") and data.get("department_code"):
            new_dept = str(data.get("department_code"))[:32]
            if new_dept != enc.department_code:
                enc.department_code = new_dept
                enc.version = int(enc.version) + 1
                # db updated_at field exists through Versioned
                enc.save(update_fields=["department_code", "version"])
        return {"event": event, "patient": _full_patient(patient),
                "encounter": _encounter_ref(enc), "stale": False}
