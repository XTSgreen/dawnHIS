"""FHIR 资源映射与领域门面只读候选查询（不复制业务数据）。"""

from __future__ import annotations

from apps.diagnostics import facade as diagnostics
from apps.emr import facade as emr
from apps.orders_med import facade as orders
from apps.patient_resource import facade as pr
from dawn_his.exceptions import DomainError

from .common import uuid_or_none
from .fhir_common import canonical_type, fhir_error
from .fhir_mappers import map_resource

SEARCH_PARAMS = {
    "Patient": {"_id", "identifier", "mrn", "family", "name", "gender", "sex",
                "birthdate", "_lastUpdated", "_count", "_offset", "_page", "page_token",
                "_include", "_revinclude"},
    "Encounter": {"_id", "patient", "subject", "status", "date", "start", "end",
                  "_count", "_offset", "_page", "page_token", "_include", "_revinclude", "_lastUpdated"},
    "Observation": {"_id", "patient", "subject", "encounter", "category", "date", "start", "end",
                    "code", "status", "_count", "_offset", "_page", "page_token", "_include",
                    "_revinclude", "_lastUpdated"},
    "DiagnosticReport": {"_id", "patient", "subject", "encounter", "category", "date", "start", "end",
                         "code", "status", "_count", "_offset", "_page", "page_token", "_include",
                         "_revinclude", "_lastUpdated"},
    "ImagingStudy": {"_id", "patient", "subject", "encounter", "date", "start", "end",
                     "status", "_count", "_offset", "_page", "page_token", "_include",
                     "_revinclude", "_lastUpdated"},
    "Specimen": {"_id", "patient", "subject", "encounter", "status", "identifier", "barcode",
                 "date", "start", "end", "_count", "_offset", "_page", "page_token", "_include",
                 "_revinclude", "_lastUpdated"},
    "MedicationRequest": {"_id", "patient", "subject", "encounter", "status", "code", "date",
                          "start", "end", "identifier", "order_no", "_count", "_offset", "_page",
                          "page_token", "_include", "_revinclude", "_lastUpdated"},
    "MedicationAdministration": {"_id", "patient", "subject", "encounter", "status", "date",
                                 "start", "end", "order", "_count", "_offset", "_page",
                                 "page_token", "_include", "_revinclude", "_lastUpdated"},
    "Condition": {"_id", "patient", "subject", "encounter", "code", "status", "date",
                  "start", "end", "_count", "_offset", "_page", "page_token", "_include",
                  "_revinclude", "_lastUpdated"},
    "AllergyIntolerance": {"_id", "patient", "subject", "code", "status", "_count", "_offset",
                           "_page", "page_token", "_include", "_revinclude", "_lastUpdated"},
    "DocumentReference": {"_id", "patient", "subject", "encounter", "status", "code", "type",
                          "date", "start", "end", "_count", "_offset", "_page", "page_token",
                          "_include", "_revinclude", "_lastUpdated"},
    "Composition": {"_id", "patient", "subject", "encounter", "status", "code", "type",
                    "date", "start", "end", "_count", "_offset", "_page", "page_token",
                    "_include", "_revinclude", "_lastUpdated"},
    "Procedure": {"_id", "patient", "subject", "encounter", "status", "code", "date",
                  "start", "end", "_count", "_offset", "_page", "page_token", "_include",
                  "_revinclude", "_lastUpdated"},
}
INCLUDE_WHITELIST = {
    "DiagnosticReport:subject", "DiagnosticReport:patient", "Observation:subject",
    "Observation:patient", "MedicationRequest:subject", "MedicationRequest:patient",
    "MedicationAdministration:subject", "MedicationAdministration:patient",
    "Condition:subject", "Condition:patient", "AllergyIntolerance:patient",
    "AllergyIntolerance:subject", "DocumentReference:subject", "DocumentReference:patient",
    "Composition:subject", "Composition:patient", "Specimen:subject", "Specimen:patient",
    "Encounter:subject", "Encounter:patient", "Procedure:subject", "Procedure:patient",
    "Patient:general-practitioner",
    "DiagnosticReport:encounter", "Observation:encounter", "MedicationRequest:encounter",
}
REV_INCLUDE_WHITELIST = {
    "Patient:Encounter:patient", "Patient:Observation:patient",
    "Patient:DiagnosticReport:patient", "Patient:MedicationRequest:patient",
    "Patient:MedicationAdministration:patient", "Patient:Condition:patient",
    "Patient:AllergyIntolerance:patient", "Patient:DocumentReference:patient",
    "Patient:Specimen:patient", "Encounter:Observation:encounter",
}


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _clean_none(resource):
    return {k: v for k, v in resource.items() if v is not None}


