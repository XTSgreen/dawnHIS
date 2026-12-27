"""科研队列建队、激活、归档与聚合预览服务。"""

from __future__ import annotations

import hashlib
from collections import defaultdict
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Max

from apps.diagnostics import facade as diagnostics
from apps.emr import facade as emr
from apps.orders_med import facade as orders
from apps.patient_resource import facade as pr
from dawn_his.exceptions import DomainError

from ..models import CohortPreview, CohortVersion, ResearchCohort
from .common import (
    actor_id, actor_role, audit, canonical_json, digest_text, now_utc, parse_dt,
    policy_snapshot, require_permission, research_actor_role, utc_iso, uuid_or_none,
)
from .research_dsl import parse_natural_language
from .research_query import _aggregate_groups, research_subjects

GLOBAL_COHORT_READ_ROLES = {"sys_admin", "sec_auditor"}


def require_cohort_owner(cohort, actor):
    if actor is None:
        return
    if research_actor_role(actor) in GLOBAL_COHORT_READ_ROLES:
        return
    if str(cohort.owner_id) != actor_id(actor):
        raise DomainError("RES_SCOPE_DENIED", "仅队列所有者可执行此操作", 403)


def build_cohort(command=None, *, actor=None, name=None, natural_language=None,
                 query_text=None, purpose="", tenant_id="default", data_scope=None,
                 criteria=None, criteria_dsl=None, parse_mode=None, cohort_id=None,
                 owner_id=None, confirmed=False, **kwargs):
    payload = dict(command) if isinstance(command, dict) else {}
    if command is not None and not isinstance(command, dict) and actor is None:
        actor, payload = command, payload
    if isinstance(actor, dict) and any(k in actor for k in ("name", "natural_language", "query_text")):
        actor, payload = command, actor
    merged = {**payload, **kwargs}
    name = name or merged.get("name") or "研究队列"
    text = natural_language if natural_language is not None else merged.get("natural_language")
    if text is None:
        text = query_text if query_text is not None else merged.get("query_text")
    purpose = purpose or merged.get("purpose") or ""
    tenant_id = str(merged.get("tenant_id") or tenant_id or "default")
    data_scope = data_scope if data_scope is not None else (merged.get("data_scope") or {})
    raw_criteria = criteria if criteria is not None else merged.get("criteria")
    if raw_criteria is None:
        raw_criteria = criteria_dsl if criteria_dsl is not None else merged.get("criteria_dsl")
    parse_mode = parse_mode or merged.get("parse_mode") or "rules"
    require_permission(actor, "research.cohort.build")
    compiled = parse_natural_language(text, criteria=raw_criteria, source=parse_mode)
    source_digest = digest_text(str(text or canonical_json(compiled)))
    owner = str(owner_id or merged.get("owner_id") or actor_id(actor))
    existing = None
    if cohort_id or merged.get("cohort_id"):
        cid = uuid_or_none(cohort_id or merged.get("cohort_id"))
        existing = ResearchCohort.objects.filter(pk=cid).first() if cid else None
        if existing is None:
            raise DomainError("RES_COHORT_NOT_FOUND", "科研队列不存在", 404)
        if str(existing.tenant_id) != tenant_id:
            raise DomainError("RES_COHORT_NOT_FOUND", "科研队列不存在", 404)
        require_cohort_owner(existing, actor)
        if existing.status == "ARCHIVED":
            raise DomainError("RES_EXPORT_STATE_INVALID", "已归档队列不可修改", 409)
    with transaction.atomic():
        if existing is None:
            cohort = ResearchCohort.objects.create(
                tenant_id=tenant_id, name=str(name)[:200], owner_id=owner[:64],
                purpose=str(purpose)[:128], data_scope=data_scope if isinstance(data_scope, dict) else {},
                status="DRAFT", version=0,
            )
            version_no = 1
        else:
            cohort = existing
            last = cohort.versions.aggregate(m=Max("version_no")).get("m") or 0
            version_no = int(last) + 1
        version = CohortVersion.objects.create(
            cohort=cohort, version_no=version_no, criteria=compiled,
            criteria_schema_version=int(compiled.get("schema_version", 1)),
            source_text_digest=source_digest, created_by=actor_id(actor)[:64],
            active=False,
        )
        auto = bool(confirmed or merged.get("activate") or merged.get("auto_activate"))
        if auto:
            _activate_version(cohort, version)
    audit(actor, "RESEARCH_COHORT_BUILD", "research_cohort", cohort.pk,
          detail={"cohort_id": str(cohort.pk), "version_no": version_no,
                  "source_text_digest": source_digest, "parse_mode": parse_mode})
    return {
        "cohort_id": str(cohort.pk), "id": str(cohort.pk),
        "cohort_version_id": str(version.pk), "version_id": str(version.pk),
        "version_no": version_no, "cohort_version": version_no,
        "criteria_dsl": compiled, "criteria": compiled,
        "ambiguities": [], "requires_confirmation": not auto,
        "status": cohort.status, "tenant_id": cohort.tenant_id,
        "name": cohort.name, "owner_id": cohort.owner_id,
        "source_text_digest": source_digest,
    }


