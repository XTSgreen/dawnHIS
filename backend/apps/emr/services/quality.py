"""五级质控规则扫描、整改闭环与复议服务（RULE_ONLY，永不回写病历）。"""

from __future__ import annotations

from uuid import uuid4

from django.db import IntegrityError, transaction

from ..models import (
    ClinicalNoteVersion, EMRQualityDefect, QCRulePackage, QualityRectification,
)
from .common import (
    STAFF_ADMIN, STAFF_PHYSICIANS, attending_id_of, aware_datetime, db_now, error,
    encounter_dto, expect, jsonable, row, same_id, sha256_hex, uuid_value,
)
from .runtime import command

DIAGNOSIS_KEYS = ("diagnosis", "assessment", "impression", "初步诊断", "诊断")
PLAN_KEYS = ("plan", "treatment", "management", "处置", "计划", "医嘱")
QC_ROLES = STAFF_ADMIN | STAFF_PHYSICIANS


def _scope_encounters(encounter_id, encounter_ids, department_code, start, end):
    raw = encounter_ids if encounter_ids is not None else ([encounter_id] if encounter_id is not None else [])
    if isinstance(raw, (str, bytes)):
        raw = [raw]
    ids = []
    if raw:
        ids = [uuid_value(item) for item in raw]
    if start is not None or end is not None:
        start_dt = aware_datetime(start, "开始时间") if start is not None else None
        end_dt = aware_datetime(end, "结束时间") if end is not None else None
        if start_dt and end_dt and end_dt <= start_dt:
            error("INVALID_REQUEST_422", "时间窗无效", 422)
        if start_dt and end_dt and (end_dt - start_dt).days > 90:
            error("QC_SCAN_SCOPE_TOO_BROAD_422", "扫描时间窗过大", 422)
    if not ids:
        if not department_code:
            error("QC_SCAN_SCOPE_TOO_BROAD_422", "扫描范围过大，请指定就诊或科室", 422)
        candidate_ids = list(
            ClinicalNoteVersion.objects.filter(status__in=("SIGNED", "AMENDED"))
            .values_list("note__encounter_id", flat=True).distinct(),
        )
        for cid in candidate_ids:
            try:
                if encounter_dto(cid).get("department_code") == department_code:
                    ids.append(cid)
            except Exception:
                continue
    return ids


def _resolve_rules(rule_package, rule_version):
    package = None
    if isinstance(rule_package, QCRulePackage):
        package = rule_package
    elif isinstance(rule_package, dict):
        return [rule_package], {"code": "CUSTOM", "version": 1, "version_label": rule_version or "CUSTOM"}
    elif rule_package:
        package = QCRulePackage.objects.filter(code=str(rule_package)).order_by("-version").first()
        if package is None and str(rule_package).isdigit():
            package = QCRulePackage.objects.filter(version=int(rule_package)).order_by("-version").first()
        if package is None:
            error("QC_RULE_VERSION_INVALID_422", "规则包版本无效", 422)
    if package is not None:
        dsl = package.dsl_json if isinstance(package.dsl_json, dict) else {}
        rules = dsl.get("rules") if isinstance(dsl.get("rules"), list) else [dsl]
        meta = {"code": package.code, "version": int(package.version), "version_label": package.code}
        return rules, meta
    version_text = str(rule_version or "")
    if not version_text.startswith("RULE_ONLY"):
        error("QC_RULE_VERSION_INVALID_422", "规则版本无效", 422)
    return None, {"code": "RULE_ONLY", "version": 1, "version_label": version_text or "RULE_ONLY:v1"}


def _field_value(content, field):
    if not isinstance(content, dict):
        return None
    if field in content:
        return content[field]
    if isinstance(content.get("vitals"), dict):
        return content["vitals"].get(field)
    return None


def _eval_required(content, fields):
    missing = []
    for name in fields or []:
        value = _field_value(content, name)
        if value is None or value == "" or value == [] or value == {}:
            missing.append(str(name))
    return missing


