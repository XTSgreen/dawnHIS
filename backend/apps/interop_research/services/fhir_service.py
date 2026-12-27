"""FHIR 详情读取、条件搜索、$everything 与统一对象策略逐项裁决。"""

from __future__ import annotations

import time

from dawn_his.exceptions import DomainError

from .common import digest_json
from .fhir_common import (
    canonical_type, decode_page_token, encode_page_token, fhir_error,
    log_anonymous_denied, resolve_scope, scope_allows,
)
from .fhir_map import (
    SEARCH_PARAMS, _search_common, dto_patient_encounter, fetch_resource,
    validate_search_params,
)
from .fhir_mappers import map_resource
from .fhir_runtime import (
    apply_mask, audit_fhir, authorize_object, expand_includes, log_operation,
    page_count, page_offset, query_digest_for, rate_limit, snapshot_policy,
)

EVERYTHING_TYPES = (
    "Encounter", "Condition", "DocumentReference", "Composition", "Observation",
    "DiagnosticReport", "ImagingStudy", "Specimen", "MedicationRequest",
    "MedicationAdministration", "AllergyIntolerance", "Procedure",
)
EVERYTHING_PARAMS = {"_count", "_offset", "_page", "page_token", "_page_token", "start", "end", "_since"}


def validate_scope(request=None, **kwargs):
    return resolve_scope(request=request, **kwargs)


def _resolve(scope, kwargs, operation, resource_type, client_hint=None):
    try:
        return resolve_scope(scope, **kwargs)
    except DomainError as exc:
        if str(exc.code).startswith("FHIR_"):
            log_anonymous_denied(resource_type, operation, exc.code, client_id=client_hint or kwargs.get("client_id"))
        raise


def _require_scope(scopes, rtype, action, operation, resource_type):
    if not scope_allows(scopes, rtype, action):
        raise fhir_error("FHIR_SCOPE_INVALID", f"scope 不允许 {rtype} {action}", 403, issue="forbidden")


def _permission(scope, permission):
    actor = scope.get("actor")
    if actor is None:
        return True
    from apps.kernel import facade as kernel
    try:
        kernel.require_permission(actor, permission)
        return True
    except DomainError:
        return False


def read(resource_type, resource_id, scope=None, **kwargs):
    started = time.time()
    rtype = canonical_type(resource_type)
    if not rtype:
        log_anonymous_denied(resource_type, "READ", "FHIR_UNSUPPORTED_RESOURCE")
        raise fhir_error("FHIR_UNSUPPORTED_RESOURCE", "未映射的资源类型", 404, issue="not-supported")
    scope = _resolve(scope, kwargs, "READ", rtype)
    if not _permission(scope, "fhir.read"):
        log_operation(scope, rtype, "READ", resource_id=resource_id, decision="DENY",
                      reason_codes=["FHIR_SCOPE_INVALID"], latency_ms=int((time.time() - started) * 1000))
        raise fhir_error("FHIR_SCOPE_INVALID", "主体缺少 fhir.read 权限", 403, issue="forbidden")
    if not scope_allows(scope.get("scopes"), rtype, "read"):
        log_operation(scope, rtype, "READ", resource_id=resource_id, decision="DENY",
                      reason_codes=["FHIR_SCOPE_INVALID"], latency_ms=int((time.time() - started) * 1000))
        raise fhir_error("FHIR_SCOPE_INVALID", f"scope 不允许读取 {rtype}", 403, issue="forbidden")
    rate_limit(scope)
    policy_version = snapshot_policy(scope)
    rid = str(resource_id or "").strip()
    if not rid:
        raise fhir_error("FHIR_OBJECT_NOT_FOUND", "对象不存在或不可见", 404, issue="not-found")
    try:
        dto = fetch_resource(rtype, rid)
    except DomainError:
        raise
    except Exception as exc:
        raise fhir_error("FHIR_DEPENDENCY_UNAVAILABLE", "领域门面读取失败", 503,
                         issue="transient") from exc
    if dto is None:
        log_operation(scope, rtype, "READ", resource_id=rid, decision="DENY",
                      reason_codes=["FHIR_OBJECT_NOT_FOUND"],
                      latency_ms=int((time.time() - started) * 1000))
        audit_fhir(scope, "READ", rtype, rid, "DENY", "FHIR_OBJECT_NOT_FOUND")
        raise fhir_error("FHIR_OBJECT_NOT_FOUND", "对象不存在或不可见", 404, issue="not-found")
    pid, eid = dto_patient_encounter(rtype, dto)
    decision = authorize_object(scope, rtype, "READ", patient_id=pid, encounter_id=eid)
    if not decision["allowed"]:
        log_operation(scope, rtype, "READ", resource_id=rid, decision="DENY",
                      reason_codes=[decision.get("reason_code") or "ACCESS_DENIED"],
                      object_refs=[rid], latency_ms=int((time.time() - started) * 1000))
        audit_fhir(scope, "READ", rtype, rid, "DENY", decision.get("reason_code") or "ACCESS_DENIED")
        raise fhir_error("FHIR_OBJECT_NOT_FOUND", "对象不存在或不可见", 404, issue="not-found")
    resource = apply_mask(map_resource(dto, rtype), decision, rtype)
    resource.setdefault("meta", {})
    if policy_version:
        resource["meta"]["policyVersion"] = policy_version
    log_operation(scope, rtype, "READ", resource_id=rid, decision="ALLOW",
                  reason_codes=["MASKED" if decision.get("masked") else "ALLOWED"],
                  object_refs=[rid], latency_ms=int((time.time() - started) * 1000))
    audit_fhir(scope, "READ", rtype, rid, "ALLOW", "MASKED" if decision.get("masked") else "ALLOWED")
    return resource