def _activate_version(cohort, version):
    cohort.versions.filter(active=True).exclude(pk=version.pk).update(active=False)
    if not version.active:
        version.active = True
        version.save(update_fields=["active"])
    if cohort.status == "DRAFT":
        cohort.status = "ACTIVE"
        cohort.version = int(cohort.version) + 1
        cohort.save(update_fields=["status", "version"])
    elif cohort.status == "ACTIVE":
        cohort.version = int(cohort.version) + 1
        cohort.save(update_fields=["version"])


def activate_cohort(cohort_id=None, version_no=None, *, actor=None, tenant_id=None,
                    cohort_version_id=None, criteria=None, confirmed=True, **kwargs):
    payload = kwargs
    if isinstance(cohort_id, dict):
        payload = {**cohort_id, **payload}
        cohort_id = payload.get("cohort_id") or payload.get("id")
    require_permission(actor, "research.cohort.build")
    key = uuid_or_none(cohort_id)
    cohort = ResearchCohort.objects.filter(pk=key).first() if key else None
    if cohort is None or (tenant_id and str(cohort.tenant_id) != str(tenant_id)):
        raise DomainError("RES_COHORT_NOT_FOUND", "科研队列不存在", 404)
    require_cohort_owner(cohort, actor)
    if cohort.status == "ARCHIVED":
        raise DomainError("RES_EXPORT_STATE_INVALID", "已归档队列不可恢复", 409)
    if criteria:
        compiled = parse_natural_language("", criteria=criteria)
        last = cohort.versions.aggregate(m=Max("version_no")).get("m") or 0
        version = CohortVersion.objects.create(
            cohort=cohort, version_no=int(last) + 1, criteria=compiled,
            criteria_schema_version=int(compiled.get("schema_version", 1)),
            source_text_digest=digest_text(canonical_json(compiled)),
            created_by=actor_id(actor)[:64], active=False,
        )
    elif cohort_version_id or payload.get("cohort_version_id"):
        vid = uuid_or_none(cohort_version_id or payload.get("cohort_version_id"))
        version = cohort.versions.filter(pk=vid).first() if vid else None
        if version is None:
            raise DomainError("RES_COHORT_NOT_FOUND", "队列版本不存在", 404)
    elif version_no is not None or payload.get("version_no") is not None:
        vno = int(version_no if version_no is not None else payload.get("version_no"))
        version = cohort.versions.filter(version_no=vno).first()
        if version is None:
            raise DomainError("RES_COHORT_NOT_FOUND", "队列版本不存在", 404)
    else:
        version = cohort.versions.filter(active=True).first() or cohort.versions.order_by("-version_no").first()
        if version is None:
            raise DomainError("RES_COHORT_NOT_FOUND", "队列版本不存在", 404)
    with transaction.atomic():
        _activate_version(cohort, version)
        cohort.refresh_from_db()
    audit(actor, "RESEARCH_COHORT_ACTIVATE", "research_cohort", cohort.pk,
          detail={"cohort_id": str(cohort.pk), "version_no": version.version_no})
    return _cohort_dto(cohort, version)