def _eval_custom_rule(rule, content, package_code="QC"):
    if not isinstance(rule, dict):
        return None
    code = str(rule.get("rule_code") or rule.get("code") or f"{package_code}_RULE").upper()[:64]
    severity = str(rule.get("severity") or "MEDIUM").upper()
    if severity not in ("LOW", "MEDIUM", "HIGH", "CRITICAL"):
        severity = "MEDIUM"
    fields = rule.get("required_fields") or ([rule["missing_field"]] if rule.get("missing_field") else None)
    if fields:
        missing = _eval_required(content, fields)
        if missing:
            return code, severity, {"rule_code": code, "missing_fields": missing}
        return None
    field = rule.get("field")
    if field:
        value = _field_value(content, field)
        hit = False
        if rule.get("required") and (value is None or value == ""):
            hit = True
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if rule.get("min") is not None and value >= float(rule["min"]):
                hit = True
            if rule.get("max") is not None and value <= float(rule["max"]):
                hit = True
        if hit:
            evidence = {"rule_code": code, "field": str(field)}
            if rule.get("min") is not None:
                evidence["threshold_min"] = rule["min"]
            if rule.get("max") is not None:
                evidence["threshold_max"] = rule["max"]
            return code, severity, evidence
    return None


def _builtin_hits(version):
    content = version.content_json if isinstance(version.content_json, dict) else {}
    hits = []
    if not isinstance(version.content_json, dict):
        hits.append(("EMR_STRUCTURED_INVALID", "HIGH", {"rule_code": "EMR_STRUCTURED_INVALID"}))
    if not any(_field_value(content, key) not in (None, "", [], {}) for key in DIAGNOSIS_KEYS):
        hits.append(("EMR_DIAGNOSIS_MISSING", "HIGH",
                     {"rule_code": "EMR_DIAGNOSIS_MISSING", "required_any": list(DIAGNOSIS_KEYS[:2])}))
    if not any(_field_value(content, key) not in (None, "", [], {}) for key in PLAN_KEYS):
        hits.append(("EMR_PLAN_MISSING", "MEDIUM",
                     {"rule_code": "EMR_PLAN_MISSING", "required_any": list(PLAN_KEYS[:2])}))
    if not version.signatures.exists():
        hits.append(("EMR_SIGNATURE_MISSING", "CRITICAL",
                     {"rule_code": "EMR_SIGNATURE_MISSING"}))
    return hits


def _rule_hits(version, rules, package_code):
    if rules is None:
        return _builtin_hits(version)
    content = version.content_json if isinstance(version.content_json, dict) else {}
    hits = []
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        if rule.get("required_fields") or rule.get("missing_field") or rule.get("field"):
            result = _eval_custom_rule(rule, content, package_code)
            if result:
                hits.append(result)
        elif rule.get("rules"):
            for sub in rule["rules"]:
                result = _eval_custom_rule(sub, content, package_code)
                if result:
                    hits.append(result)
        elif rule.get("type") == "required":
            result = _eval_custom_rule(rule, content, package_code)
            if result:
                hits.append(result)
    return hits


