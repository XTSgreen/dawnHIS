"""收费台待缴费工作队列与跨岗位只读财务聚合。"""

from __future__ import annotations

from django.db.models import Q

from apps.patient_resource import facade as pr
from dawn_his.exceptions import DomainError

from ..models import ChargeItem
from .charge import charge_dto
from .common import assert_encounter_access, assert_patient_access, uuid_value

LIST_ROLES = {"front_desk", "sys_admin", "ops_director", "sec_auditor"}
UNPAID_STATUSES = ("DRAFT", "UNPAID", "PENDING", "POSTED", "PARTIAL")


def _actor_role(actor) -> str:
    if actor is None:
        return ""
    if isinstance(actor, dict):
        return str(actor.get("role") or "")
    return str(getattr(actor, "role", "") or "")


def _status_clause(status):
    tokens = [item.strip().upper() for item in str(status or "").split(",") if item.strip()]
    if not tokens:
        return None
    clause = Q()
    for token in tokens:
        if token in ("DRAFT", "UNPAID", "PENDING"):
            clause |= Q(status__in=("DRAFT", "UNPAID", "PENDING"))
        elif token == "PARTIAL":
            clause |= Q(status__in=("PARTIAL", "DRAFT", "UNPAID", "PENDING"))
        elif token == "UNSETTLED":
            clause |= Q(status__in=UNPAID_STATUSES)
        else:
            clause |= Q(status=token)
    return clause


def _department_encounter_ids(department_code) -> list:
    code = str(department_code or "").strip()
    if not code:
        return []
    try:
        result = pr.list_encounters(department_code=code, limit=200)
    except Exception:
        return []
    return [
        uuid_value(item["encounter_id"]) for item in result.get("items", [])
        if item.get("encounter_id")
    ]


def list_charges(*, encounter_id=None, patient_id=None, actor=None, status=None,
                 department_code=None, limit: int = 50) -> dict:
    qs = ChargeItem.objects.all()
    role = _actor_role(actor)
    if encounter_id:
        enc = uuid_value(encounter_id)
        if actor is not None:
            assert_encounter_access(enc, actor)
        qs = qs.filter(encounter_id=enc)
    elif patient_id:
        pid = uuid_value(patient_id)
        if actor is not None:
            assert_patient_access(pid, actor)
        refs = pr.get_patient_encounter_ref(str(pid)) or {}
        enc_ids = [
            uuid_value(item["encounter_id"]) for item in refs.get("encounters", [])
            if item.get("encounter_id")
        ]
        if actor is not None and role not in LIST_ROLES:
            try:
                allowed = pr.list_encounters(patient_id=pid, actor=actor, limit=200)
                allowed_ids = {
                    uuid_value(item["encounter_id"]) for item in allowed.get("items", [])
                    if item.get("encounter_id")
                }
            except Exception:
                allowed_ids = set()
            enc_ids = [enc for enc in enc_ids if enc in allowed_ids]
        qs = qs.filter(encounter_id__in=enc_ids) if enc_ids else qs.none()
    elif actor is not None and role not in LIST_ROLES:
        raise DomainError("BILL_SCOPE_DENIED", "无权查看全院费用列表", 403)
    if department_code:
        enc_ids = _department_encounter_ids(department_code)
        qs = qs.filter(encounter_id__in=enc_ids) if enc_ids else qs.none()
    clause = _status_clause(status)
    if clause is not None:
        qs = qs.filter(clause)
    try:
        li = max(1, min(int(limit or 50), 500))
    except (TypeError, ValueError):
        li = 50
    rows = list(qs.order_by("-created_at", "-pk")[:li])
    encounter_cache: dict[str, dict] = {}
    display_cache: dict[str, str] = {}
    items = []
    for row in rows:
        dto = charge_dto(row)
        enc_key = str(row.encounter_id)
        if enc_key not in encounter_cache:
            try:
                encounter_cache[enc_key] = pr.get_encounter_ref(enc_key) or {}
            except Exception:
                encounter_cache[enc_key] = {}
        encounter = encounter_cache[enc_key]
        patient_ref = str(encounter.get("patient_id") or "")
        display = ""
        if patient_ref:
            if patient_ref not in display_cache:
                try:
                    display = (pr.get_patient_display(patient_ref) or {}).get("name") or ""
                except Exception:
                    display = ""
                display_cache[patient_ref] = display
            display = display_cache[patient_ref]
        dto.update({
            "patient_id": patient_ref or None,
            "patient_name": display,
            "patient_display": display,
            "department_code": str(encounter.get("department_code") or ""),
            "order_id": str(row.source_id) if row.source_type in ("ORDER", "ORDER_LINE") else None,
            "total_amount": str(row.amount),
        })
        items.append(dto)
    return {
        "count": len(items),
        "items": items,
        "queue": "FRONT_DESK_UNPAID" if not encounter_id and not patient_id else "ENCOUNTER_CHARGES",
    }


def charge_workflow_counts(*, encounter_id=None, patient_id=None) -> dict:
    qs = ChargeItem.objects.filter(status__in=UNPAID_STATUSES)
    if encounter_id not in (None, ""):
        qs = qs.filter(encounter_id=uuid_value(encounter_id))
    elif patient_id not in (None, ""):
        refs = pr.get_patient_encounter_ref(str(uuid_value(patient_id))) or {}
        enc_ids = [
            uuid_value(item["encounter_id"]) for item in refs.get("encounters", [])
            if item.get("encounter_id")
        ]
        qs = qs.filter(encounter_id__in=enc_ids) if enc_ids else qs.none()
    return {"unpaid_charges": qs.count()}