def search(resource_type, params=None, scope=None, **kwargs):
    started = time.time()
    rtype = canonical_type(resource_type)
    if not rtype:
        log_anonymous_denied(resource_type, "SEARCH", "FHIR_UNSUPPORTED_RESOURCE")
        raise fhir_error("FHIR_UNSUPPORTED_RESOURCE", "未映射的资源类型", 404, issue="not-supported")
    scope = _resolve(scope, kwargs, "SEARCH", rtype)
    params = dict(params or {})
    if not _permission(scope, "fhir.search"):
        log_operation(scope, rtype, "SEARCH", decision="DENY", reason_codes=["FHIR_SCOPE_INVALID"])
        raise fhir_error("FHIR_SCOPE_INVALID", "主体缺少 fhir.search 权限", 403, issue="forbidden")
    if not scope_allows(scope.get("scopes"), rtype, "read"):
        log_operation(scope, rtype, "SEARCH", decision="DENY", reason_codes=["FHIR_SCOPE_INVALID"])
        raise fhir_error("FHIR_SCOPE_INVALID", f"scope 不允许搜索 {rtype}", 403, issue="forbidden")
    rate_limit(scope)
    validate_search_params(rtype, params)
    policy_version = snapshot_policy(scope)
    count = page_count(params)
    offset = page_offset(params)
    token_raw = params.get("page_token") or params.get("_page_token") or params.get("pageToken")
    query_digest = query_digest_for(
        rtype, params, exclude=("_count", "_offset", "_page", "page_token", "_page_token", "pageToken")
    )
    expected = {"subject": scope.get("subject"), "tenant": scope.get("tenant"),
                "query_digest": query_digest, "policy_version": policy_version}
    if token_raw:
        payload = decode_page_token(token_raw, expected)
        offset = max(0, int(payload.get("offset") or 0))
        count = max(1, min(100, int(payload.get("count") or count)))
    try:
        candidates = _search_common(rtype, params)
    except DomainError:
        raise
    except Exception as exc:
        raise fhir_error("FHIR_DEPENDENCY_UNAVAILABLE", "领域门面搜索失败", 503,
                         issue="transient") from exc
    authorized = []
    filtered = 0
    refs = []
    for dto in candidates:
        pid, eid = dto_patient_encounter(rtype, dto)
        decision = authorize_object(scope, rtype, "READ", patient_id=pid, encounter_id=eid)
        if not decision["allowed"]:
            filtered += 1
            continue
        mapped = apply_mask(map_resource(dto, rtype), decision, rtype)
        authorized.append(mapped)
        refs.append(str(mapped.get("id") or ""))
    total = len(authorized)
    page_resources = authorized[offset:offset + count]
    entries = [{"resource": resource} for resource in page_resources]
    include_params_present = bool(params.get("_include") or params.get("_revinclude"))
    include_filtered = 0
    if include_params_present and page_resources:
        included, dropped = expand_includes(
            scope, rtype, entries, page_resources, params, policy_version, authorized,
        )
        include_filtered = len(dropped)
        entries.extend({"resource": resource} for resource in included)
    links = [{"relation": "self", "url": f"/fhir/r4/{rtype}"}]
    next_offset = offset + count
    next_token = None
    if next_offset < total:
        next_token = encode_page_token({
            "subject": scope.get("subject"), "tenant": scope.get("tenant"),
            "query_digest": query_digest, "policy_version": policy_version,
            "offset": next_offset, "count": count, "page": (offset // max(count, 1)) + 2,
            "resource_type": rtype,
        })
        links.append({"relation": "next", "url": f"/fhir/r4/{rtype}?page_token={next_token}"})
    bundle = {
        "resourceType": "Bundle", "type": "searchset", "total": total,
        "entry": entries, "link": links,
        "meta": {"policyVersion": policy_version, "filteredCount": filtered + include_filtered},
    }
    if next_token:
        bundle["page_token"] = next_token
    decision_value = "FILTERED" if (filtered or include_filtered) else "ALLOW"
    reasons = []
    if filtered:
        reasons.append("POLICY_FILTERED")
    if include_filtered:
        reasons.append("INCLUDE_FILTERED")
    if not reasons:
        reasons.append("ALLOWED")
    log_operation(scope, rtype, "SEARCH", query_digest=query_digest, decision=decision_value,
                  reason_codes=reasons, object_refs=refs,
                  page_no=offset // max(count, 1),
                  latency_ms=int((time.time() - started) * 1000))
    audit_fhir(scope, "SEARCH", rtype, rtype, decision_value, ",".join(reasons),
               {"filtered_count": filtered, "include_filtered": include_filtered,
                "total": total, "page": offset // max(count, 1)})
    return bundle


def everything(patient_id, scope=None, params=None, **kwargs):
    started = time.time()
    scope = _resolve(scope, kwargs, "EVERYTHING", "Patient")
    params = dict(params or {})
    if not _permission(scope, "fhir.everything"):
        log_operation(scope, "Patient", "EVERYTHING", resource_id=patient_id, decision="DENY",
                      reason_codes=["FHIR_SCOPE_INVALID"])
        raise fhir_error("FHIR_SCOPE_INVALID", "主体缺少 fhir.everything 权限", 403, issue="forbidden")
    if not scope_allows(scope.get("scopes"), "Patient", "read"):
        raise fhir_error("FHIR_SCOPE_INVALID", "scope 不允许读取 Patient", 403, issue="forbidden")
    rate_limit(scope)
    for key in params:
        if key not in EVERYTHING_PARAMS:
            raise fhir_error("FHIR_SEARCH_PARAM_INVALID", f"$everything 不支持参数: {key}", 400,
                             issue="invalid", param=key)
    policy_version = snapshot_policy(scope)
    count = page_count(params)
    offset = page_offset(params)
    token_raw = params.get("page_token") or params.get("_page_token")
    query_digest = digest_json({
        "everything": str(patient_id),
        "params": {k: str(v) for k, v in params.items()
                   if k in ("start", "end", "_since")},
    })
    expected = {"subject": scope.get("subject"), "tenant": scope.get("tenant"),
                "query_digest": query_digest, "policy_version": policy_version}
    if token_raw:
        payload = decode_page_token(token_raw, expected)
        offset = max(0, int(payload.get("offset") or 0))
        count = max(1, min(100, int(payload.get("count") or count)))
    try:
        patient = fetch_resource("Patient", str(patient_id))
    except DomainError:
        raise
    except Exception as exc:
        raise fhir_error("FHIR_DEPENDENCY_UNAVAILABLE", "患者只读门面失败", 503,
                         issue="transient") from exc
    if patient is None:
        log_operation(scope, "Patient", "EVERYTHING", resource_id=patient_id, decision="DENY",
                      reason_codes=["FHIR_OBJECT_NOT_FOUND"])
        audit_fhir(scope, "EVERYTHING", "Patient", patient_id, "DENY", "FHIR_OBJECT_NOT_FOUND")
        raise fhir_error("FHIR_OBJECT_NOT_FOUND", "对象不存在或不可见", 404, issue="not-found")
    pid_str = str(patient.get("patient_id") or patient.get("id") or patient_id)
    patient_decision = authorize_object(scope, "Patient", "READ", patient_id=pid_str)
    if not patient_decision["allowed"]:
        log_operation(scope, "Patient", "EVERYTHING", resource_id=pid_str, decision="DENY",
                      reason_codes=[patient_decision.get("reason_code") or "ACCESS_DENIED"])
        audit_fhir(scope, "EVERYTHING", "Patient", pid_str, "DENY", "ACCESS_DENIED")
        raise fhir_error("FHIR_OBJECT_NOT_FOUND", "对象不存在或不可见", 404, issue="not-found")
    resources = [apply_mask(map_resource(patient, "Patient"), patient_decision, "Patient")]
    refs = [pid_str]
    filtered = 0
    child_params = {"patient": pid_str}
    for key in ("start", "end", "_since"):
        if params.get(key) not in (None, ""):
            child_params[key] = params[key]
    for child_type in EVERYTHING_TYPES:
        try:
            candidates = _search_common(child_type, child_params)
        except DomainError:
            raise
        except Exception as exc:
            raise fhir_error("FHIR_DEPENDENCY_UNAVAILABLE", "关联资源读取失败", 503,
                             issue="transient") from exc
        for dto in candidates:
            c_pid, c_eid = dto_patient_encounter(child_type, dto)
            decision = authorize_object(scope, child_type, "READ",
                                        patient_id=c_pid, encounter_id=c_eid)
            if not decision["allowed"]:
                filtered += 1
                continue
            mapped = apply_mask(map_resource(dto, child_type), decision, child_type)
            resources.append(mapped)
            refs.append(str(mapped.get("id") or ""))
    total = len(resources)
    page_resources = resources[offset:offset + count]
    entries = [{"resource": resource} for resource in page_resources]
    links = [{"relation": "self", "url": f"/fhir/r4/Patient/{pid_str}/$everything"}]
    next_token = None
    next_offset = offset + count
    if next_offset < total:
        next_token = encode_page_token({
            "subject": scope.get("subject"), "tenant": scope.get("tenant"),
            "query_digest": query_digest, "policy_version": policy_version,
            "offset": next_offset, "count": count, "patient": pid_str,
            "page": (offset // max(count, 1)) + 2,
        })
        links.append({"relation": "next",
                      "url": f"/fhir/r4/Patient/{pid_str}/$everything?page_token={next_token}"})
    bundle = {
        "resourceType": "Bundle", "type": "searchset", "total": total,
        "entry": entries, "link": links,
        "meta": {"policyVersion": policy_version, "filteredCount": filtered,
                 "generatedAt": __import__("datetime").datetime.now(
                     __import__("datetime").timezone.utc).isoformat()},
    }
    if next_token:
        bundle["page_token"] = next_token
    decision_value = "FILTERED" if filtered else "ALLOW"
    reasons = ["POLICY_FILTERED"] if filtered else ["ALLOWED"]
    log_operation(scope, "Patient", "EVERYTHING", resource_id=pid_str, query_digest=query_digest,
                  decision=decision_value, reason_codes=reasons, object_refs=refs,
                  page_no=offset // max(count, 1),
                  latency_ms=int((time.time() - started) * 1000))
    audit_fhir(scope, "EVERYTHING", "Patient", pid_str, decision_value, ",".join(reasons),
               {"filtered_count": filtered, "total": total, "page": offset // max(count, 1)})
    return bundle
