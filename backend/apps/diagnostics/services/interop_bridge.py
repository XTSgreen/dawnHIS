"""模块 09 互通/科研复用桥接：统一策略快照、只读 DTO、映射与 HL7 结果接入。"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from uuid import UUID, uuid4

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.orders_med import facade as orders

from ..models import AccessPolicy, FhirResourceMap, ImagingReport, LabReport, Specimen
from .common import canonical_json, db_now, error, jsonable, utc_iso, uuid_value
from .reports_common import ensure_fhir_map, imaging_report_dto, lab_report_dto, snapshot_hash
from .specimen_common import specimen_dto


def policy_snapshot(tenant_id="default", policy_version=None):
    """返回当前统一策略版本摘要；策略行变化即产生新版本。"""
    rows = list(
        AccessPolicy.objects.filter(status="ACTIVE")
        .order_by("role_code", "resource_type", "action", "version", "id")
        .values(
            "id", "role_code", "resource_type", "action", "version", "status",
            "scope_rule", "field_mask", "effective_from", "effective_to",
        )
    )
    material = {
        "tenant_id": str(tenant_id or "default"),
        "policies": [
            {**row, "id": str(row["id"]), "effective_from": utc_iso(row["effective_from"]),
             "effective_to": utc_iso(row["effective_to"])}
            for row in rows
        ],
    }
    version = hashlib.sha256(canonical_json(material).encode("utf-8")).hexdigest()
    if policy_version is not None and str(policy_version) not in ("", "current"):
        if str(policy_version) != version:
            return {
                "policy_version": version, "version": version,
                "requested_policy_version": str(policy_version),
                "tenant_id": material["tenant_id"], "policy_count": len(rows),
                "current": False, "valid": False,
            }
    return {
        "policy_version": version, "version": version,
        "tenant_id": material["tenant_id"], "policy_count": len(rows),
        "current": True, "valid": True,
    }


def get_specimen_ref(specimen_id):
    key = _uuid(specimen_id)
    if key is None:
        return None
    row = Specimen.objects.filter(pk=key).first()
    return specimen_dto(row) if row is not None else None


def get_report_ref(report_id, report_type=None):
    key = _uuid(report_id)
    if key is None:
        return None
    lab = LabReport.objects.filter(pk=key).first()
    if lab is not None and report_type in (None, "", "lab", "DiagnosticReport", "Observation"):
        return lab_report_dto(lab) | {"report_type": "lab"}
    imaging = ImagingReport.objects.filter(pk=key).first()
    if imaging is not None and report_type in (None, "", "imaging", "ImagingStudy", "DiagnosticReport"):
        return imaging_report_dto(imaging) | {"report_type": "imaging"}
    return None


def search_reports_dto(
    patient_id=None, encounter_id=None, report_type=None, status=None,
    code=None, date_from=None, date_to=None, report_id=None, order_id=None,
    limit=100, offset=0,
):
    limit = max(0, min(int(limit or 100), 200))
    offset = max(0, int(offset or 0))
    items = []
    kind = str(report_type or "").lower()
    if kind in ("", "lab", "diagnosticreport", "observation", "all"):
        qs = LabReport.objects.all()
        if patient_id not in (None, ""):
            key = _uuid(patient_id)
            qs = qs.filter(patient_id=key) if key else qs.none()
        if encounter_id not in (None, ""):
            key = _uuid(encounter_id)
            qs = qs.filter(encounter_id=key) if key else qs.none()
        if status:
            qs = qs.filter(status=str(status).upper())
        if report_id not in (None, ""):
            key = _uuid(report_id)
            qs = qs.filter(pk=key) if key else qs.none()
        if order_id not in (None, ""):
            key = _uuid(order_id)
            qs = qs.filter(order_id=key) if key else qs.none()
        rows = list(qs.order_by("-created_at"))
        if code:
            rows = [r for r in rows if _contains_code(r.result_json, code)]
        for row in rows:
            if _in_window(row.published_at or row.created_at, date_from, date_to):
                items.append(lab_report_dto(row) | {"report_type": "lab"})
    if kind in ("", "imaging", "imagingstudy", "diagnosticreport", "all"):
        qs = ImagingReport.objects.all()
        if patient_id not in (None, ""):
            key = _uuid(patient_id)
            qs = qs.filter(patient_id=key) if key else qs.none()
        if encounter_id not in (None, ""):
            key = _uuid(encounter_id)
            qs = qs.filter(encounter_id=key) if key else qs.none()
        if status:
            qs = qs.filter(status=str(status).upper())
        if report_id not in (None, ""):
            key = _uuid(report_id)
            qs = qs.filter(pk=key) if key else qs.none()
        if order_id not in (None, ""):
            key = _uuid(order_id)
            qs = qs.filter(order_id=key) if key else qs.none()
        rows = list(qs.order_by("-created_at"))
        if code:
            rows = [r for r in rows if _contains_code(r.report_json, code)]
        for row in rows:
            if _in_window(row.published_at or row.created_at, date_from, date_to):
                items.append(imaging_report_dto(row) | {"report_type": "imaging"})
    items.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
    total = len(items)
    return {"count": total, "total": total, "items": items[offset:offset + limit]}


search_specimens_reports = search_reports_dto


def resolve_specimen_accession(accession_no=None, barcode=None):
    text = str(accession_no or barcode or "").strip()
    if not text:
        return None
    specimen = Specimen.objects.filter(barcode=text).first()
    if specimen is not None:
        return specimen_dto(specimen)
    imaging = ImagingReport.objects.filter(accession_no=text).order_by("-created_at").first()
    if imaging is not None:
        specimen = Specimen.objects.filter(order_id=imaging.order_id).first()
        if specimen is not None:
            return specimen_dto(specimen)
    return None


def map_fhir_report(report, report_type=None):
    """领域报告 DTO -> 受控 FHIR 资源（显式白名单字段）。"""
    if not isinstance(report, dict):
        report = get_report_ref(report, report_type) or {}
    kind = str(report_type or report.get("report_type") or
               ("imaging" if report.get("accession_no") else "lab")).lower()
    rid = str(report.get("report_id") or report.get("id") or "")
    patient = {"reference": f"Patient/{report.get('patient_id')}"} if report.get("patient_id") else None
    encounter = {"reference": f"Encounter/{report.get('encounter_id')}"} if report.get("encounter_id") else None
    status_map = {
        "DRAFT": "preliminary", "PRELIMINARY": "preliminary", "VERIFIED": "final",
        "RELEASED": "final", "LATE_AFTER_STOP": "amended", "ARCHIVED": "entered-in-error",
    }
    fstatus = status_map.get(str(report.get("status") or ""), "unknown")
    if kind in ("imaging", "imagingstudy"):
        resource_type = "ImagingStudy" if report_type == "ImagingStudy" else "DiagnosticReport"
        note = report.get("report_json") or {}
        resource = {
            "resourceType": resource_type,
            "id": rid,
            "status": fstatus,
            "subject": patient,
            "encounter": encounter,
            "identifier": [{"value": str(report.get("accession_no") or "")}] if report.get("accession_no") else [],
            "issued": report.get("published_at"),
            "meta": {
                "versionId": str(report.get("version", 1)),
                "lastUpdated": report.get("updated_at") or report.get("created_at"),
            },
        }
        if resource_type == "ImagingStudy":
            resource.update({
                "identifier": [{"system": "urn:accession", "value": str(report.get("accession_no") or "")}],
                "subject": patient, "encounter": encounter, "status": "available",
                "description": str(note.get("conclusion") or note.get("findings") or "")[:200],
            })
        else:
            resource["conclusion"] = str(note.get("conclusion") or note.get("findings") or "")[:500]
            resource["code"] = {"text": str(note.get("modality") or "IMAGING")}
        if not patient:
            resource.pop("subject", None)
        if not encounter:
            resource.pop("encounter", None)
        return resource
    content = report.get("result_json") or {}
    if report_type == "Observation":
        items = content.get("items") if isinstance(content.get("items"), list) else []
        first = items[0] if items else {}
        resource = {
            "resourceType": "Observation", "id": rid,
            "status": "final" if report.get("status") == "RELEASED" else "preliminary",
            "subject": patient, "encounter": encounter,
            "code": {"text": str(first.get("item_code") or first.get("code") or "LAB")},
            "valueString": str(first.get("value") or "") if first else None,
            "meta": {"versionId": str(report.get("version", 1)),
                     "lastUpdated": report.get("updated_at") or report.get("created_at")},
        }
        for key in ("subject", "encounter", "valueString"):
            if resource.get(key) is None:
                resource.pop(key, None)
        return resource
    resource = {
        "resourceType": "DiagnosticReport", "id": rid, "status": fstatus,
        "code": {"coding": [{"system": "urn:dawn:report", "code": "LAB"}]},
        "issued": report.get("published_at"),
        "result": [{"reference": f"Observation/{rid}"}] if report.get("current") else [],
        "meta": {"versionId": str(report.get("version", 1)),
                 "lastUpdated": report.get("updated_at") or report.get("created_at")},
    }
    if patient:
        resource["subject"] = patient
    if encounter:
        resource["encounter"] = encounter
    if content:
        resource["conclusion"] = json.dumps(content, ensure_ascii=False, sort_keys=True)[:1000]
    return resource


def map_fhir_specimen(specimen):
    if not isinstance(specimen, dict):
        specimen = get_specimen_ref(specimen) or {}
    sid = str(specimen.get("specimen_id") or specimen.get("id") or "")
    status_map = {"APPLIED": "available", "COLLECTED": "available", "IN_TRANSIT": "available",
                  "RECEIVED": "available", "CONSUMED": "used", "DISPOSED": "entered-in-error",
                  "REJECTED": "unavailable", "CANCELLED": "unavailable"}
    resource = {
        "resourceType": "Specimen", "id": sid,
        "status": status_map.get(str(specimen.get("status") or ""), "unknown"),
        "identifier": [{"value": str(specimen.get("barcode") or "")}],
        "type": {"text": ",".join(str(x) for x in (specimen.get("item_codes") or []))},
        "subject": {"reference": f"Patient/{specimen.get('patient_id')}"} if specimen.get("patient_id") else None,
        "meta": {"versionId": str(specimen.get("version", 0)),
                 "lastUpdated": specimen.get("created_at")},
    }
    if resource["subject"] is None:
        resource.pop("subject")
    return resource


def ingest_hl7_result(
    *, patient_id, order_id, specimen_barcode=None, accession_no=None,
    result_json=None, report_json=None, channel="LIS", message_control_id="",
    channel_sender="HL7",
):
    """HL7 ORU 结果落库：只经诊断域内部规则，停嘱后迟到保留标记不恢复医嘱。"""
    order = orders.get_order_for_diagnostics(order_id)
    if order is None:
        error("HL7_IDENTITY_UNKNOWN", "医嘱不存在", 422)
    if str(order.get("patient_id")) != str(patient_id):
        error("HL7_PATIENT_MISMATCH", "患者与医嘱归属不一致", 422)
    late = bool(order.get("is_stopped")) or order.get("status") in ("DISCONTINUED", "CANCELLED")
    now = db_now()
    if str(channel).upper() == "PACS":
        acc = str(accession_no or specimen_barcode or order.get("order_no") or "").strip()
        if not acc:
            error("HL7_MAPPING_INVALID", "缺少 accession_no", 422)
        with transaction.atomic():
            prev = list(ImagingReport.objects.filter(order_id=order_id).order_by("-version"))
            next_ver = (int(prev[0].version) + 1) if prev else 1
            content = report_json if isinstance(report_json, dict) else {}
            row = ImagingReport.objects.create(
                order_id=order_id, accession_no=acc, patient_id=order["patient_id"],
                encounter_id=order["encounter_id"], version=next_ver,
                status="LATE_AFTER_STOP" if late else "DRAFT",
                report_json=content,
                snapshot_hash=snapshot_hash(content=content, version=next_ver, owner_key=str(order_id)),
                current=False, late_after_stop=late, rule_version=f"HL7:{message_control_id}",
                updated_at=now,
            )
            ensure_fhir_map(
                resource_type="DiagnosticReport", resource_id=str(row.pk),
                local_type="imaging_report", local_id=row.pk,
                patient_id=row.patient_id, encounter_id=row.encounter_id,
            )
            ensure_fhir_map(
                resource_type="ImagingStudy", resource_id=str(row.pk),
                local_type="imaging_report", local_id=row.pk,
                patient_id=row.patient_id, encounter_id=row.encounter_id,
            )
            return imaging_report_dto(row) | {"report_type": "imaging", "late_after_stop": late}
    specimen = None
    if specimen_barcode:
        specimen = Specimen.objects.filter(barcode=str(specimen_barcode)).first()
    if specimen is None:
        accession = str(accession_no or "").strip()
        if accession:
            specimen = Specimen.objects.filter(barcode=accession).first()
            if specimen is None:
                match = ImagingReport.objects.filter(accession_no=accession).first()
                if match is not None:
                    specimen = Specimen.objects.filter(order_id=match.order_id).first()
    if specimen is None:
        specimen = Specimen.objects.filter(order_id=order_id).order_by("-created_at").first()
    if specimen is None:
        error("HL7_IDENTITY_UNKNOWN", "无法唯一定位标本", 422)
    if str(specimen.patient_id) != str(patient_id):
        error("HL7_PATIENT_MISMATCH", "患者与标本归属不一致", 422)
    with transaction.atomic():
        prev = list(LabReport.objects.filter(specimen_id=specimen.pk).order_by("-version"))
        next_ver = (int(prev[0].version) + 1) if prev else 1
        content = result_json if isinstance(result_json, dict) else {}
        row = LabReport.objects.create(
            specimen_id=specimen.pk, order_id=specimen.order_id,
            patient_id=specimen.patient_id, encounter_id=specimen.encounter_id,
            version=next_ver, status="LATE_AFTER_STOP" if late else "DRAFT",
            result_json=content,
            snapshot_hash=snapshot_hash(content=content, version=next_ver, owner_key=str(specimen.pk)),
            current=False, late_after_stop=late, rule_version=f"HL7:{message_control_id}",
            updated_at=now,
        )
        ensure_fhir_map(
            resource_type="DiagnosticReport", resource_id=str(row.pk),
            local_type="lab_report", local_id=row.pk,
            patient_id=row.patient_id, encounter_id=row.encounter_id,
        )
        return lab_report_dto(row) | {"report_type": "lab", "late_after_stop": late}



def search_specimens_dto(
    patient_id=None, encounter_id=None, specimen_id=None, barcode=None,
    status=None, limit=100, offset=0,
):
    qs = Specimen.objects.all()
    if patient_id not in (None, ""):
        key = _uuid(patient_id)
        qs = qs.filter(patient_id=key) if key else qs.none()
    if encounter_id not in (None, ""):
        key = _uuid(encounter_id)
        qs = qs.filter(encounter_id=key) if key else qs.none()
    if specimen_id not in (None, ""):
        key = _uuid(specimen_id)
        qs = qs.filter(pk=key) if key else qs.none()
    if barcode:
        qs = qs.filter(barcode=str(barcode).strip())
    if status:
        qs = qs.filter(status=str(status).upper())
    rows = list(qs.order_by("-created_at"))
    total = len(rows)
    offset = max(0, int(offset or 0))
    limit = max(0, min(int(limit or 100), 200))
    return {"count": total, "total": total,
            "items": [specimen_dto(row) for row in rows[offset:offset + limit]]}

def _uuid(value):
    if value in (None, ""):
        return None
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def _contains_code(content, code):
    target = str(code or "").strip().lower()
    if not target:
        return True
    if isinstance(content, dict):
        for key in ("items", "observations", "results", "tests"):
            entries = content.get(key)
            if isinstance(entries, list):
                for entry in entries:
                    if isinstance(entry, dict):
                        value = entry.get("item_code") or entry.get("code") or entry.get("test_code")
                        if str(value or "").strip().lower() == target:
                            return True
        return target in json.dumps(content, ensure_ascii=False).lower()
    return False


def _in_window(value, start, end):
    if value is None:
        return True
    if timezone.is_naive(value):
        value = timezone.make_aware(value, timezone.get_current_timezone())
    for bound, is_start in ((start, True), (end, False)):
        if bound in (None, ""):
            continue
        try:
            parsed = datetime.fromisoformat(str(bound).replace("Z", "+00:00"))
            if timezone.is_naive(parsed):
                parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
        except ValueError:
            continue
        if is_start and value < parsed:
            return False
        if not is_start and value > parsed:
            return False
    return True


__all__ = [
    "get_report_ref", "get_specimen_ref", "ingest_hl7_result", "map_fhir_report",
    "map_fhir_specimen", "policy_snapshot", "resolve_specimen_accession",
    "search_reports_dto", "search_specimens_dto", "search_specimens_reports",
]
