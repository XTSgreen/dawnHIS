"""模块 04 公共基础：幂等命令、脱敏审计/事件、锁与时间工具。"""

from __future__ import annotations

import hashlib
import hmac
import inspect
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from datetime import timezone as dt_timezone
from decimal import Decimal
from functools import wraps
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.serializers.json import DjangoJSONEncoder
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.utils import timezone

from apps.kernel import facade as kernel
from apps.patient_resource import facade as pr
from dawn_his.exceptions import DomainError

STAFF_PHYSICIANS = {"outpatient_doc", "inpatient_doc"}
STAFF_CLINICAL = {"outpatient_doc", "inpatient_doc", "nurse"}
STAFF_ADMIN = {"sys_admin", "ops_director", "sec_auditor"}
CONSULT_SCOPE_DEFAULT = ["CONSULT_NOTE", "READ_NOTE"]
_REASON_CODE_RE = re.compile(r"^[A-Z0-9_]{1,64}$")

_FREE_TEXT_KEYS = frozenset({
    "content", "content_json", "content_text", "reason", "reason_text", "decision_reason",
    "review_reason", "summary", "note_text", "conclusion", "response_comment", "comment",
    "diagnosis", "diagnosis_text", "name", "patient_name", "birth_date", "sex", "mrn",
    "evidence", "evidence_json", "evidence_refs", "password", "reauth_password",
    "auth_password", "authority", "reference_no", "free_text", "detail_text",
})
_TOKEN_SUFFIXES = ("_text", "_password", "_token", "_token_hash")


def error(code: str, message: str = "请求不符合当前业务状态", status: int | None = None,
          detail=None):
    if status is None:
        suffix = code.rsplit("_", 1)[-1]
        status = int(suffix) if suffix.isdigit() else 409
    raise DomainError(code, message, status, detail)


def jsonable_value(value):
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, dict):
        return {str(key): jsonable_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [jsonable_value(item) for item in value]
    return str(value)


def canonical_json(value) -> str:
    return json.dumps(
        jsonable_value(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False, default=str,
    )


def jsonable(value):
    return json.loads(json.dumps(value, cls=DjangoJSONEncoder, sort_keys=True, allow_nan=False))


def digest(value, *, purpose: str = "emr") -> str:
    material = canonical_json(value).encode("utf-8")
    return hmac.new(settings.SECRET_KEY.encode(), purpose.encode() + b"\0" + material,
                    hashlib.sha256).hexdigest()


def sha256_hex(value) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def sha256_bytes(value) -> bytes:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).digest()


def db_now():
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT clock_timestamp()")
            return cursor.fetchone()[0]
    return timezone.now()


def utc_iso(value: datetime) -> str:
    if timezone.is_naive(value):
        value = timezone.make_aware(value, timezone.get_current_timezone())
    return value.astimezone(dt_timezone.utc).isoformat()


def uuid_value(value):
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (TypeError, ValueError, AttributeError):
        error("INVALID_REQUEST_422", "标识格式无效")


def same_id(a, b) -> bool:
    return a is not None and b is not None and str(a) == str(b)


def text_value(value, *, max_length: int = 500, required: bool = True, field: str = "文本"):
    if not isinstance(value, str) or len(value) > max_length or (required and not value.strip()):
        error("INVALID_REQUEST_422", f"{field}字段无效")
    return value.strip()


def aware_datetime(value, field: str = "时间"):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            value = None
    if not isinstance(value, datetime) or timezone.is_naive(value):
        error("INVALID_REQUEST_422", f"{field}需要带时区的时间")
    return value


def row(model, pk, **filters):
    obj = model.objects.filter(pk=uuid_value(pk), **filters).first()
    if obj is None:
        error("NOT_FOUND_404", "资源不存在", 404)
    return obj


def lock_one(model, pk):
    return kernel.lock_rows(model, [uuid_value(pk)])[0]


def lock_many(model, ids, *, require_all: bool = True):
    keys = sorted({uuid_value(item) for item in ids}, key=str)
    return kernel.lock_rows(model, keys, require_all=require_all) if keys else []


def expect(obj, expected_version, code: str = "VERSION_STALE_409"):
    if expected_version is None:
        error("IF_MATCH_REQUIRED_428", "既有资源写命令需要 If-Match 强版本", 428)
    if type(expected_version) is not int or expected_version < 0:
        error("INVALID_REQUEST_422", "If-Match 版本格式无效")
    if int(obj.version) != int(expected_version):
        error(code, "资源版本已变化", 409)


def change(obj, *, stale: str = "VERSION_STALE_409", guards=None, **updates):
    version = int(obj.version)
    now = db_now()
    updates.update(version=version + 1, updated_at=now)
    updated = type(obj).objects.filter(pk=obj.pk, version=version, **(guards or {})).update(**updates)
    if updated != 1:
        error(stale, "资源状态已变化", 409)
    for name, value in updates.items():
        setattr(obj, name, value)
    return obj


def staff_snapshot(actor):
    if actor is None:
        error("AUTH_REQUIRED_401", "需要有效员工身份", 401)
    raw_id = actor.get("id") if isinstance(actor, dict) else getattr(actor, "pk", getattr(actor, "id", actor))
    try:
        actor_id = UUID(str(raw_id))
    except (TypeError, ValueError, AttributeError):
        error("AUTH_REQUIRED_401", "需要有效员工身份", 401)
    snapshot = kernel.get_staff_identity_snapshot(actor_id, include_department_code=True)
    if not snapshot or not snapshot.get("is_active"):
        error("AUTH_REQUIRED_401", "需要有效员工身份", 401)
    return snapshot


def is_physician(staff_id) -> bool:
    try:
        return bool(pr.is_physician(staff_id))
    except Exception:
        return False


def encounter_dto(encounter_id):
    try:
        return pr.get_encounter(str(uuid_value(encounter_id)))
    except DomainError:
        error("NOT_FOUND_404", "就诊不存在", 404)


def attending_id_of(encounter_id):
    info = pr.get_attending(str(uuid_value(encounter_id)))
    return info.get("attending_id")


def is_care_team(encounter_id, staff_id) -> bool:
    try:
        return bool(pr.is_in_care_team(str(uuid_value(encounter_id)), staff_id))
    except Exception:
        return False


def assert_encounter_active(encounter_id):
    try:
        return pr.assert_encounter_active(str(uuid_value(encounter_id)))
    except DomainError as exc:
        raise DomainError(exc.code, exc.message, exc.status_code, exc.detail) from exc


def _should_drop(key: str) -> bool:
    lowered = str(key).lower()
    if lowered in {"reason_code", "reason_hash", "snapshot_hash", "query_hash", "definition_hash",
                   "before_hash", "after_hash"}:
        return False
    return lowered in _FREE_TEXT_KEYS or lowered.endswith(_TOKEN_SUFFIXES)


def _clean(value):
    if isinstance(value, dict):
        cleaned = {}
        for key, item in value.items():
            if _should_drop(key):
                continue
            cleaned[str(key)] = _clean(item)
        return cleaned
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_clean(item) for item in value]
    return jsonable_value(value)