def archive_cohort(cohort_id=None, *, actor=None, tenant_id=None, **kwargs):
    if isinstance(cohort_id, dict):
        kwargs = {**cohort_id, **kwargs}
        cohort_id = kwargs.get("cohort_id") or kwargs.get("id")
    require_permission(actor, "research.cohort.build")
    key = uuid_or_none(cohort_id)
    cohort = ResearchCohort.objects.filter(pk=key).first() if key else None
    if cohort is None or (tenant_id and str(cohort.tenant_id) != str(tenant_id)):
        raise DomainError("RES_COHORT_NOT_FOUND", "科研队列不存在", 404)
    require_cohort_owner(cohort, actor)
    if cohort.status == "ARCHIVED":
        raise DomainError("RES_EXPORT_STATE_INVALID", "队列已归档", 409)
    cohort.status = "ARCHIVED"
    cohort.version = int(cohort.version) + 1
    cohort.save(update_fields=["status", "version"])
    audit(actor, "RESEARCH_COHORT_ARCHIVE", "research_cohort", cohort.pk)
    return {"cohort_id": str(cohort.pk), "status": cohort.status, "version": int(cohort.version)}


def _cohort_dto(cohort, version=None):
    version = version or cohort.versions.filter(active=True).first() or cohort.versions.order_by("-version_no").first()
    return {
        "cohort_id": str(cohort.pk), "id": str(cohort.pk), "tenant_id": cohort.tenant_id,
        "name": cohort.name, "owner_id": cohort.owner_id, "purpose": cohort.purpose,
        "data_scope": cohort.data_scope, "status": cohort.status,
        "version": int(cohort.version), "created_at": utc_iso(cohort.created_at),
        "cohort_version_id": str(version.pk) if version else None,
        "version_id": str(version.pk) if version else None,
        "version_no": int(version.version_no) if version else None,
        "cohort_version": int(version.version_no) if version else None,
        "criteria_dsl": version.criteria if version else {},
        "criteria": version.criteria if version else {},
        "active": bool(version.active) if version else False,
    }


def list_cohorts(actor=None, tenant_id=None, status=None, **kwargs):
    require_permission(actor, "research.cohort.read")
    qs = ResearchCohort.objects.all()
    if tenant_id:
        qs = qs.filter(tenant_id=str(tenant_id))
    if status:
        qs = qs.filter(status=str(status).upper())
    if actor is not None and actor_role(actor) == "researcher":
        qs = qs.filter(owner_id=actor_id(actor))
    rows = [_cohort_dto(c) for c in qs.order_by("-created_at")]
    return {"items": rows, "count": len(rows), "cohorts": rows}


def get_cohort(cohort_id=None, *, actor=None, tenant_id=None, version_no=None, **kwargs):
    require_permission(actor, "research.cohort.read")
    key = uuid_or_none(cohort_id)
    cohort = ResearchCohort.objects.filter(pk=key).first() if key else None
    if cohort is None or (tenant_id and str(cohort.tenant_id) != str(tenant_id)):
        raise DomainError("RES_COHORT_NOT_FOUND", "科研队列不存在", 404)
    require_cohort_owner(cohort, actor)
    version = None
    if version_no is not None:
        version = cohort.versions.filter(version_no=int(version_no)).first()
    dto = _cohort_dto(cohort, version)
    dto["versions"] = [
        {"cohort_version_id": str(v.pk), "version_id": str(v.pk), "version_no": v.version_no,
         "active": v.active, "created_at": utc_iso(v.created_at),
         "criteria_schema_version": v.criteria_schema_version}
        for v in cohort.versions.order_by("version_no")
    ]
    return dto


