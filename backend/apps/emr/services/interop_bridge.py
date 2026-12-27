"""模块 09 桥接：临床文书/诊断只读 DTO 与 FHIR 映射。"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from ..models import ClinicalNote, ClinicalNoteVersion
from .common import text_value, uuid_value

__all__ = [
    "create_clinical_document", "get_clinical_doc_ref", "get_condition_refs",
    "map_to_fhir_condition", "map_to_fhir_document", "search_clinical_docs",
]


def utc_iso(value):
    return value.isoformat() if value is not None and hasattr(value, "isoformat") else value


def _uuid(value):
    if value in (None, ""):
        return None
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        return None


def _doc_dto(note, version=None):
    version = version or note.versions.filter(is_current=True).order_by("-version").first() or \
        note.versions.order_by("-version").first()
    content = (version.content_jsonb if version is not None else {}) or {}
    return {
        "document_id": str(note.pk), "id": str(note.pk),
        "resource_type": "document_reference",
        "patient_id": str(note.patient_id), "encounter_id": str(note.encounter_id),
        "note_type": note.note_type, "status": note.status,
        "version": int(note.version), "document_version": int(version.version) if version else 0,
        "version_id": str(version.pk) if version else None,
        "content_json": content, "content": content,
        "author_id": str(version.author_id) if version else None,
        "signed_at": utc_iso(version.signed_at) if version else None,
        "created_at": utc_iso(note.created_at),
        "updated_at": utc_iso(version.created_at) if version else utc_iso(note.created_at),
        "snapshot_hash": bytes(version.snapshot_hash).hex() if version and version.snapshot_hash else "",
    }


def search_clinical_docs(
    *, patient_id=None, encounter_id=None, document_id=None, note_type=None,
    document_type=None, status=None, start=None, end=None, limit=100, offset=0,
):
    qs = ClinicalNote.objects.all()
    if patient_id not in (None, ""):
        key = _uuid(patient_id)
        qs = qs.filter(patient_id=key) if key else qs.none()
    if encounter_id not in (None, ""):
        key = _uuid(encounter_id)
        qs = qs.filter(encounter_id=key) if key else qs.none()
    if document_id not in (None, ""):
        key = _uuid(document_id)
        qs = qs.filter(pk=key) if key else qs.none()
    kind = note_type or document_type
    if kind:
        qs = qs.filter(note_type=str(kind))
    if status:
        qs = qs.filter(status=str(status).upper())
    rows = list(qs.order_by("-created_at"))
    rows = [r for r in rows if _in_window(r.created_at, start, end)]
    offset = max(0, int(offset or 0))
    limit = max(0, min(int(limit or 100), 200))
    items = [_doc_dto(row) for row in rows[offset:offset + limit]]
    return {"count": len(rows), "total": len(rows), "items": items}


def get_clinical_doc_ref(document_id):
    key = _uuid(document_id)
    if key is None:
        return None
    row = ClinicalNote.objects.filter(pk=key).first()
    return _doc_dto(row) if row is not None else None


def get_condition_refs(patient_id=None, encounter_id=None, limit=100):
    """从已签署/当前病历的结构化诊断字段抽取条件引用（无独立诊断表时）。"""
    docs = search_clinical_docs(
        patient_id=patient_id, encounter_id=encounter_id, limit=max(int(limit or 100), 100),
    )["items"]
    conditions = []
    seen = set()
    for doc in docs:
        content = doc.get("content_json") or {}
        entries = []
        for key in ("diagnoses", "conditions", "diagnosis_codes", "problems"):
            value = content.get(key)
            if isinstance(value, list):
                entries.extend(value)
            elif isinstance(value, dict):
                entries.append(value)
            elif isinstance(value, str) and value.strip():
                entries.extend(x.strip() for x in value.split(",") if x.strip())
        for entry in entries:
            if isinstance(entry, str):
                code, display = entry, entry
            elif isinstance(entry, dict):
                code = str(entry.get("code") or entry.get("icd") or entry.get("diagnosis_code") or "")
                display = str(entry.get("display") or entry.get("name") or entry.get("diagnosis") or code)
            else:
                continue
            if not code or (code, doc["document_id"]) in seen:
                continue
            seen.add((code, doc["document_id"]))
            conditions.append({
                "condition_id": str(entry.get("id")) if isinstance(entry, dict) and entry.get("id") else f"{doc['document_id']}:{code}",
                "code": code, "display": display,
                "patient_id": doc["patient_id"], "encounter_id": doc["encounter_id"],
                "document_id": doc["document_id"], "clinical_status": "active",
                "version": 1, "created_at": doc["created_at"],
            })
    return conditions[:max(0, min(int(limit or 100), 200))]


def map_to_fhir_condition(condition):
    if not isinstance(condition, dict):
        condition = {}
    cid = str(condition.get("condition_id") or condition.get("id") or "")
    return {
        "resourceType": "Condition", "id": cid,
        "code": {"coding": [{"system": "urn:icd10", "code": str(condition.get("code") or "")}],
                 "text": str(condition.get("display") or condition.get("code") or "")},
        "subject": {"reference": f"Patient/{condition.get('patient_id')}"} if condition.get("patient_id") else None,
        "encounter": {"reference": f"Encounter/{condition.get('encounter_id')}"} if condition.get("encounter_id") else None,
        "clinicalStatus": {"coding": [{"code": str(condition.get("clinical_status") or "active")}]},
        "recordedDate": condition.get("created_at"),
        "meta": {"versionId": str(condition.get("version", 1)),
                 "lastUpdated": condition.get("created_at")},
    } if condition.get("patient_id") and condition.get("encounter_id") else {
        "resourceType": "Condition", "id": cid,
        "code": {"coding": [{"system": "urn:icd10", "code": str(condition.get("code") or "")}],
                 "text": str(condition.get("display") or condition.get("code") or "")},
        "subject": {"reference": f"Patient/{condition.get('patient_id')}"} if condition.get("patient_id") else None,
        "clinicalStatus": {"coding": [{"code": str(condition.get("clinical_status") or "active")}]},
        "recordedDate": condition.get("created_at"),
        "meta": {"versionId": str(condition.get("version", 1)),
                 "lastUpdated": condition.get("created_at")},
    }


def map_to_fhir_document(doc, resource_type="DocumentReference"):
    if not isinstance(doc, dict):
        doc = {}
    did = str(doc.get("document_id") or doc.get("id") or "")
    content = doc.get("content_json") or doc.get("content") or {}
    subject = {"reference": f"Patient/{doc.get('patient_id')}"} if doc.get("patient_id") else None
    encounter = {"reference": f"Encounter/{doc.get('encounter_id')}"} if doc.get("encounter_id") else None
    if resource_type == "Composition":
        resource = {
            "resourceType": "Composition", "id": did,
            "status": "final" if str(doc.get("status")) in ("SIGNED", "AMENDED", "ARCHIVED") else "preliminary",
            "type": {"text": str(doc.get("note_type") or "clinical-note")},
            "subject": subject,
            "date": doc.get("signed_at") or doc.get("created_at"),
            "title": str(content.get("title") or doc.get("note_type") or "Clinical Note"),
            "meta": {"versionId": str(doc.get("document_version") or doc.get("version", 1)),
                     "lastUpdated": doc.get("updated_at") or doc.get("created_at")},
        }
    else:
        resource = {
            "resourceType": "DocumentReference", "id": did,
            "status": "current" if str(doc.get("status")) in ("SIGNED", "AMENDED", "ARCHIVED") else "preliminary",
            "type": {"text": str(doc.get("note_type") or "clinical-note")},
            "subject": subject,
            "date": doc.get("signed_at") or doc.get("created_at"),
            "description": str(content.get("title") or doc.get("note_type") or ""),
            "meta": {"versionId": str(doc.get("document_version") or doc.get("version", 1)),
                     "lastUpdated": doc.get("updated_at") or doc.get("created_at")},
        }
    if encounter:
        resource["encounter"] = encounter
    if subject is None:
        resource.pop("subject", None)
    return resource


def create_clinical_document(command=None, **kwargs):
    data = dict(command) if isinstance(command, dict) else {}
    data.update(kwargs)
    patient_id = uuid_value(data.get("patient_id"))
    encounter_id = uuid_value(data.get("encounter_id"))
    note_type = str(data.get("note_type") or data.get("type") or "PROGRESS")[:64]
    content = data.get("content_json") or data.get("content") or {}
    if not isinstance(content, dict):
        content = {"text": str(content)}
    actor_raw = str(data.get("actor_id") or data.get("created_by") or "00000000-0000-0000-0000-000000000000")
    author_id = _uuid(actor_raw) or UUID("00000000-0000-0000-0000-000000000000")
    now = timezone.now()
    with transaction.atomic():
        note = ClinicalNote.objects.create(
            encounter_id=encounter_id, patient_id=patient_id, note_type=note_type,
            status="DRAFT", version=0, created_by=author_id,
        )
        digest = hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=False).encode()).digest()
        version = ClinicalNoteVersion.objects.create(
            note=note, version=1, content_jsonb=content, snapshot_hash=digest,
            status="DRAFT", is_current=False, author_id=author_id,
        )
        note.version = 1
        note.updated_at = now
        note.save(update_fields=["version", "updated_at"])
        return _doc_dto(note, version)


def _in_window(value, start, end):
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
