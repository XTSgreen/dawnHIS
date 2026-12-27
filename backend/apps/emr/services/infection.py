"""院感确定性筛查与人工确认不可变上报服务。"""

from __future__ import annotations

from uuid import uuid4

from django.db import transaction

from apps.kernel import facade as kernel

from ..models import ClinicalNoteVersion, InfectionAlert, InfectionReport
from .common import (
    STAFF_ADMIN, STAFF_PHYSICIANS, aware_datetime, db_now, error, encounter_dto,
    jsonable, row, same_id, uuid_value,
)
from .runtime import command

CONFIRM_ROLES = STAFF_ADMIN | STAFF_PHYSICIANS
SCREEN_ROLES = CONFIRM_ROLES | {"nurse"}
FEVER_KEYS = ("temperature", "temp", "体温", "t")
WBC_KEYS = ("wbc", "白细胞")
CRP_KEYS = ("crp", "c_reactive_protein")
PCT_KEYS = ("procalcitonin", "pct", "降钙素原")
CULTURE_KEYS = ("blood_culture", "culture", "culture_result", "blood_culture_result", "培养")
DIAG_KEYS = ("diagnosis", "assessment", "impression", "诊断")
INFECTION_WORDS = ("感染", "sepsis", "脓毒", "肺炎", "pneumonia", "infection", "uti", "bacteremia")


def _walk_values(obj, wanted_keys):
    values = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            if str(key).lower() in wanted_keys:
                values.append(value)
            if isinstance(value, (dict, list)):
                values.extend(_walk_values(value, wanted_keys))
    elif isinstance(obj, list):
        for item in obj:
            values.extend(_walk_values(item, wanted_keys))
    return values