def resolve_cohort_version(cohort_id=None, cohort_version=None, *, tenant_id=None,
                           cohort_version_id=None):
    key = uuid_or_none(cohort_id)
    cohort = ResearchCohort.objects.filter(pk=key).first() if key else None
    if cohort is None or (tenant_id and str(cohort.tenant_id) != str(tenant_id)):
        raise DomainError("RES_COHORT_NOT_FOUND", "科研队列不存在", 404)
    version = None
    if cohort_version_id not in (None, ""):
        vid = uuid_or_none(cohort_version_id)
        version = cohort.versions.filter(pk=vid).first() if vid else None
    if version is None and cohort_version not in (None, ""):
        vid = uuid_or_none(cohort_version)
        if vid is not None:
            version = cohort.versions.filter(pk=vid).first()
        else:
            try:
                version = cohort.versions.filter(version_no=int(cohort_version)).first()
            except (TypeError, ValueError):
                version = None
    if version is None:
        version = cohort.versions.filter(active=True).first()
    if version is None:
        version = cohort.versions.order_by("-version_no").first()
    if version is None:
        raise DomainError("RES_COHORT_NOT_FOUND", "队列版本不存在", 404)
    return cohort, version


def preview_cohort(cohort_id=None, cohort_version=None, grouping=None, *, actor=None,
                   tenant_id=None, cohort_version_id=None, purpose="RESEARCH",
                   threshold=None, **kwargs):
    if isinstance(cohort_id, dict):
        kwargs = {**cohort_id, **kwargs}
        cohort_id = kwargs.get("cohort_id") or kwargs.get("id")
        cohort_version = kwargs.get("cohort_version", cohort_version)
        grouping = kwargs.get("grouping", grouping)
    require_permission(actor, "research.cohort.read")
    cohort, version = resolve_cohort_version(
        cohort_id, cohort_version, tenant_id=tenant_id, cohort_version_id=cohort_version_id,
    )
    require_cohort_owner(cohort, actor)
    tenant = str(tenant_id or cohort.tenant_id or "default")
    snap = policy_snapshot(tenant)
    subjects = research_subjects(version.criteria, actor=actor, tenant_id=tenant, purpose=purpose)
    count = len(subjects)
    group_fields = grouping if grouping is not None else kwargs.get("group_by") or "all"
    if isinstance(group_fields, str) and "," in group_fields:
        group_fields = [x.strip() for x in group_fields.split(",") if x.strip()]
    groups_raw = _aggregate_groups(subjects, group_fields, actor=actor)
    minimum = int(threshold or getattr(settings, "RESEARCH_SMALL_CELL_THRESHOLD", 5) or 5)
    groups = []
    suppressed_cells = 0
    for item in groups_raw:
        suppressed = item["count"] < minimum
        if suppressed:
            suppressed_cells += item["count"]
        groups.append({
            "key": item["key"],
            "count": 0 if suppressed else item["count"],
            "suppressed": suppressed,
        })
    computed = now_utc()
    preview = CohortPreview.objects.create(
        cohort_version=version, requested_by=actor_id(actor)[:64],
        policy_version=str(snap.get("policy_version") or ""), groups=groups,
        suppressed_cells=suppressed_cells, computed_at=computed,
        expires_at=computed + timedelta(hours=1),
    )
    audit(actor, "RESEARCH_COHORT_PREVIEW", "cohort_preview", preview.pk,
          detail={"cohort_id": str(cohort.pk), "version_no": version.version_no,
                  "matched_count": count, "suppressed_cells": suppressed_cells,
                  "policy_version": str(snap.get("policy_version") or "")},
          purpose=purpose)
    return {
        "preview_id": str(preview.pk), "cohort_id": str(cohort.pk),
        "cohort_version_id": str(version.pk), "cohort_version": version.version_no,
        "total_suppressed": suppressed_cells, "suppressed_cells": suppressed_cells,
        "groups": groups, "matched_count": count, "total": count,
        "evaluated_at": utc_iso(computed), "expires_at": utc_iso(preview.expires_at),
        "policy_version": preview.policy_version,
        "small_cell_threshold": minimum,
    }