@command
def scan_emr_defects(ctx, encounter_id=None, encounter_ids=None, department_code=None,
                     start=None, end=None, rule_package=None, rule_version="RULE_ONLY:v1",
                     source="MANUAL"):
    if ctx.staff.get("role") not in QC_ROLES:
        error("FORBIDDEN_403", "无权执行质控扫描", 403)
    ids = _scope_encounters(encounter_id, encounter_ids, department_code, start, end)
    rules, meta = _resolve_rules(rule_package, rule_version)
    versions_qs = ClinicalNoteVersion.objects.filter(
        status__in=("SIGNED", "AMENDED"), note__encounter_id__in=ids,
    ).select_related("note").order_by("pk") if ids else ClinicalNoteVersion.objects.none()
    if start is not None:
        versions_qs = versions_qs.filter(signed_at__gte=aware_datetime(start, "开始时间"))
    if end is not None:
        versions_qs = versions_qs.filter(signed_at__lte=aware_datetime(end, "结束时间"))
    scan_batch = uuid4().hex[:16].upper()
    ctx.set_before({"scan_batch": scan_batch, "encounter_count": len(ids),
                    "rule_package": meta["code"], "rule_version": meta["version_label"]})
    created, skipped = [], 0
    for version in versions_qs:
        note = version.note
        for rule_code, severity, evidence in _rule_hits(version, rules, meta["code"]):
            existing = EMRQualityDefect.objects.filter(
                encounter_id=note.encounter_id, rule_code=rule_code, note_version=version,
                status__in=("OPEN", "RECTIFYING", "APPEALED", "REOPENED"),
            ).exists()
            if existing:
                skipped += 1
                continue
            assignee = None
            try:
                assignee = attending_id_of(note.encounter_id)
            except Exception:
                assignee = None
            try:
                with transaction.atomic():
                    defect = EMRQualityDefect.objects.create(
                        encounter_id=note.encounter_id, note_id=note.pk, note_version=version,
                        rule_code=rule_code, rule_version=int(meta["version"]), severity=severity,
                        status="OPEN", assignee_id=assignee or ctx.actor_id,
                        evidence_json=jsonable(evidence), version=0,
                    )
            except IntegrityError:
                skipped += 1
                continue
            created.append(defect)
            ctx.emit("emr_qc", scan_batch, "DefectRaised", defect_id=defect.pk,
                     encounter_id=note.encounter_id, note_id=note.pk, note_version_id=version.pk,
                     rule_code=rule_code, severity=severity, status="OPEN")
    ctx.set_after({"scan_batch": scan_batch, "scanned": versions_qs.count(),
                   "created": len(created), "skipped": skipped,
                   "rule_package": meta["code"], "rule_version": meta["version_label"]})
    ctx.commit("EMR_QC_SCANNED", resource_type="emr_qc_scan", resource_id=scan_batch)
    return {
        "scan_batch": scan_batch, "scanned": versions_qs.count(), "created": len(created),
        "skipped": skipped, "rule_package": meta["code"], "rule_version": meta["version_label"],
        "rule_version_value": int(meta["version"]), "source": str(source or "MANUAL"),
        "defects": [
            {"defect_id": str(item.pk), "encounter_id": str(item.encounter_id),
             "note_id": str(item.note_id), "note_version_id": str(item.note_version_id),
             "rule_code": item.rule_code, "severity": item.severity, "status": item.status,
             "version": int(item.version), "assignee_id": str(item.assignee_id) if item.assignee_id else None}
            for item in created
        ],
    }


def _lock_defect(defect_id):
    defect = EMRQualityDefect.objects.select_for_update().filter(pk=uuid_value(defect_id)).first()
    if defect is None:
        error("NOT_FOUND_404", "质控缺陷不存在", 404)
    return defect


def _normalize_evidence(evidence_refs, evidence):
    refs = evidence_refs if evidence_refs is not None else evidence
    if refs is None or refs == "" or refs == [] or refs == {}:
        error("QC_EVIDENCE_MISSING_422", "整改/复议必须提供证据引用", 422)
    if isinstance(refs, dict):
        refs = [refs]
    if isinstance(refs, str):
        refs = [refs]
    if not isinstance(refs, list) or not refs:
        error("QC_EVIDENCE_MISSING_422", "整改/复议必须提供证据引用", 422)
    return jsonable(refs)