def sanitize_payload(payload):
    return _clean(payload if isinstance(payload, dict) else {})


def hash_value(value, *, purpose: str = "audit-snapshot") -> str:
    return digest(sanitize_payload(value), purpose=purpose)


def reason_meta(reason="", reason_code="") -> tuple[str, str]:
    code = "" if reason_code is None else str(reason_code).strip().upper()
    if not _REASON_CODE_RE.fullmatch(code):
        code = "RECORDED" if str(reason or "").strip() else ""
    reason_hash = digest(str(reason or ""), purpose="emr-reason") if str(reason or "").strip() else ""
    return code, reason_hash




def get_active_archive(encounter_id):
    from ..models import MedicalRecordArchive

    return (
        MedicalRecordArchive.objects.filter(
            encounter_id=encounter_id, status__in=("FROZEN", "UNFROZEN_TEMP"),
        ).order_by("-created_at").first()
    )


def _scope_allows(scope, note_id) -> bool:
    if not isinstance(scope, dict) or not scope:
        return True
    if scope.get("scope") in ("ALL", "ENCOUNTER", "*"):
        return True
    note_ids = scope.get("note_ids") or scope.get("notes") or []
    single = scope.get("note_id")
    if single is not None:
        note_ids = list(note_ids) + [single]
    if note_ids:
        return note_id is not None and str(note_id) in {str(item) for item in note_ids}
    return True


def assert_note_writable(encounter_id, note_id=None, *, allow_temp: bool = False):
    from ..models import ArchiveUnfreezeRequest

    archive = get_active_archive(encounter_id)
    if archive is None:
        return None
    if archive.status == "FROZEN":
        error("NOTE_ARCHIVED_423", "病历已归档冻结", 423)
    if not allow_temp:
        error("NOTE_ARCHIVED_423", "病历已归档冻结", 423)
    now = db_now()
    window = (
        ArchiveUnfreezeRequest.objects.filter(
            archive=archive, status__in=("APPROVED", "ACTIVE"),
            expires_at__isnull=False, expires_at__gt=now,
        ).order_by("-created_at").first()
    )
    if window is None or window.approver_id is None or same_id(window.approver_id, window.requester_id):
        error("NOTE_ARCHIVED_423", "临时解冻窗口无效或已过期", 423)
    if not _scope_allows(window.scope_json, note_id):
        error("UNFREEZE_SCOPE_FORBIDDEN_403", "超出临时解冻范围", 403)
    return window
