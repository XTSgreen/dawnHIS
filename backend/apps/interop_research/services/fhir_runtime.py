"""FHIR 运行时：逐对象统一策略裁决、脱敏、操作审计、限流与引用包含。"""

from __future__ import annotations

import hashlib
import time
from collections import defaultdict, deque

from django.conf import settings

from apps.diagnostics import facade as diagnostics
from apps.kernel import facade as kernel
from dawn_his.exceptions import DomainError

from ..models import FHIRClient, FHIROperationLog
from .common import actor_id, canonical_json, digest_json, now_utc
from .fhir_common import (
    RESOURCE_TYPES, canonical_type, fhir_error, require_permission_scope,
)
from .fhir_map import SEARCH_PARAMS, dto_patient_encounter, fetch_resource
from .fhir_mappers import map_resource

_RATE_BUCKETS: dict[str, deque] = defaultdict(deque)


def rate_limit(scope, cost=1):
    limit = int(getattr(settings, "FHIR_RATE_LIMIT_PER_MINUTE", 120) or 120)
    key = f"{scope.get('tenant')}:{scope.get('client') or scope.get('subject')}"
    bucket = _RATE_BUCKETS[key]
    now = time.time()
    while bucket and now - bucket[0] > 60:
        bucket.popleft()
    if len(bucket) + cost > limit:
        raise fhir_error("FHIR_RATE_LIMITED", "FHIR 搜索或分页超出配额", 429, issue="throttled")
    bucket.extend([now] * cost)


def snapshot_policy(scope):
    try:
        snap = diagnostics.policy_snapshot(scope.get("tenant_id") or scope.get("tenant") or "default")
    except Exception as exc:
        raise fhir_error("FHIR_DEPENDENCY_UNAVAILABLE", "统一策略服务暂不可用", 503,
                         issue="transient") from exc
    if not isinstance(snap, dict):
        snap = {"policy_version": str(snap)}
    version = str(snap.get("policy_version") or snap.get("version") or "")
    if not version:
        raise fhir_error("FHIR_DEPENDENCY_UNAVAILABLE", "策略版本缺失", 503, issue="transient")
    scope["policy_version"] = version
    return version


def _staff_actor(scope, action):
    actor = scope.get("actor")
    if actor is not None:
        return actor
    roles = ("sys_admin",) if action == "READ" else (
        "inpatient_doc", "outpatient_doc", "nurse", "technician", "sys_admin",
    )
    try:
        resolved = kernel.active_staff_actor(roles) or kernel.active_staff_actor(None)
    except Exception:
        resolved = None
    if resolved is None:
        return None
    scope["actor"] = resolved
    return resolved


def authorize_object(scope, rtype, action, *, patient_id=None, encounter_id=None, object_id=None):
    rtype = canonical_type(rtype) or str(rtype)
    act = "WRITE" if str(action).upper() in ("WRITE", "CREATE", "UPDATE") else (
        str(action).upper() if str(action).upper() in ("READ", "SEARCH", "LIST") else "READ"
    )
    actor = _staff_actor(scope, act)
    if actor is None:
        raise fhir_error("FHIR_DEPENDENCY_UNAVAILABLE", "缺少可绑定服务主体", 503, issue="transient")
    if not require_permission_scope(scope, "fhir.write.mapped" if act == "WRITE" else "fhir.read"):
        return {"allowed": False, "decision": "DENY", "reason_code": "FHIR_SCOPE_INVALID",
                "masked": False, "field_mask": {}}
    try:
        decision = diagnostics.evaluate_clinical_object_access(
            actor, rtype, act, patient_id=patient_id, encounter_id=encounter_id,
            object_id=object_id, purpose=scope.get("purpose") or "CLINICAL",
            tenant_id=scope.get("tenant") or "default", audit=False,
        )
    except DomainError as exc:
        if str(exc.code).startswith("ACCESS_DEPENDENCY"):
            raise fhir_error("FHIR_DEPENDENCY_UNAVAILABLE", "统一策略服务暂不可用", 503,
                             issue="transient") from exc
        raise fhir_error("FHIR_DEPENDENCY_UNAVAILABLE", "统一策略裁决失败", 503,
                         issue="transient") from exc
    except Exception as exc:
        raise fhir_error("FHIR_DEPENDENCY_UNAVAILABLE", "统一策略服务暂不可用", 503,
                         issue="transient") from exc
    if decision is None:
        raise fhir_error("FHIR_DEPENDENCY_UNAVAILABLE", "统一策略裁决为空", 503,
                         issue="transient")
    getter = decision.get if hasattr(decision, "get") else lambda k, d=None: getattr(decision, k, d)
    return {
        "allowed": bool(getter("allowed", False)),
        "decision": str(getter("decision", "DENY") or "DENY"),
        "reason_code": str(getter("reason_code", "ACCESS_DENIED") or "ACCESS_DENIED"),
        "masked": bool(getter("masked", False)),
        "field_mask": dict(getter("field_mask", {}) or {}),
    }