def _parse_uuid_or_error(value, param="_id"):
    key = uuid_or_none(value)
    if key is None:
        raise fhir_error("FHIR_SEARCH_PARAM_INVALID", f"参数 {param} 不是合法 UUID", 400,
                         issue="invalid", param=param)
    return str(key)


def fetch_resource(rtype, resource_id):
    """返回领域 DTO 或 None；所有读取经上游门面。"""
    rtype = canonical_type(rtype)
    if not rtype:
        raise fhir_error("FHIR_UNSUPPORTED_RESOURCE", "未映射的资源类型", 404, issue="not-supported")
    key = uuid_or_none(resource_id)
    if rtype == "Condition":
        try:
            refs = emr.get_condition_refs(limit=200) or []
        except DomainError:
            raise
        except Exception as exc:
            raise RuntimeError(exc) from exc
        for item in refs:
            if str(item.get("condition_id")) == str(resource_id) or str(item.get("id")) == str(resource_id):
                return item
        return None
    if rtype == "AllergyIntolerance":
        try:
            refs = orders.get_allergy_refs(limit=200) or []
        except Exception as exc:
            raise RuntimeError(exc) from exc
        for item in refs:
            if str(item.get("allergy_id") or item.get("id")) == str(resource_id):
                return item
        return None
    if key is None:
        return None
    try:
        if rtype == "Patient":
            return pr.get_patient_full_ref(str(key))
        if rtype == "Encounter":
            try:
                return pr.get_encounter(str(key))
            except DomainError:
                return None
        if rtype == "Observation":
            return diagnostics.get_report_ref(str(key), "lab")
        if rtype == "DiagnosticReport":
            return diagnostics.get_report_ref(str(key))
        if rtype == "ImagingStudy":
            return diagnostics.get_report_ref(str(key), "imaging")
        if rtype == "Specimen":
            return diagnostics.get_specimen_ref(str(key))
        if rtype == "MedicationRequest":
            return orders.get_order_ref(str(key))
        if rtype == "MedicationAdministration":
            for item in orders.get_mar_refs(limit=200).get("items", []):
                if str(item.get("mar_id") or item.get("id")) == str(key):
                    return item
            return None
        if rtype in ("DocumentReference", "Composition"):
            return emr.get_clinical_doc_ref(str(key))
        if rtype == "Procedure":
            row = orders.get_order_ref(str(key))
            return row if row and str(row.get("order_type") or "").upper() == "PROCEDURE" else None
    except DomainError:
        raise
    except Exception as exc:
        raise RuntimeError(exc) from exc
    return None


def dto_patient_encounter(rtype, dto):
    if not isinstance(dto, dict):
        return None, None
    if rtype == "Patient":
        return str(dto.get("patient_id") or dto.get("id") or "") or None, None
    if rtype == "Encounter":
        return str(dto.get("patient_id") or "") or None, str(dto.get("encounter_id") or dto.get("id") or "") or None
    if rtype in ("Condition", "DocumentReference", "Composition", "Specimen", "MedicationAdministration",
                 "AllergyIntolerance", "MedicationRequest", "Procedure", "Observation",
                 "DiagnosticReport", "ImagingStudy"):
        return str(dto.get("patient_id") or "") or None, str(dto.get("encounter_id") or "") or None
    return None, None


