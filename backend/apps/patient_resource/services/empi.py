import base64
import hashlib
import hmac
import re
from datetime import date
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.db.models import Q

from apps.kernel import facade as kernel

from ..models import EmpiMergeRequest, Encounter, Patient, PatientAlias, PatientIdentifier
from ..models.identity import ACTIVE_ENCOUNTERS, IDENTIFIER_TYPES
from .common import (
    STAFF_ADMIN, STAFF_CLINICAL, STAFF_REGISTRATION, assert_department, change, command, create_locked, db_now,
    digest, error, expect, lock_many, make_context, public, row, same_id, text_value, uuid_value,
)
from .identity_tokens import verify_identity_token


def _empi_secret():
    configured = settings.PATIENT_EMPI_PEPPER
    if len(configured) >= 32:
        return configured.encode()
    if settings.DAWN_DEMO_MODE and not configured:
        return hmac.digest(settings.SECRET_KEY.encode(), b"demo/empi/index", "sha256")
    error("EMPI_KEYS_UNAVAILABLE_503", "身份索引密钥未配置")


def _encryption():
    configured = settings.PATIENT_EMPI_ENCRYPTION_KEY
    if not configured and settings.DAWN_DEMO_MODE:
        configured = base64.urlsafe_b64encode(hmac.digest(settings.SECRET_KEY.encode(), b"demo/empi/value", "sha256"))
    try:
        return Fernet(configured)
    except (ValueError, TypeError, InvalidToken):
        error("EMPI_KEYS_UNAVAILABLE_503", "身份加密密钥未配置")


def _cn_id_valid(value):
    if not re.fullmatch(r"[0-9]{17}[0-9X]", value):
        return False
    try:
        date(int(value[6:10]), int(value[10:12]), int(value[12:14]))
    except ValueError:
        return False
    weights = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
    return "10X98765432"[sum(int(n) * w for n, w in zip(value, weights)) % 11] == value[-1]


def normalize_identifier(id_type, value, issuer=""):
    if not all(isinstance(item, str) for item in (id_type, value, issuer)) or len(value) > 128:
        error("EMPI_INVALID_IDENTIFIER_422", "标识格式无效")
    id_type, issuer = kernel.registry.vocabularies.normalize_id_type(id_type), issuer.upper().strip()
    cleaned = re.sub(r"[\s-]+", "", value.upper())
    if id_type == "CN_ID" or (id_type == "NATIONAL_ID" and issuer in {"", "CN"}):
        id_type, issuer = "NATIONAL_ID", "CN"
        if not _cn_id_valid(cleaned):
            error("EMPI_INVALID_IDENTIFIER_422", "标识校验失败")
    elif id_type == "PHONE":
        cleaned = cleaned.replace("(", "").replace(")", "")
        if cleaned.startswith("00"):
            cleaned = "+" + cleaned[2:]
        if re.fullmatch(r"1[3-9][0-9]{9}", cleaned) and issuer in {"", "CN"}:
            cleaned = "+86" + cleaned
        issuer = ""
        if not re.fullmatch(r"\+[1-9][0-9]{6,14}", cleaned):
            error("EMPI_INVALID_IDENTIFIER_422", "手机号需要国际区号")
    elif id_type not in IDENTIFIER_TYPES or not re.fullmatch(r"[A-Z0-9]{2,32}", cleaned):
        error("EMPI_INVALID_IDENTIFIER_422", "标识格式无效")
    if (issuer and not re.fullmatch(r"[A-Z0-9]{2,24}", issuer)) or (
        id_type in {"PASSPORT", "NATIONAL_ID"} and not issuer
    ):
        error("EMPI_INVALID_IDENTIFIER_422", "缺少有效签发方")
    issuer = {"HK_ID": "HK", "MO_ID": "MO", "TW_ID": "TW"}.get(id_type, issuer)
    return id_type, issuer, cleaned


def identifier_hash(id_type, issuer, normalized):
    return hmac.digest(_empi_secret(), f"{id_type}|{issuer}|{normalized}".encode(), "sha256")


def _identifiers(identifiers):
    if not isinstance(identifiers, list) or not 1 <= len(identifiers) <= 10:
        error("EMPI_INVALID_IDENTIFIER_422", "需要有效标识列表")
    normalized = []
    for item in identifiers:
        if not isinstance(item, dict):
            error("EMPI_INVALID_IDENTIFIER_422", "标识格式无效")
        normalized.append(normalize_identifier(
            item.get("id_type") or item.get("type"), item.get("value"), item.get("issuer", ""),
        ))
    if len({(kind, issuer) for kind, issuer, _ in normalized}) != len(normalized):
        error("EMPI_INVALID_IDENTIFIER_422", "同批标识重复")
    return normalized