def apply_mask(resource, decision, rtype):
    if not isinstance(decision, dict) or not decision.get("masked"):
        return resource
    result = dict(resource)
    if rtype == "Patient":
        if "name" in result:
            result["name"] = [{"text": "[MASKED]"}]
        result.pop("identifier", None)
        result.pop("birthDate", None)
        result["meta"] = {**(result.get("meta") or {}), "security": [{"code": "RESTRICTED"}]}
        return result
    if "conclusion" in result:
        result["conclusion"] = "[MASKED]"
    if "description" in result:
        result["description"] = "[MASKED]"
    if "text" in result and rtype == "Composition":
        result["text"] = {"div": "[MASKED]"}
    result["meta"] = {**(result.get("meta") or {}), "security": [{"code": "RESTRICTED"}]}
    return result


def log_operation(scope, resource_type, operation, *, resource_id=None, query_digest=None,
                  decision="ALLOW", reason_codes=None, object_refs=None, page_no=0,
                  latency_ms=0):
    client_pk = scope.get("client_pk")
    client_row = None
    if client_pk:
        try:
            client_row = FHIRClient.objects.filter(pk=client_pk).first()
        except Exception:
            client_row = None
    if client_row is None and scope.get("client_id"):
        client_row = FHIRClient.objects.filter(client_id=scope["client_id"]).first()
    rid = None
    if resource_id:
        try:
            from uuid import UUID
            rid = UUID(str(resource_id))
        except (ValueError, TypeError, AttributeError):
            rid = None
    refs = sorted({str(x) for x in (object_refs or []) if x})
    qd = query_digest or digest_json({"resource_type": resource_type, "operation": operation})
    for item in (qd, digest_json(refs)):
        if len(str(item)) != 64:
            raise fhir_error("FHIR_DEPENDENCY_UNAVAILABLE", "审计摘要长度非法", 503, issue="transient")
    try:
        return FHIROperationLog.objects.create(
            request_id=digest_json({
                "client": scope.get("client"), "subject": scope.get("subject"),
                "operation": operation, "resource_type": resource_type,
                "query_digest": qd, "nonce": time.time_ns(),
            })[:64],
            client=client_row, tenant_id=str(scope.get("tenant") or "default")[:64],
            principal_subject=str(scope.get("subject") or "anonymous")[:128],
            resource_type=str(resource_type or "")[:64], resource_id=rid,
            operation=operation, query_digest=qd,
            purpose=str(scope.get("purpose") or "CLINICAL")[:64],
            decision=decision, reason_codes=[str(x) for x in (reason_codes or [])][:20],
            object_refs_digest=digest_json(refs), page_no=max(0, int(page_no or 0)),
            latency_ms=max(0, int(latency_ms or 0)), occurred_at=now_utc(),
        )
    except DomainError:
        raise
    except Exception as exc:
        raise fhir_error("FHIR_DEPENDENCY_UNAVAILABLE", "访问日志写入失败", 503,
                         issue="transient") from exc


def audit_fhir(scope, action, resource_type, resource_id, decision, reason="", detail=None):
    actor = scope.get("actor")
    try:
        kernel.record_audit(
            actor_id=actor_id(actor) if actor is not None else str(scope.get("subject") or "fhir-client"),
            actor_name=str((actor or {}).get("username") or scope.get("subject") or "fhir-client"),
            actor_role=str((actor or {}).get("role") or "service"),
            action=f"FHIR_{action}", resource_type=str(resource_type or "fhir_resource"),
            resource_id=str(resource_id or resource_type or "fhir"),
            result="SUCCESS" if decision == "ALLOW" else "DENIED",
            purpose_of_use=str(scope.get("purpose") or "CLINICAL"),
            detail={"decision": decision, "reason": str(reason or ""),
                    "client": str(scope.get("client") or ""),
                    "tenant": str(scope.get("tenant") or "default"), **(detail or {})},
        )
    except Exception:
        # 访问日志已落库；kernel 审计异常不应向调用方泄露细节。
        pass


def query_digest_for(rtype, params, *, exclude=()):
    filtered = {}
    for key, value in (params or {}).items():
        if key in exclude or key in ("page_token", "_page_token", "pageToken"):
            continue
        if isinstance(value, (list, tuple)):
            filtered[str(key)] = [str(x) for x in value]
        else:
            filtered[str(key)] = str(value)
    return digest_json({"resource_type": canonical_type(rtype) or str(rtype), "params": filtered})