def validate_search_params(rtype, params):
    rtype = canonical_type(rtype)
    if not rtype:
        raise fhir_error("FHIR_UNSUPPORTED_RESOURCE", "未映射的资源类型", 404, issue="not-supported")
    allowed = SEARCH_PARAMS[rtype]
    for key in (params or {}):
        name = str(key)
        if name in ("_include", "_revinclude"):
            values = params[name] if isinstance(params[name], (list, tuple)) else [params[name]]
            for value in values:
                for token in str(value).split(","):
                    token = token.strip()
                    if not token:
                        continue
                    if ":" not in token or token.count(":") > 2:
                        raise fhir_error("FHIR_SEARCH_PARAM_INVALID", f"包含参数非法: {name}", 400,
                                         issue="invalid", param=name)
                    if name == "_include" and token not in INCLUDE_WHITELIST:
                        raise fhir_error("FHIR_SEARCH_PARAM_INVALID", f"包含关系不在白名单: {token}", 400,
                                         issue="invalid", param=name)
                    if name == "_revinclude" and token not in REV_INCLUDE_WHITELIST:
                        raise fhir_error("FHIR_SEARCH_PARAM_INVALID", f"反向包含关系不在白名单: {token}", 400,
                                         issue="invalid", param=name)
            continue
        if name not in allowed:
            raise fhir_error("FHIR_SEARCH_PARAM_INVALID", f"未支持的搜索参数: {name}", 400,
                             issue="invalid", param=name)
        if name in ("page_token", "_page_token", "pageToken"):
            continue
        if "." in name or ".." in name:
            raise fhir_error("FHIR_SEARCH_PARAM_INVALID", f"不允许链式搜索参数: {name}", 400,
                             issue="invalid", param=name)
        value = str(params[name])
        if len(value) > 256 or any(ch in value for ch in (";", "--", "/*", "<script")):
            raise fhir_error("FHIR_SEARCH_PARAM_INVALID", f"参数值非法: {name}", 400,
                             issue="invalid", param=name)
        if name in ("_count", "_offset", "_page") and not value.lstrip("-").isdigit():
            raise fhir_error("FHIR_SEARCH_PARAM_INVALID", f"分页参数必须为整数: {name}", 400,
                             issue="invalid", param=name)
        if name in ("birthdate", "date") and not _valid_date_value(value):
            raise fhir_error("FHIR_SEARCH_PARAM_INVALID", f"日期格式非法: {name}", 400,
                             issue="invalid", param=name)
    return params


def _valid_date_value(value):
    text = str(value or "")
    for token in text.split(","):
        token = token.strip()
        if not token:
            continue
        for prefix in ("ge", "le", "gt", "lt", "eq", "ne"):
            if token.startswith(prefix):
                token = token[len(prefix):]
                break
        part = token.split("T", 1)[0]
        pieces = part.split("-")
        if not all(piece.isdigit() for piece in pieces) or len(pieces) > 3:
            return False
    return True


def _date_part(value):
    text = str(value or "").strip()
    for prefix in ("ge", "le", "gt", "lt", "eq", "ne"):
        if text.startswith(prefix):
            text = text[len(prefix):]
            break
    return text[:10]


def _match_date(raw, wanted):
    if not raw:
        return False
    raw_text = str(raw)[:10]
    wanted_text = str(wanted or "").strip()
    if wanted_text.startswith("ge"):
        return raw_text >= _date_part(wanted_text)
    if wanted_text.startswith("gt"):
        return raw_text > _date_part(wanted_text)
    if wanted_text.startswith("le"):
        return raw_text <= _date_part(wanted_text)
    if wanted_text.startswith("lt"):
        return raw_text < _date_part(wanted_text)
    return raw_text.startswith(_date_part(wanted_text))