def patient_dto(patient):
    return public(patient, "patient_id", "mrn", "name", "birth_date", "sex", "status", "version")


def canonical_patient(patient):
    alias = PatientAlias.objects.filter(alias_mrn=patient.mrn).select_related("canonical_patient").first()
    if patient.status == "ACTIVE":
        if alias:
            error("EMPI_ALIAS_BROKEN_409")
        return patient
    if (not alias or alias.canonical_patient_id == patient.pk or alias.canonical_patient.status != "ACTIVE"
            or PatientAlias.objects.filter(alias_mrn=alias.canonical_patient.mrn).exists()):
        error("EMPI_ALIAS_BROKEN_409")
    return alias.canonical_patient


def assert_self_patient(ctx, patient):
    identity = ctx.identity
    if identity and (identity.patient_id == patient.pk or any(
        bytes(value).hex() in identity.identifier_hashes for value in PatientIdentifier.objects.filter(
            patient=patient, status="ACTIVE",
        ).values_list("normalized_hash", flat=True)
    )):
        return
    error("FORBIDDEN_403", "身份凭证与患者不匹配")


def patient_scope(ctx, patient):
    if ctx.identity:
        assert_self_patient(ctx, patient)
        return
    if ctx.system:
        return
    staff = ctx.staff
    role, department = staff["role"], staff["department_code"]
    if role in STAFF_ADMIN or role in {"front_desk", "sec_auditor"}:
        return
    if role not in STAFF_REGISTRATION | STAFF_CLINICAL:
        error("FORBIDDEN_403")
    assert_department(ctx, department, STAFF_REGISTRATION | STAFF_CLINICAL)
    encounters = Encounter.objects.filter(patient=patient, department_code=department)
    if role in {"outpatient_doc", "inpatient_doc"}:
        encounters = encounters.filter(attending_id=ctx.actor_id)
    if encounters.exists() or (role == "front_desk" and patient.department_code in ("", department)):
        return
    error("FORBIDDEN_403", "不在患者访问范围内")


def check_patient_access_scope(actor, patient_id, encounter_id=None):
    ctx = make_context(actor)
    patient = row(Patient, patient_id)
    if encounter_id:
        encounter = row(Encounter, encounter_id, patient_id=patient.pk)
        assert_department(
            ctx, encounter.department_code, STAFF_ADMIN | STAFF_REGISTRATION | STAFF_CLINICAL,
            global_roles=("sys_admin", "ops_director", "front_desk"),
        ) if not ctx.identity else (
            assert_self_patient(ctx, patient)
        )
        if ctx.staff and ctx.role in {"outpatient_doc", "inpatient_doc"} and not same_id(encounter.attending_id, ctx.actor_id):
            error("FORBIDDEN_403")
    else:
        patient_scope(ctx, patient)
    return True


def get_patient(patient_id, *, actor):
    ctx = make_context(actor)
    patient = canonical_patient(row(Patient, patient_id))
    patient_scope(ctx, patient)
    return patient_dto(patient)


def find_patients_by_mrn(mrn, *, actor):
    ctx = make_context(actor)
    patient = Patient.objects.filter(mrn=text_value(mrn, max_length=40)).first()
    if patient is None:
        return []
    patient = canonical_patient(patient)
    patient_scope(ctx, patient)
    return [patient_dto(patient)]


def resolve_identifier(id_type="MRN", value="", issuer="", *, actor):
    if id_type.upper() == "MRN":
        matches = find_patients_by_mrn(value, actor=actor)
        if matches:
            return matches[0]
    else:
        kind, country, normalized = normalize_identifier(id_type, value, issuer)
        match = PatientIdentifier.objects.filter(id_type=kind, issuer=country, status="ACTIVE",
                                                normalized_hash=identifier_hash(kind, country, normalized)).first()
        if match:
            return get_patient(match.patient_id, actor=actor)
    error("EMPI_NOT_FOUND_404", "未找到标识")