@command
def rectify_defect(ctx, defect_id, evidence_refs=None, evidence=None, note_text=None,
                   summary="", expected_version=None, reviewer_id=None, action="RECTIFY",
                   close=None):
    if isinstance(evidence_refs, str) and evidence is not None and not isinstance(evidence, str):
        note_text = note_text or evidence_refs
        evidence_refs = evidence
        evidence = None
    defect = _lock_defect(defect_id)
    if ctx.staff.get("role") not in QC_ROLES and not (
        defect.assignee_id is None or same_id(defect.assignee_id, ctx.actor_id)
    ):
        error("FORBIDDEN_403", "仅分派责任人或质控角色可整改", 403)
    if defect.assignee_id is not None and not same_id(defect.assignee_id, ctx.actor_id) and (
        ctx.role not in STAFF_ADMIN
    ):
        error("FORBIDDEN_403", "缺陷未分派给当前用户", 403)
    if defect.status == "CLOSED":
        error("DEFECT_CLOSED_409", "缺陷已关闭", 409)
    expect(defect, expected_version, code="DEFECT_STALE_409")
    refs = _normalize_evidence(evidence_refs, evidence)
    text = str(summary or note_text or "").strip()
    now = db_now()
    ctx.set_before({"defect_id": str(defect.pk), "status": defect.status,
                    "version": int(defect.version), "note_version_id": str(defect.note_version_id)})
    ctx.set_reason(text, str(action or "RECTIFY").upper())
    reviewer = uuid_value(reviewer_id) if reviewer_id is not None else None
    if defect.status in ("OPEN", "REOPENED"):
        if reviewer is not None and same_id(reviewer, ctx.actor_id):
            error("DEFECT_SELF_REVIEW_403", "复核人不得与提交人相同", 403)
        rec = QualityRectification.objects.create(
            defect=defect, action="RECTIFY", evidence_refs=refs, summary=text,
            submitted_by=ctx.actor_id, reviewed_by=reviewer,
            status="REVIEWED" if reviewer is not None else "SUBMITTED", submitted_at=now,
        )
        new_status = "CLOSED" if reviewer is not None else "RECTIFYING"
    elif defect.status in ("RECTIFYING", "APPEALED"):
        prior = defect.rectifications.order_by("-created_at").first()
        submitter = prior.submitted_by if prior is not None else ctx.actor_id
        if defect.status == "APPEALED" and prior is not None and prior.action == "APPEAL":
            submitter = prior.submitted_by
        chosen_reviewer = reviewer or ctx.actor_id
        if same_id(chosen_reviewer, submitter):
            error("DEFECT_SELF_REVIEW_403", "复核人不得与提交人相同", 403)
        rec = QualityRectification.objects.create(
            defect=defect, action="REVIEW", evidence_refs=refs, summary=text,
            submitted_by=submitter, reviewed_by=chosen_reviewer, status="REVIEWED",
            submitted_at=now,
        )
        new_status = "CLOSED"
        reviewer = chosen_reviewer
    else:
        error("DEFECT_STALE_409", "缺陷状态不可整改", 409)
    updated = EMRQualityDefect.objects.filter(
        pk=defect.pk, version=int(defect.version),
    ).update(status=new_status, version=int(defect.version) + 1, updated_at=now)
    if updated != 1:
        error("DEFECT_STALE_409", "缺陷版本已变化", 409)
    defect.status = new_status
    defect.version = int(defect.version) + 1
    ctx.set_after({"defect_id": str(defect.pk), "status": new_status,
                   "version": int(defect.version), "rectification_id": str(rec.pk),
                   "reviewed_by": str(reviewer) if reviewer else None,
                   "note_version_id": str(defect.note_version_id)})
    event_type = "DefectClosed" if new_status == "CLOSED" else "DefectRectifying"
    ctx.emit("emr_qc", defect.pk, event_type, defect_id=defect.pk, status=new_status,
             version=int(defect.version), rule_code=defect.rule_code)
    ctx.commit("EMR_DEFECT_RECTIFIED", resource_type="emr_defect", resource_id=str(defect.pk))
    return {"defect_id": str(defect.pk), "status": defect.status, "version": int(defect.version),
            "rectification_id": str(rec.pk),
            "reviewed_by": str(reviewer) if reviewer else None,
            "note_version_id": str(defect.note_version_id)}