def _filter_items(rtype, items, params):
    result = []
    for dto in items:
        if not isinstance(dto, dict):
            continue
        item = dict(dto)
        rid = str(item.get("resource_id") or item.get("patient_id") or item.get("encounter_id") or
                  item.get("order_id") or item.get("mar_id") or item.get("allergy_id") or
                  item.get("report_id") or item.get("specimen_id") or item.get("document_id") or
                  item.get("condition_id") or item.get("id") or "")
        if params.get("_id") is not None:
            wanted = str(params["_id"]).split(",")
            if rid not in wanted and str(item.get("id")) not in wanted:
                continue
        status = params.get("status")
        if status and str(item.get("status") or "").upper() not in {
            s.strip().upper() for s in str(status).split(",") if s.strip()
        }:
            continue
        code = params.get("code")
        if code:
            values = []
            if item.get("code"):
                values.append(str(item.get("code")))
            if item.get("drug_code"):
                values.append(str(item.get("drug_code")))
            if item.get("item_codes"):
                values.extend(str(x) for x in item.get("item_codes") or [])
            if item.get("result_json"):
                values.append(str(item.get("result_json")))
            if item.get("report_json"):
                values.append(str(item.get("report_json")))
            if not any(str(code).lower() in value.lower() for value in values):
                continue
        if params.get("category") and str(params["category"]).lower() not in (
            str(item.get("report_type") or item.get("category") or "").lower(),
            str(item.get("note_type") or "").lower(),
        ):
            continue
        date_wanted = params.get("date") or params.get("_since") or params.get("_lastUpdated")
        if date_wanted:
            dates = [item.get(k) for k in (
                "created_at", "updated_at", "published_at", "started_at",
                "administered_at", "signed_at", "start_at",
            ) if item.get(k)]
            if not any(_match_date(d, date_wanted) for d in dates):
                continue
        start = params.get("start")
        if start:
            dates = [item.get(k) for k in ("created_at", "started_at", "administered_at",
                                            "signed_at", "start_at") if item.get(k)]
            if not any(str(d)[:10] >= _date_part(start) for d in dates):
                continue
        end = params.get("end")
        if end:
            dates = [item.get(k) for k in ("created_at", "started_at", "administered_at",
                                            "signed_at", "start_at") if item.get(k)]
            if not any(str(d)[:10] <= _date_part(end) for d in dates):
                continue
        if params.get("gender") and _gender(item.get("sex")) != str(params["gender"]).lower():
            continue
        if params.get("sex") and str(item.get("sex") or "").upper() != str(params["sex"]).upper():
            continue
        if params.get("birthdate") and not _match_date(item.get("birth_date"), params["birthdate"]):
            continue
        if params.get("mrn") and str(item.get("mrn") or "") != str(params["mrn"]):
            continue
        if params.get("identifier"):
            ident = str(params["identifier"])
            if "|" in ident:
                ident = ident.split("|", 1)[1]
            candidates = [str(item.get(k) or "") for k in ("mrn", "barcode", "order_no", "accession_no")]
            if not any(ident == c for c in candidates):
                continue
        if params.get("family") and str(params["family"]).lower() not in str(item.get("name") or "").lower():
            continue
        if params.get("name") and str(params["name"]).lower() not in str(item.get("name") or "").lower():
            continue
        result.append(item)
    return result