def page_count(params):
    raw = params.get("_count", 20)
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else 20
    try:
        count = int(raw if raw not in (None, "") else 20)
    except (TypeError, ValueError) as exc:
        raise fhir_error("FHIR_SEARCH_PARAM_INVALID", "_count 必须为整数", 400,
                         issue="invalid", param="_count") from exc
    if count < 0:
        raise fhir_error("FHIR_SEARCH_PARAM_INVALID", "_count 不能为负数", 400,
                         issue="invalid", param="_count")
    if count == 0:
        count = 20
    if count > 100:
        raise fhir_error("FHIR_RATE_LIMITED", "_count 超过上限 100", 429, issue="throttled")
    return count


def page_offset(params):
    raw = params.get("_offset")
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else 0
    if raw in (None, ""):
        return 0
    try:
        offset = int(raw)
    except (TypeError, ValueError) as exc:
        raise fhir_error("FHIR_SEARCH_PARAM_INVALID", "_offset 必须为整数", 400,
                         issue="invalid", param="_offset") from exc
    if offset < 0:
        raise fhir_error("FHIR_SEARCH_PARAM_INVALID", "_offset 不能为负数", 400,
                         issue="invalid", param="_offset")
    return offset


def expand_includes(scope, rtype, entries, resources, params, policy_version, base_resources):
    """对 _include/_revinclude 的每个引用对象独立鉴权，未授权剔除并记录原因码。"""
    included = []
    filtered = []
    seen = {(canonical_type(r.get("resourceType")), str(r.get("id"))) for r in resources}
    include_tokens = params.get("_include") or []
    rev_tokens = params.get("_revinclude") or []
    if isinstance(include_tokens, str):
        include_tokens = include_tokens.split(",")
    if isinstance(rev_tokens, str):
        rev_tokens = rev_tokens.split(",")
    for raw in include_tokens:
        token = str(raw).strip()
        parts = token.split(":")
        if len(parts) < 2:
            continue
        source_type, search_param = parts[0], parts[1]
        target_type = "Patient" if search_param in ("subject", "patient") else (
            "Encounter" if search_param == "encounter" else ""
        )
        if not target_type:
            continue
        for resource in resources:
            if canonical_type(resource.get("resourceType")) != canonical_type(source_type):
                continue
            ref = resource.get("encounter" if search_param == "encounter" else "subject")
            if not isinstance(ref, dict) or not ref.get("reference"):
                continue
            rid = str(ref["reference"]).split("/")[-1]
            dto = fetch_resource(target_type, rid)
            if dto is None:
                filtered.append((target_type, rid, "INCLUDE_OBJECT_NOT_FOUND"))
                continue
            pid, eid = dto_patient_encounter(target_type, dto)
            decision = authorize_object(scope, target_type, "READ", patient_id=pid, encounter_id=eid)
            if not decision["allowed"]:
                filtered.append((target_type, rid, "INCLUDE_POLICY_DENIED"))
                continue
            mapped = apply_mask(map_resource(dto, target_type), decision, target_type)
            key = (target_type, str(mapped.get("id")))
            if key in seen:
                continue
            seen.add(key)
            included.append(mapped)
    for raw in rev_tokens:
        token = str(raw).strip()
        parts = token.split(":")
        if len(parts) < 3:
            continue
        source_type, target_type, link_param = parts[0], parts[1], parts[2]
        for resource in resources:
            if canonical_type(resource.get("resourceType")) != canonical_type(source_type):
                continue
            pid = str(resource.get("id") or "")
            if not pid:
                continue
            try:
                candidates = search_candidates_safe(target_type, {link_param: pid})
            except Exception as exc:
                raise fhir_error("FHIR_DEPENDENCY_UNAVAILABLE", "包含资源读取失败", 503,
                                 issue="transient") from exc
            for dto in candidates:
                c_pid, c_eid = dto_patient_encounter(target_type, dto)
                decision = authorize_object(scope, target_type, "READ",
                                            patient_id=c_pid, encounter_id=c_eid)
                if not decision["allowed"]:
                    filtered.append((target_type, str(dto.get("id") or ""), "REVINCLUDE_POLICY_DENIED"))
                    continue
                mapped = apply_mask(map_resource(dto, target_type), decision, target_type)
                key = (target_type, str(mapped.get("id")))
                if key in seen:
                    continue
                seen.add(key)
                included.append(mapped)
    if filtered:
        log_operation(
            scope, rtype, "INCLUDE",
            query_digest=query_digest_for(rtype, params, exclude=("_include", "_revinclude", "_count", "_offset")),
            decision="FILTERED", reason_codes=sorted({reason for _t, _i, reason in filtered}),
            object_refs=[i for _t, i, _r in filtered],
        )
        audit_fhir(scope, "INCLUDE", rtype, rtype, "FILTERED", "INCLUDE_FILTERED",
                   {"filtered_count": len(filtered)})
    return included, filtered


def search_candidates_safe(rtype, params):
    from .fhir_map import _search_common
    return _search_common(canonical_type(rtype), params)