def _number(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _infection_hits(content):
    content = content if isinstance(content, dict) else {}
    hits = {}
    for value in _walk_values(content, FEVER_KEYS):
        num = _number(value)
        if num is not None and num >= 38.0:
            risk = "HIGH" if num >= 39.0 else "MEDIUM"
            hits["INFECTION_FEVER"] = (
                risk, {"rule_code": "INFECTION_FEVER", "field": "temperature",
                       "threshold_min": 38.0, "observed": round(num, 1)}
            )
    for key, threshold, code in (
        (WBC_KEYS, 12.0, "INFECTION_WBC"), (CRP_KEYS, 50.0, "INFECTION_CRP"),
        (PCT_KEYS, 0.5, "INFECTION_PCT"),
    ):
        for value in _walk_values(content, key):
            num = _number(value)
            if num is not None and num >= threshold:
                hits[code] = (
                    "HIGH", {"rule_code": code, "field": str(key[0]), "threshold_min": threshold}
                )
    for value in _walk_values(content, CULTURE_KEYS):
        text = str(value or "").strip().lower()
        if text in {"positive", "pos", "阳性", "+", "detected"}:
            hits["INFECTION_CULTURE"] = (
                "HIGH", {"rule_code": "INFECTION_CULTURE", "field": "culture", "positive": True}
            )
    for value in _walk_values(content, DIAG_KEYS):
        text = str(value or "").strip().lower()
        if text and any(word in text for word in INFECTION_WORDS):
            hits["INFECTION_DIAGNOSIS_MATCH"] = (
                "HIGH", {"rule_code": "INFECTION_DIAGNOSIS_MATCH", "field": "diagnosis",
                         "matched": True}
            )
    for key in ("infection_suspected", "suspected_infection", "fever"):
        if content.get(key) is True:
            hits["INFECTION_FLAG"] = ("MEDIUM", {"rule_code": "INFECTION_FLAG", "field": key,
                                                 "matched": True})
    return list(hits.values())


def _scope_ids(encounter_id, encounter_ids, department_code):
    raw = encounter_ids if encounter_ids is not None else ([encounter_id] if encounter_id is not None else [])
    if isinstance(raw, (str, bytes)):
        raw = [raw]
    ids = [uuid_value(item) for item in raw] if raw else []
    if not ids:
        candidate_ids = list(
            ClinicalNoteVersion.objects.filter(status__in=("SIGNED", "AMENDED"))
            .values_list("note__encounter_id", flat=True).distinct(),
        )
        if department_code:
            for cid in candidate_ids:
                try:
                    if encounter_dto(cid).get("department_code") == department_code:
                        ids.append(cid)
                except Exception:
                    continue
        elif candidate_ids:
            ids = candidate_ids
    return ids


@command
def screen_infection(ctx, encounter_id=None, encounter_ids=None, department_code=None,
                     since=None, rule_version="RULE_ONLY:v1", source="MANUAL"):
    if ctx.staff.get("role") not in SCREEN_ROLES:
        error("FORBIDDEN_403", "无权执行院感筛查", 403)
    version_text = str(rule_version or "")
    if not (version_text.startswith("RULE_ONLY") or version_text.startswith("INFECTION_RULE")):
        error("INFECTION_RULE_CONFLICT_409", "院感规则版本冲突或无效", 409)
    if since is not None:
        aware_datetime(since, "筛查起始时间")
    ids = _scope_ids(encounter_id, encounter_ids, department_code)
    versions_qs = ClinicalNoteVersion.objects.filter(
        status__in=("SIGNED", "AMENDED"), note__encounter_id__in=ids,
    ).select_related("note").order_by("pk") if ids else ClinicalNoteVersion.objects.none()
    screen_batch = uuid4().hex[:16].upper()
    now = db_now()
    ctx.set_before({"screen_batch": screen_batch, "encounter_count": len(ids),
                    "rule_version": version_text})
    created, skipped = [], 0
    seen = set()
    for version in versions_qs:
        note = version.note
        for risk, evidence in _infection_hits(version.content_json):
            rule_code = evidence["rule_code"]
            dedupe_key = (str(note.encounter_id), rule_code)
            if dedupe_key in seen:
                skipped += 1
                continue
            seen.add(dedupe_key)
            existing = InfectionAlert.objects.filter(
                encounter_id=note.encounter_id, rule_code=rule_code,
                status__in=("DETECTED", "ACKNOWLEDGED"),
            ).exists()
            if existing:
                skipped += 1
                continue
            try:
                with transaction.atomic():
                    alert = InfectionAlert.objects.create(
                        encounter_id=note.encounter_id, patient_id=note.patient_id,
                        rule_code=rule_code, risk_level=risk, evidence_json=jsonable(evidence),
                        status="DETECTED", detected_at=now, version=0,
                    )
            except Exception:
                skipped += 1
                continue
            created.append(alert)
            ctx.emit("emr_infection", alert.pk, "InfectionAlertDetected",
                     alert_id=alert.pk, encounter_id=alert.encounter_id, rule_code=rule_code,
                     risk_level=risk, status="DETECTED")
    ctx.set_after({"screen_batch": screen_batch, "created": len(created), "skipped": skipped,
                   "rule_version": version_text})
    ctx.commit("INFECTION_SCREENED", resource_type="emr_infection", resource_id=screen_batch)
    return {
        "screen_batch": screen_batch, "scanned": versions_qs.count(), "created": len(created),
        "skipped": skipped, "rule_version": version_text, "source": str(source or "MANUAL"),
        "alerts": [
            {"alert_id": str(alert.pk), "encounter_id": str(alert.encounter_id),
             "rule_code": alert.rule_code, "risk_level": alert.risk_level,
             "status": alert.status, "version": int(alert.version),
             "evidence_json": alert.evidence_json}
            for alert in created
        ],
    }


@command
def confirm_infection_report(ctx, alert_id, content_json=None, content=None,
                             report_content=None, report_type="INFECTION",
                             expected_version=None, password=None, reauth_password=None):
    if ctx.staff.get("role") not in CONFIRM_ROLES:
        error("INFECTION_NOT_CONFIRMED_403", "仅授权院感/公卫人员可确认上报", 403)
    supplied = password if password is not None else reauth_password
    if supplied is not None and not kernel.verify_staff_password(ctx.actor_id, str(supplied)):
        error("INFECTION_NOT_CONFIRMED_403", "确认人重认证失败", 403)
    alert = InfectionAlert.objects.select_for_update().filter(pk=uuid_value(alert_id)).first()
    if alert is None:
        error("NOT_FOUND_404", "院感预警不存在", 404)
    if alert.status in ("REPORTED", "DISMISSED"):
        error("INFECTION_ALERT_STALE_409", "院感预警已终结", 409)
    if expected_version is not None and (
        type(expected_version) is not int or int(alert.version) != int(expected_version)
    ):
        error("INFECTION_ALERT_STALE_409", "院感预警版本已变化", 409)
    body = content_json if content_json is not None else (
        content if content is not None else report_content
    )
    if body is None:
        body = {}
    if not isinstance(body, dict):
        error("INFECTION_REPORT_INVALID_422", "院感上报内容无效", 422)
    merged = {"rule_code": alert.rule_code, "risk_level": alert.risk_level,
              "confirmed": True, **jsonable(body)}
    now = db_now()
    ctx.set_before({"alert_id": str(alert.pk), "status": alert.status,
                    "version": int(alert.version), "encounter_id": str(alert.encounter_id)})
    ctx.set_reason("", "INFECTION_REPORT")
    report = InfectionReport.objects.create(
        alert=alert, encounter_id=alert.encounter_id, report_type=str(report_type or "INFECTION"),
        content_json=merged, reporter_id=ctx.actor_id, reported_at=now, status="REPORTED",
    )
    updated = InfectionAlert.objects.filter(
        pk=alert.pk, version=int(alert.version),
    ).update(status="REPORTED", version=int(alert.version) + 1, updated_at=now)
    if updated != 1:
        error("INFECTION_ALERT_STALE_409", "院感预警版本已变化", 409)
    alert.status = "REPORTED"
    alert.version = int(alert.version) + 1
    ctx.set_after({"alert_id": str(alert.pk), "report_id": str(report.pk),
                   "status": "REPORTED", "alert_status": "REPORTED",
                   "version": int(alert.version), "encounter_id": str(alert.encounter_id)})
    ctx.emit("emr_infection", alert.pk, "InfectionReported", alert_id=alert.pk,
             report_id=report.pk, encounter_id=alert.encounter_id, status="REPORTED",
             rule_code=alert.rule_code, risk_level=alert.risk_level)
    ctx.commit("INFECTION_REPORT_CONFIRMED", resource_type="emr_infection",
               resource_id=str(alert.pk))
    return {"report_id": str(report.pk), "alert_id": str(alert.pk), "status": "REPORTED",
            "alert_status": "REPORTED", "version": int(alert.version),
            "reported_at": now.isoformat(), "content_json": merged}


@command
def dismiss_infection_alert(ctx, alert_id, reason="", expected_version=None):
    if ctx.staff.get("role") not in CONFIRM_ROLES:
        error("FORBIDDEN_403", "无权驳回院感预警", 403)
    alert = InfectionAlert.objects.select_for_update().filter(pk=uuid_value(alert_id)).first()
    if alert is None:
        error("NOT_FOUND_404", "院感预警不存在", 404)
    if alert.status in ("REPORTED", "DISMISSED"):
        error("INFECTION_ALERT_STALE_409", "院感预警已终结", 409)
    if expected_version is not None and int(alert.version) != int(expected_version):
        error("INFECTION_ALERT_STALE_409", "院感预警版本已变化", 409)
    reason_text = str(reason or "").strip()
    if not reason_text:
        error("INVALID_REQUEST_422", "驳回必须填写理由", 422)
    now = db_now()
    ctx.set_before({"alert_id": str(alert.pk), "status": alert.status})
    ctx.set_reason(reason_text, "DISMISS_INFECTION_ALERT")
    updated = InfectionAlert.objects.filter(
        pk=alert.pk, version=int(alert.version),
    ).update(status="DISMISSED", version=int(alert.version) + 1, updated_at=now)
    if updated != 1:
        error("INFECTION_ALERT_STALE_409", "院感预警版本已变化", 409)
    alert.status = "DISMISSED"
    alert.version = int(alert.version) + 1
    ctx.set_after({"alert_id": str(alert.pk), "status": "DISMISSED",
                   "version": int(alert.version)})
    ctx.emit("emr_infection", alert.pk, "InfectionAlertDismissed", alert_id=alert.pk,
             status="DISMISSED", version=int(alert.version))
    ctx.commit("INFECTION_ALERT_DISMISSED", resource_type="emr_infection",
               resource_id=str(alert.pk))
    return {"alert_id": str(alert.pk), "status": "DISMISSED", "version": int(alert.version)}