def _search_common(rtype, params):
    def val(name):
        raw = params.get(name)
        return raw[0] if isinstance(raw, (list, tuple)) and raw else raw

    patient_param = val("patient") or val("subject")
    patient_id = None
    if patient_param:
        text = str(patient_param)
        if text.startswith("Patient/"):
            text = text.split("/", 1)[1]
        patient_id = _parse_uuid_or_error(text, "patient" if val("patient") else "subject")
    if patient_id is None and val("patient") and val("subject"):
        pass
    py_patient = _parse_uuid_or_error(val("patient").split("/")[-1], "patient") if val("patient") else None
    py_subject = _parse_uuid_or_error(str(val("subject")).split("/")[-1], "subject") if val("subject") else None
    if py_patient and py_subject and py_patient != py_subject:
        return []
    patient_id = py_patient or py_subject
    encounter_param = val("encounter")
    encounter_id = None
    if encounter_param:
        text = str(encounter_param)
        if text.startswith("Encounter/"):
            text = text.split("/", 1)[1]
        encounter_id = _parse_uuid_or_error(text, "encounter")
    id_param = val("_id")
    if id_param:
        wanted_ids = [x.strip() for x in str(id_param).split(",") if x.strip()]
        for wanted in wanted_ids:
            if rtype != "Condition" and uuid_or_none(wanted) is None:
                raise fhir_error("FHIR_SEARCH_PARAM_INVALID", "参数 _id 不是合法 UUID", 400,
                                 issue="invalid", param="_id")
    limit = 200
    items = []
    try:
        if rtype == "Patient":
            result = pr.search_patients_dto(
                mrn=val("mrn"), identifier=val("identifier"), family=val("family"),
                name=val("name"), gender=val("gender"), sex=val("sex"),
                birthdate=val("birthdate"), patient_id=id_param, limit=limit,
            )
            items = result.get("items", [])
        elif rtype == "Encounter":
            result = pr.list_encounters_dto(
                patient_id=patient_id, encounter_id=encounter_id,
                start=val("start") or val("date"), end=val("end"), limit=limit,
            )
            items = result.get("items", [])
        elif rtype in ("Observation", "DiagnosticReport", "ImagingStudy"):
            kind = "imaging" if rtype == "ImagingStudy" else ("lab" if rtype == "Observation" else None)
            result = diagnostics.search_reports_dto(
                patient_id=patient_id, encounter_id=encounter_id, report_type=kind,
                status=val("status"), code=val("code"), date_from=val("start") or val("date"),
                date_to=val("end"), report_id=id_param, limit=limit,
            )
            items = result.get("items", [])
        elif rtype == "Specimen":
            result = diagnostics.search_specimens_dto(
                patient_id=patient_id, encounter_id=encounter_id, specimen_id=id_param,
                barcode=val("barcode") or val("identifier"), status=val("status"), limit=limit,
            )
            items = result.get("items", [])
        elif rtype in ("MedicationRequest", "Procedure"):
            order_type = "DRUG" if rtype == "MedicationRequest" else "PROCEDURE"
            result = orders.search_orders_dto(
                patient_id=patient_id, encounter_id=encounter_id,
                order_id=id_param if rtype == "MedicationRequest" else None,
                order_no=val("order_no") or val("identifier"), status=val("status"),
                order_type=order_type, drug_code=val("code"),
                start=val("start") or val("date"), end=val("end"), limit=limit,
            )
            items = result.get("items", [])
            if rtype == "Procedure" and id_param:
                items = [x for x in items if str(x.get("order_id") or x.get("id")) in {
                    y.strip() for y in str(id_param).split(",")}]
        elif rtype == "MedicationAdministration":
            result = orders.get_mar_refs(
                patient_id=patient_id, encounter_id=encounter_id, order_id=val("order"), limit=limit,
            )
            items = result.get("items", [])
        elif rtype == "Condition":
            items = emr.get_condition_refs(patient_id=patient_id, encounter_id=encounter_id, limit=limit)
        elif rtype in ("DocumentReference", "Composition"):
            result = emr.search_clinical_docs(
                patient_id=patient_id, encounter_id=encounter_id, document_id=val("_id"),
                status=val("status"), start=val("start") or val("date"),
                end=val("end"), limit=limit,
            )
            items = result.get("items", [])
        elif rtype == "AllergyIntolerance":
            items = orders.get_allergy_refs(patient_id=patient_id, limit=limit)
        else:
            items = []
    except DomainError:
        raise
    except Exception as exc:
        raise RuntimeError(exc) from exc
    return _filter_items(rtype, items, params)