@command
def appeal_defect(ctx, defect_id, reason="", evidence_refs=None, evidence=None,
                  expected_version=None):
    defect = _lock_defect(defect_id)
    if defect.status not in ("OPEN", "RECTIFYING", "REOPENED"):
        error("DEFECT_NOT_APPEALABLE_409", "当前缺陷状态不可复议", 409)
    if defect.assignee_id is not None and not same_id(defect.assignee_id, ctx.actor_id) and (
        ctx.role not in STAFF_ADMIN | STAFF_PHYSICIANS
    ):
        error("FORBIDDEN_403", "无权复议该缺陷", 403)
    expect(defect, expected_version, code="DEFECT_STALE_409")
    reason_text = str(reason or "").strip()
    if not reason_text:
        error("INVALID_REQUEST_422", "复议必须填写理由", 422)
    refs = evidence_refs if evidence_refs is not None else evidence
    if refs is None:
        refs = []
    if isinstance(refs, dict) or isinstance(refs, str):
        refs = [refs]
    if not isinstance(refs, list):
        error("INVALID_REQUEST_422", "复议证据格式无效", 422)
    now = db_now()
    ctx.set_before({"defect_id": str(defect.pk), "status": defect.status,
                    "version": int(defect.version)})
    ctx.set_reason(reason_text, "APPEAL")
    rec = QualityRectification.objects.create(
        defect=defect, action="APPEAL", evidence_refs=jsonable(refs), summary=reason_text,
        submitted_by=ctx.actor_id, status="SUBMITTED", submitted_at=now,
    )
    updated = EMRQualityDefect.objects.filter(
        pk=defect.pk, version=int(defect.version),
    ).update(status="APPEALED", version=int(defect.version) + 1, updated_at=now)
    if updated != 1:
        error("DEFECT_STALE_409", "缺陷版本已变化", 409)
    defect.status = "APPEALED"
    defect.version = int(defect.version) + 1
    ctx.set_after({"defect_id": str(defect.pk), "status": "APPEALED",
                   "version": int(defect.version), "rectification_id": str(rec.pk)})
    ctx.emit("emr_qc", defect.pk, "DefectAppealed", defect_id=defect.pk, status="APPEALED",
             version=int(defect.version), rule_code=defect.rule_code)
    ctx.commit("EMR_DEFECT_APPEALED", resource_type="emr_defect", resource_id=str(defect.pk))
    return {"defect_id": str(defect.pk), "status": "APPEALED", "version": int(defect.version),
            "rectification_id": str(rec.pk)}


def list_defects(encounter_id=None, status=None, actor=None):
    from .common import is_care_team, staff_snapshot

    staff = staff_snapshot(actor)
    if staff.get("role") not in QC_ROLES:
        error("FORBIDDEN_403", "无权查看质控缺陷", 403)
    if encounter_id is not None:
        if staff.get("role") not in STAFF_ADMIN:
            enc = encounter_dto(encounter_id)
            if not is_care_team(encounter_id, staff["id"]) and str(
                staff.get("department_code") or ""
            ) != str(enc.get("department_code") or ""):
                error("FORBIDDEN_403", "无权查看他科质控缺陷", 403)
    query = EMRQualityDefect.objects.all().order_by("-created_at")
    if encounter_id is not None:
        query = query.filter(encounter_id=uuid_value(encounter_id))
    if status:
        query = query.filter(status=str(status).upper())
    defects = list(query)
    if staff.get("role") not in STAFF_ADMIN:
        scoped = []
        for item in defects:
            enc = encounter_dto(item.encounter_id)
            if is_care_team(item.encounter_id, staff["id"]) or str(
                staff.get("department_code") or ""
            ) == str(enc.get("department_code") or ""):
                scoped.append(item)
        defects = scoped
    return {"defects": [
        {"defect_id": str(item.pk), "encounter_id": str(item.encounter_id),
         "note_id": str(item.note_id), "note_version_id": str(item.note_version_id),
         "rule_code": item.rule_code, "severity": item.severity, "status": item.status,
         "version": int(item.version), "assignee_id": str(item.assignee_id) if item.assignee_id else None}
        for item in defects
    ], "count": len(defects)}