@command
def _match_or_register(ctx, identifiers, name, birth_date, sex="", channel="STAFF", department_code=""):
    normalized = _identifiers(identifiers)
    name = " ".join(text_value(name, max_length=120).split())
    sex = text_value(sex, max_length=20, required=False)
    birth_date = date.fromisoformat(birth_date) if isinstance(birth_date, str) else birth_date
    if not isinstance(birth_date, date) or birth_date > db_now().date():
        error("EMPI_INVALID_DEMOGRAPHICS_422", "出生日期无效")
    hashes = [(kind, issuer, identifier_hash(kind, issuer, value)) for kind, issuer, value in normalized]
    if channel == "SELF_SERVICE":
        if not ctx.identity or not {value.hex() for _, _, value in hashes} <= ctx.identity.identifier_hashes:
            error("EMPI_IDENTITY_UNVERIFIED_403", "需要覆盖全部标识的已验证身份凭证")
        if not hmac.compare_digest(digest([name, birth_date, sex], purpose="identity-profile"), ctx.identity.profile_hash):
            error("EMPI_IDENTITY_UNVERIFIED_403", "档案与身份凭证不匹配")
        department_code = ""
    elif channel == "STAFF":
        department_code = department_code or (ctx.staff or {}).get("department_code") or ""
        assert_department(
            ctx, department_code, STAFF_REGISTRATION,
            global_roles=("sys_admin", "ops_director", "front_desk"),
        )
        if department_code:
            from .common import validate_department
            validate_department(department_code)
    else:
        error("INVALID_REQUEST_422")
    lookup = Q()
    for kind, issuer, value_hash in hashes:
        lookup |= Q(id_type=kind, issuer=issuer, normalized_hash=value_hash)
    ids = set(PatientIdentifier.objects.filter(lookup, status="ACTIVE").values_list("patient_id", flat=True))
    if len(ids) > 1:
        error("EMPI_MERGE_REQUIRED_409", "标识匹配到不同患者，需要人工复核")
    if ids:
        patient = canonical_patient(lock_many(Patient, ids)[0])
        if ctx.staff and ctx.role != "front_desk":
            patient_scope(ctx, patient)
        if (ctx.identity and ctx.identity.patient_id and ctx.identity.patient_id != patient.pk):
            error("EMPI_IDENTITY_UNVERIFIED_403")
        if patient.name.casefold() != name.casefold() or patient.birth_date != birth_date:
            error("EMPI_DEMOGRAPHIC_CONFLICT_409", "人口学信息冲突，需要人工核对")
        ctx.set_before({"patient_id": patient.pk, "status": patient.status,
                        "department_code": patient.department_code, "version": patient.version})
        ctx.set_after({"patient_id": patient.pk, "status": patient.status, "match": "matched",
                       "department_code": patient.department_code, "version": patient.version})
        return patient_dto(patient) | {"match": "matched"}
    if ctx.identity and ctx.identity.patient_id:
        error("EMPI_IDENTITY_UNVERIFIED_403")
    ctx.set_before({"patient_count": Patient.objects.count()})
    patient = create_locked(Patient, mrn=uuid4().hex.upper(), name=name, birth_date=birth_date,
                            sex=sex, department_code=department_code)
    encrypt = _encryption()
    PatientIdentifier.objects.bulk_create([
        PatientIdentifier(patient=patient, id_type=kind, issuer=issuer, normalized_hash=value_hash,
                          value_enc=encrypt.encrypt(normalized[index][2].encode()))
        for index, (kind, issuer, value_hash) in enumerate(hashes)
    ])
    ctx.emit("patient", patient.pk, "PatientRegistered", patient_id=patient.pk)
    ctx.set_after({"patient_id": patient.pk, "status": patient.status, "match": "created",
                   "department_code": patient.department_code, "version": patient.version})
    return patient_dto(patient) | {"match": "created"}


def match_or_register_patient(identifiers, name, birth_date, sex="", *, channel="STAFF", actor=None,
                              identity_token=None, device_fingerprint="", department_code="", idempotency_key=""):
    if identity_token and actor is None:
        channel = "SELF_SERVICE"
    if channel == "SELF_SERVICE":
        if identity_token:
            actor = verify_identity_token(identity_token, device_fingerprint)
        elif not hasattr(actor, "identifier_hashes"):
            error("EMPI_IDENTITY_UNVERIFIED_403", "自助建档需要已验证身份凭证")
    return _match_or_register(identifiers, name, birth_date, sex, channel, department_code,
                              actor=actor, idempotency_key=idempotency_key)


def register_patient(identifiers, name, birth_date, sex="", *, channel="STAFF", actor=None,
                     identity_token=None, device_fingerprint="", department_code="", idempotency_key=""):
    return match_or_register_patient(
        identifiers, name, birth_date, sex, channel=channel, actor=actor,
        identity_token=identity_token, device_fingerprint=device_fingerprint,
        department_code=department_code, idempotency_key=idempotency_key,
    )


