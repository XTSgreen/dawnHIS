"""FHIR 受控适配公共层：OperationOutcome、PrincipalScope 认证与签名分页游标。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from apps.kernel import facade as kernel
from dawn_his.exceptions import DomainError

from .common import actor_id, actor_role, canonical_json, now_utc

RESOURCE_TYPES = {
    "patient": "Patient", "encounter": "Encounter", "observation": "Observation",
    "diagnosticreport": "DiagnosticReport", "medicationrequest": "MedicationRequest",
    "medicationadministration": "MedicationAdministration", "condition": "Condition",
    "allergyintolerance": "AllergyIntolerance", "documentreference": "DocumentReference",
    "composition": "Composition", "specimen": "Specimen", "procedure": "Procedure",
    "imagingstudy": "ImagingStudy",
}
ALLOWED_PURPOSES = {
    "CLINICAL", "RESEARCH", "PUBLIC_HEALTH", "OPERATIONS", "QUALITY", "PAYMENT",
}
WRITE_TYPES = {"MedicationRequest", "MedicationAdministration", "DocumentReference", "Composition"}


def canonical_type(value):
    text = str(value or "").strip()
    return RESOURCE_TYPES.get(text.lower(), text if text in RESOURCE_TYPES.values() else "")


def outcome(issue_code, diagnostics, *, code=None, severity="error", param=None):
    issue = {
        "severity": severity, "code": str(issue_code or "processing"),
        "diagnostics": str(diagnostics or ""),
    }
    if param:
        issue["expression"] = [str(param)]
    result = {"resourceType": "OperationOutcome", "issue": [issue]}
    if code:
        result["code"] = str(code)
    return result


def fhir_error(code, message, status, *, issue="invalid", param=None):
    return DomainError(code, message, status, outcome(issue, message, code=code, param=param))


def dependency_error(exc):
    if isinstance(exc, DomainError) and str(exc.code).startswith("FHIR_"):
        return exc
    return fhir_error("FHIR_DEPENDENCY_UNAVAILABLE", "领域门面或策略服务暂不可用", 503, issue="transient")


def _header(request, name, default=""):
    if request is None:
        return default
    if isinstance(request, dict):
        return str(request.get(name) or request.get(name.lower()) or
                   request.get("HTTP_" + name.upper().replace("-", "_")) or default)
    meta = getattr(request, "META", None)
    if isinstance(meta, dict):
        value = meta.get("HTTP_" + name.upper().replace("-", "_"))
        if value:
            return str(value)
    headers = getattr(request, "headers", None)
    if headers is not None:
        try:
            value = headers.get(name)
            if value:
                return str(value)
        except Exception:
            pass
    return default


def _actor_from_value(value):
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    if hasattr(value, "pk") or hasattr(value, "id"):
        return {
            "id": str(getattr(value, "pk", None) or getattr(value, "id", None)),
            "username": str(getattr(value, "username", "") or getattr(value, "display_name", "") or ""),
            "role": str(getattr(value, "role", "") or ""),
            "is_active": bool(getattr(value, "is_active", True)),
            "license_no": str(getattr(value, "license_no", "") or ""),
        }
    if isinstance(value, str):
        try:
            dto = kernel.authenticate(token=value)
            return {"id": dto.user_id, "username": dto.username, "role": dto.role, "is_active": True}
        except DomainError as exc:
            raise fhir_error("FHIR_NOT_AUTHENTICATED", "认证凭证无效或已过期", 401, issue="login") from exc
    return None


def _parse_scopes(raw):
    if raw in (None, ""):
        return []
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("["):
            try:
                value = json.loads(text)
                if isinstance(value, list):
                    return [str(x).strip() for x in value if str(x).strip()]
            except Exception:
                pass
        return [part.strip() for part in text.replace(",", " ").split() if part.strip()]
    if isinstance(raw, (list, tuple, set)):
        return [str(x).strip() for x in raw if str(x).strip()]
    return [str(raw).strip()]


def _is_valid_scope_syntax(scope):
    text = str(scope or "").strip()
    if not text or len(text) > 160 or any(ch in text for ch in ";<>\"'\\"):
        return False
    if text in ("*", "*.*", "*/*", "*/*.*"):
        return True
    if text in ("read", "write", "read write"):
        return False
    if text.startswith(("patient/", "user/", "system/")):
        rest = text.split("/", 1)[1]
    else:
        rest = text
    if "." not in rest:
        return rest in ("*", "read", "write")
    resource, action = rest.rsplit(".", 1)
    if not resource or action not in ("read", "write", "*"):
        return False
    return resource in ("*",) or canonical_type(resource) != ""


def scope_allows(scopes, resource_type, action):
    rtype = canonical_type(resource_type) or str(resource_type or "")
    act = "write" if str(action).upper() in ("WRITE", "CREATE", "UPDATE", "DELETE") else "read"
    for scope in scopes or []:
        text = str(scope).strip()
        if not text:
            continue
        if text in ("*", "*.*", "*/*", "*/*.*"):
            return True
        rest = text.split("/", 1)[1] if text.startswith(("patient/", "user/", "system/")) else text
        if "." in rest:
            resource, allow_act = rest.rsplit(".", 1)
        else:
            resource, allow_act = rest, "*"
        if allow_act not in ("*", act):
            continue
        if resource in ("*",):
            return True
        if canonical_type(resource) == rtype:
            return True
    return False


def _validate_scopes(scopes):
    if not scopes:
        raise fhir_error("FHIR_SCOPE_INVALID", "缺少有效 SMART scope", 403, issue="forbidden")
    for scope in scopes:
        if not _is_valid_scope_syntax(scope):
            raise fhir_error("FHIR_SCOPE_INVALID", "SMART scope 语法非法", 403, issue="forbidden")
    return scopes


def _scope_subset(requested, allowed):
    if not allowed:
        return False
    for scope in requested:
        if isinstance(scope, str) and scope.strip() in {str(x).strip() for x in allowed}:
            continue
        # 允许更窄的 resource 级请求，但不得超出允许的资源/动作类
        if not any(scope_narrower(scope, base) for base in allowed):
            return False
    return True


def scope_narrower(narrow, base):
    if str(narrow).strip() == str(base).strip():
        return True
    def parse(text):
        rest = str(text).split("/", 1)[1] if str(text).startswith(("patient/", "user/", "system/")) else str(text)
        if "." in rest:
            return rest.rsplit(".", 1)
        return rest, "*"
    nr, na = parse(narrow)
    br, ba = parse(base)
    if br not in ("*", nr):
        return False
    if ba != "*" and ba != na:
        return False
    if nr == "*" and ba != "*":
        return False
    return True


def _from_client_model(row):
    return {
        "id": str(row.pk), "client_id": row.client_id, "tenant_id": row.tenant_id,
        "auth_mode": row.auth_mode, "cert_fingerprint": row.cert_fingerprint,
        "smart_scopes": list(row.smart_scopes or []), "enabled": bool(row.enabled),
        "purpose_default": row.purpose_default or "CLINICAL",
        "display_name": row.display_name,
    }


def resolve_client(client_id=None, cert_fingerprint=None, *, allow_missing_cert=False):
    from ..models import FHIRClient

    row = None
    if client_id:
        row = FHIRClient.objects.filter(client_id=str(client_id)).first()
        if row is None:
            raise fhir_error("FHIR_NOT_AUTHENTICATED", "FHIR 客户端未注册", 401, issue="login")
    elif cert_fingerprint:
        row = FHIRClient.objects.filter(cert_fingerprint=str(cert_fingerprint)).first()
        if row is None:
            raise fhir_error("FHIR_NOT_AUTHENTICATED", "证书指纹未绑定客户端", 401, issue="login")
    if row is None:
        return None
    if not row.enabled:
        raise fhir_error("FHIR_NOT_AUTHENTICATED", "FHIR 客户端已禁用", 401, issue="login")
    if row.auth_mode == "MTLS":
        if not cert_fingerprint:
            if not allow_missing_cert:
                raise fhir_error("FHIR_NOT_AUTHENTICATED", "缺少 mTLS 证书指纹", 401, issue="login")
        elif not hmac.compare_digest(str(row.cert_fingerprint or ""), str(cert_fingerprint)):
            raise fhir_error("FHIR_NOT_AUTHENTICATED", "mTLS 证书指纹不匹配", 401, issue="login")
    return row


def resolve_scope(scope=None, *, actor=None, request=None, tenant_id=None, purpose=None,
                  client=None, client_id=None, cert_fingerprint=None, smart_scopes=None,
                  subject=None, allow_missing_cert=False):
    if isinstance(scope, dict) and scope.get("_resolved"):
        return scope
    if isinstance(scope, dict):
        actor = actor if actor is not None else scope.get("actor")
        request = request if request is not None else scope.get("request")
        tenant_id = tenant_id or scope.get("tenant_id") or scope.get("tenant")
        purpose = purpose if purpose is not None else (
            scope.get("purpose") or scope.get("purpose_of_use")
        )
        client = client if client is not None else scope.get("client")
        client_id = client_id or scope.get("client_id")
        cert_fingerprint = cert_fingerprint or scope.get("cert_fingerprint") or scope.get("fingerprint")
        smart_scopes = smart_scopes if smart_scopes is not None else (
            scope.get("smart_scopes") if "smart_scopes" in scope else scope.get("scopes")
        )
        subject = subject or scope.get("subject") or scope.get("principal_subject")

    resolved_actor = _actor_from_value(actor or (scope if isinstance(scope, dict) and scope.get("id") else None))
    if resolved_actor is None and request is not None:
        header = _header(request, "Authorization")
        parts = header.split()
        if len(parts) == 2 and parts[0].lower() == "bearer":
            try:
                dto = kernel.authenticate(token=parts[1])
                resolved_actor = {"id": dto.user_id, "username": dto.username,
                                  "role": dto.role, "is_active": True}
            except DomainError as exc:
                raise fhir_error("FHIR_NOT_AUTHENTICATED", "访问令牌无效或已过期", 401, issue="login") from exc
        elif header:
            raise fhir_error("FHIR_NOT_AUTHENTICATED", "Authorization 头格式非法", 401, issue="login")
        client_id = client_id or _header(request, "X-Client-Id")
        cert_fingerprint = cert_fingerprint or _header(request, "X-Client-Cert-Fingerprint") or _header(
            request, "X-SSL-Client-Fingerprint"
        )
        header_scopes = _header(request, "X-Smart-Scopes") or _header(request, "X-OAuth-Scope")
        if smart_scopes in (None, "") and header_scopes:
            smart_scopes = header_scopes
        requested_tenant = _header(request, "X-Tenant-Id")
        if tenant_id in (None, "") and requested_tenant:
            tenant_id = requested_tenant
        requested_purpose = _header(request, "X-Purpose")
        if purpose in (None, "") and requested_purpose:
            purpose = requested_purpose
        if subject in (None, "") and _header(request, "X-Subject"):
            subject = _header(request, "X-Subject")

    if isinstance(client, str):
        client_id = client_id or client
        client = None
    if isinstance(client, dict) and "client_id" in client and "auth_mode" in client:
        client_obj = client
    else:
        client_obj = _from_client_model(resolve_client(
            client_id, cert_fingerprint, allow_missing_cert=allow_missing_cert or resolved_actor is not None,
        )) if (client_id or cert_fingerprint) else None
        if client is not None and client_obj is None:
            client_obj = _from_client_model(client)
        elif client is not None:
            client_obj = _from_client_model(client)

    if resolved_actor is None and client_obj is None:
        raise fhir_error("FHIR_NOT_AUTHENTICATED", "缺少有效认证凭证", 401, issue="login")

    if client_obj is not None and client_obj.get("tenant_id") and tenant_id and \
            str(tenant_id) != str(client_obj["tenant_id"]):
        raise fhir_error("FHIR_SCOPE_INVALID", "租户与客户端绑定不符", 403, issue="forbidden")
    if client_obj is not None and client_obj.get("smart_scopes") and smart_scopes not in (None, "", []):
        requested = _parse_scopes(smart_scopes)
        _validate_scopes(requested)
        if not _scope_subset(requested, client_obj["smart_scopes"]):
            raise fhir_error("FHIR_SCOPE_INVALID", "请求 scope 超出客户端授权上限", 403, issue="forbidden")
        scopes = requested
    elif client_obj is not None and client_obj.get("smart_scopes"):
        scopes = _parse_scopes(client_obj["smart_scopes"])
    elif smart_scopes not in (None, "", []):
        scopes = _parse_scopes(smart_scopes)
    elif resolved_actor is not None:
        role = str(resolved_actor.get("role") or "")
        scopes = []
        if "read" in role or role in {
            "sys_admin", "sec_auditor", "outpatient_doc", "inpatient_doc", "nurse",
            "pharmacist", "technician", "ops_director",
        }:
            scopes.append("user/*.read")
        if role in {"sys_admin", "outpatient_doc", "inpatient_doc", "nurse",
                    "pharmacist", "technician"}:
            scopes.append("user/*.write")
        if not scopes:
            scopes = ["user/MedicationRequest.read"]
    else:
        scopes = []
    _validate_scopes(scopes)

    tenant = str(tenant_id or (client_obj or {}).get("tenant_id") or "default")
    default_purpose = (client_obj or {}).get("purpose_default") or "CLINICAL"
    final_purpose = str(purpose or default_purpose or "").strip().upper()
    if final_purpose not in ALLOWED_PURPOSES:
        raise fhir_error("FHIR_SCOPE_INVALID", "用途缺失或不允许", 403, issue="forbidden")
    if client_obj is not None and str(purpose or "").strip() and \
            str(purpose).strip().upper() != final_purpose:
        raise fhir_error("FHIR_SCOPE_INVALID", "用途非法", 403, issue="forbidden")
    if resolved_actor is not None:
        needed = "fhir.write.mapped" if False else "fhir.read"
        perms = _actor_permissions(resolved_actor)
        if not ({"fhir.read", "fhir.search", "fhir.everything", "fhir.write.mapped"} & perms):
            raise fhir_error("FHIR_SCOPE_INVALID", "主体缺少 FHIR 权限点", 403, issue="forbidden")
    principal_subject = str(
        subject or actor_id(resolved_actor) if resolved_actor is not None
        else subject or f"client:{client_obj['client_id']}"
    )
    return {
        "_resolved": True, "actor": resolved_actor,
        "client": (client_obj or {}).get("client_id"), "client_id": (client_obj or {}).get("client_id"),
        "client_pk": (client_obj or {}).get("id"), "tenant": tenant, "tenant_id": tenant,
        "subject": principal_subject, "purpose": final_purpose,
        "smart_scopes": list(scopes), "scopes": list(scopes),
        "mtls": bool((client_obj or {}).get("auth_mode") == "MTLS"),
        "policy_version": None,
    }


def _actor_permissions(actor):
    try:
        config = kernel.get_workstation_config(str(actor.get("role") or ""))
        return set(config.get("permissions") or [])
    except Exception:
        return set()


def require_permission_scope(scope, permission):
    actor = scope.get("actor")
    if actor is None:
        # mTLS/OAuth 客户端主体：证书本身已完成认证，按服务主体最小权限继续
        return True
    try:
        kernel.require_permission(actor, permission)
    except DomainError:
        return False
    return True


def _cursor_secret():
    return str(getattr(settings, "FHIR_PAGE_TOKEN_SECRET", "") or settings.SECRET_KEY)


def encode_page_token(payload):
    data = dict(payload)
    expires = now_utc() + timedelta(minutes=int(getattr(settings, "FHIR_PAGE_TOKEN_TTL_MINUTES", 15) or 15))
    data["exp"] = int(expires.timestamp())
    raw = canonical_json(data).encode("utf-8")
    body = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(_cursor_secret().encode("utf-8"), body.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"


def decode_page_token(token, expected):
    text = str(token or "").strip()
    if not text or "." not in text:
        raise fhir_error("FHIR_PAGE_TOKEN_INVALID", "分页令牌格式非法", 400, issue="invalid")
    body, sig = text.rsplit(".", 1)
    expected_sig = hmac.new(
        _cursor_secret().encode("utf-8"), body.encode("ascii"), hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(sig, expected_sig):
        raise fhir_error("FHIR_PAGE_TOKEN_INVALID", "分页令牌签名不匹配", 400, issue="invalid")
    try:
        padded = body + "=" * (-len(body) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except Exception as exc:
        raise fhir_error("FHIR_PAGE_TOKEN_INVALID", "分页令牌损坏", 400, issue="invalid") from exc
    if not isinstance(payload, dict) or int(payload.get("exp") or 0) < int(now_utc().timestamp()):
        raise fhir_error("FHIR_PAGE_TOKEN_INVALID", "分页令牌已过期", 400, issue="invalid")
    for key in ("subject", "tenant", "query_digest", "policy_version"):
        if str(payload.get(key) or "") != str(expected.get(key) or ""):
            raise fhir_error("FHIR_PAGE_TOKEN_INVALID", "分页令牌绑定信息不匹配", 400, issue="invalid")
    return payload


def log_anonymous_denied(resource_type, operation, reason_code, client_id=None, query_digest=None):
    from ..models import FHIRClient, FHIROperationLog
    try:
        client_row = FHIRClient.objects.filter(client_id=str(client_id)).first() if client_id else None
        qd = query_digest if query_digest and len(str(query_digest)) == 64 else hashlib.sha256(
            f"{resource_type}|{operation}|{reason_code}".encode("utf-8")
        ).hexdigest()
        FHIROperationLog.objects.create(
            request_id=hashlib.sha256(f"{time.time_ns()}|{resource_type}|{operation}".encode()).hexdigest(),
            client=client_row, tenant_id=str((client_row.tenant_id if client_row else "default"))[:64],
            principal_subject=str(client_id or "anonymous")[:128], resource_type=str(resource_type or "")[:64],
            operation=operation, query_digest=qd, purpose="CLINICAL", decision="DENY",
            reason_codes=[str(reason_code or "FHIR_SCOPE_INVALID")], object_refs_digest=qd,
            page_no=0, latency_ms=0, occurred_at=now_utc(),
        )
    except Exception:
        pass