def match_patient(identifiers, name, birth_date, sex="", *, channel="STAFF", actor=None,
                  identity_token=None, device_fingerprint="", department_code="", idempotency_key=""):
    return match_or_register_patient(
        identifiers, name, birth_date, sex, channel=channel, actor=actor,
        identity_token=identity_token, device_fingerprint=device_fingerprint,
        department_code=department_code, idempotency_key=idempotency_key,
    )


def _merge_role(ctx, expected_role):
    configured = getattr(settings, f"PATIENT_{expected_role.upper()}S", ())
    if not ctx.staff or not (ctx.role == expected_role or str(ctx.actor_id) in configured):
        error("FORBIDDEN_403", "缺少独立主索引管理授权")


@command
def request_merge(ctx, source_patient_id, target_patient_id, reason, evidence=None):
    _merge_role(ctx, "medical_records_admin")
    if source_patient_id == target_patient_id:
        error("EMPI_MERGE_SELF_422")
    patients = lock_many(Patient, [source_patient_id, target_patient_id])
    if any(patient.status != "ACTIVE" for patient in patients):
        error("EMPI_MERGE_CONFLICT_409")
    ctx.set_before({"merge_request": None, "source_status": "ACTIVE", "target_status": "ACTIVE"})
    ctx.set_reason(reason, "MERGE_REQUESTED")
    obj = EmpiMergeRequest.objects.create(
        source_id=source_patient_id, target_id=target_patient_id, requester_id=ctx.actor_id,
        reason=text_value(reason), evidence_json=evidence if isinstance(evidence, dict) else {},
    )
    ctx.emit("patient", obj.target_id, "PatientMergeRequested", merge_request_id=obj.pk)
    ctx.set_after({"merge_request_id": obj.pk, "status": obj.status, "version": obj.version,
                   "source_patient_id": source_patient_id, "target_patient_id": target_patient_id})
    return public(obj, "merge_request_id", "status", "version")


@command
def approve_merge(ctx, merge_request_id, password, expected_version=None):
    request = row(EmpiMergeRequest, merge_request_id)
    if request.requester_id == ctx.actor_id:
        error("EMPI_DUAL_REVIEW_REQUIRED_403")
    _merge_role(ctx, "mpi_reviewer")
    if not kernel.verify_staff_password(ctx.actor_id, text_value(password, max_length=1024)):
        error("EMPI_DUAL_REVIEW_REQUIRED_403", "需要独立重认证")
    patients = {obj.pk: obj for obj in lock_many(Patient, [request.source_id, request.target_id])}
    request.refresh_from_db()
    expect(request, expected_version, "EMPI_MERGE_STALE_409")
    source, target = patients[request.source_id], patients[request.target_id]
    if (request.status != "REQUESTED" or source.status != "ACTIVE" or target.status != "ACTIVE"
            or PatientAlias.objects.filter(canonical_patient=source).exists()
            or Encounter.objects.filter(patient=source, status__in=ACTIVE_ENCOUNTERS).exists()):
        error("EMPI_MERGE_STALE_409")
    ctx.set_before({
        "merge_request_id": request.pk, "request_status": request.status, "version": request.version,
        "source_patient_id": source.pk, "source_status": source.status, "source_version": source.version,
        "target_patient_id": target.pk, "target_status": target.status, "target_version": target.version,
    })
    ctx.set_reason("", "MERGE_APPROVED")
    domains = set(PatientIdentifier.objects.filter(patient=target, status="ACTIVE").values_list("id_type", "issuer"))
    source_index = PatientIdentifier.objects.filter(patient=source, status="ACTIVE")
    if domains.intersection(source_index.values_list("id_type", "issuer")):
        error("EMPI_MERGE_CONFLICT_409", "双方同一标识域存在冲突")
    for identifier in source_index:
        change(identifier, patient_id=target.pk)
    PatientAlias.objects.create(alias_mrn=source.mrn, canonical_patient=target, merge=request, merged_at=db_now())
    change(source, status="MERGED_REDIRECT")
    change(request, status="APPLIED", reviewer_id=ctx.actor_id)
    ctx.emit("patient", target.pk, "PatientMerged", source_patient_id=source.pk, canonical_patient_id=target.pk,
             merge_request_id=request.pk)
    ctx.set_after({
        "merge_request_id": request.pk, "request_status": request.status, "version": request.version,
        "source_patient_id": source.pk, "source_status": source.status, "source_version": source.version,
        "target_patient_id": target.pk, "target_status": target.status, "target_version": target.version,
        "reviewer_id": ctx.actor_id,
    })
    return public(request, "merge_request_id", "status", "version", canonical_patient_id=target.pk)
