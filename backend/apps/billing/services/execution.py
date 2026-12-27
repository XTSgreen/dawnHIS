"""医嘱执行确认证据核验：真实医嘱/给药/发药/标本证据与拒收硬阻断。"""

from __future__ import annotations

from django.db import transaction

from apps.diagnostics import facade as diag
from apps.kernel import facade as kernel
from apps.orders_med import facade as orders

from ..models import ExecutionEvidenceCheck
from dawn_his.exceptions import DomainError

from .common import (
    EXEC_ROLES, actor_id, db_now, digest, error, uuid_or_none, uuid_value,
)

MED_TYPES = {"MEDICATION", "MED", "DRUG", "ADMIN", "ADMINISTRATION", "DISPENSE", "INFUSION"}
LAB_TYPES = {"LAB", "LABORATORY", "SPECIMEN", "DIAGNOSTIC", "DIAGNOSTICS", "TEST", "EXAM"}
VALID_SPECIMEN_STATUSES = {"COLLECTED", "IN_TRANSIT", "RECEIVED", "CONSUMED"}


def _data(cmd, kwargs):
    if isinstance(cmd, dict):
        merged = dict(cmd)
        merged.update(kwargs)
        return merged
    return dict(kwargs)


def _check_dto(row: ExecutionEvidenceCheck, **extra) -> dict:
    snapshot = row.evidence_snapshot or {}
    data = {
        "check_id": str(row.pk),
        "id": str(row.pk),
        "order_id": str(row.order_id),
        "plan_id": str(row.plan_id) if row.plan_id else None,
        "encounter_id": str(row.encounter_id) if row.encounter_id else None,
        "patient_id": str(row.patient_id) if row.patient_id else None,
        "action": row.action,
        "execution_type": row.execution_type,
        "specimen_id": str(row.specimen_id) if row.specimen_id else snapshot.get("specimen_id"),
        "specimen_status": snapshot.get("specimen_status"),
        "mar_count": snapshot.get("mar_count"),
        "dispense_count": snapshot.get("dispense_count"),
        "funding": snapshot.get("funding"),
        "allowed": row.allowed,
        "decision": "ALLOW" if row.allowed else "DENY",
        "reason_code": row.reason_code,
        "evidence_hash": row.evidence_hash,
        "evidence_snapshot": snapshot,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }
    data.update(extra)
    return data


def _record_check(*, order_id, plan_id, encounter_id, patient_id, action,
                  execution_type, specimen_id, reason_code, snapshot,
                  evidence_hash, actor, idempotency_key, request_hash,
                  decision: str) -> ExecutionEvidenceCheck:
    with transaction.atomic():
        return ExecutionEvidenceCheck.objects.create(
            order_id=order_id,
            plan_id=plan_id,
            encounter_id=encounter_id,
            patient_id=patient_id,
            action=action,
            execution_type=execution_type,
            specimen_id=specimen_id,
            decision=decision,
            reason_code=reason_code,
            evidence_snapshot=snapshot,
            evidence_hash=evidence_hash,
            request_hash=request_hash,
            actor_id=actor_id(actor),
            idempotency_key=idempotency_key,
            created_at=db_now(),
        )


def _record_deny_and_raise(*, code: str, message: str, status: int, context: dict) -> None:
    snapshot = context.get("snapshot") or {}
    row = _record_check(
        order_id=context["order_id"], plan_id=context.get("plan_id"),
        encounter_id=context.get("encounter_id"), patient_id=context.get("patient_id"),
        action=context["action"], execution_type=context["execution_type"],
        specimen_id=context.get("specimen_id"), reason_code=code,
        snapshot=snapshot, evidence_hash=digest(snapshot, purpose="exec-evidence"),
        actor=context.get("actor"), idempotency_key=context.get("idempotency_key"),
        request_hash=context.get("request_hash", ""), decision="DENY",
    )
    raise DomainError(code, message, status, {
        "check_id": str(row.pk), "reason_code": code,
    })


def _staff_dept(actor):
    aid = actor_id(actor)
    if aid is None:
        return None, None
    try:
        snap = kernel.get_staff_identity_snapshot(str(aid), include_department_code=True)
    except Exception:
        snap = None
    if not snap:
        return None, None
    return str(snap.get("role") or ""), str(snap.get("department_code") or "")


def _authorize_actor(actor, execution_type: str):
    if actor is None:
        return
    info_role = ""
    if isinstance(actor, dict):
        info_role = str(actor.get("role") or "")
    else:
        info_role = str(getattr(actor, "role", "") or "")
    if info_role not in EXEC_ROLES:
        raise DomainError("BILL_EVIDENCE_SCOPE_DENIED", "当前岗位无权核验执行证据", 403)


def _assert_department_scope(actor, encounter_id):
    if actor is None:
        return True
    role, dept_code = _staff_dept(actor)
    if role in (None, "", "sys_admin", "ops_director", "sec_auditor"):
        return True
    try:
        encounter = diag_encounter = _encounter_internal(encounter_id)
    except Exception:
        return True
    enc_dept = str((encounter or {}).get("department_code") or "")
    if dept_code and enc_dept and dept_code != enc_dept:
        return False
    return True


def _encounter_internal(encounter_id):
    try:
        from apps.patient_resource import facade as pr
        return pr.get_encounter(str(encounter_id))
    except Exception:
        return None


def _specimen_list(actor, order: dict):
    try:
        result = diag.list_specimens(
            actor, patient_id=order.get("patient_id"),
            encounter_id=order.get("encounter_id"), limit=200,
        )
    except Exception:
        return []
    items = result.get("items") or result.get("specimens") or []
    return [item for item in items if str(item.get("order_id")) == str(order.get("order_id"))]


def _get_specimen(actor, specimen_id, order: dict):
    try:
        return diag.get_detail(
            actor, "specimen", str(specimen_id),
            patient_id=order.get("patient_id"), encounter_id=order.get("encounter_id"),
        )
    except Exception:
        return None


def verify_order_execution_evidence(
    order_id,
    *,
    execution_type="MEDICATION",
    specimen_id=None,
    plan_id=None,
    action="EXECUTE",
    actor=None,
    idempotency_key: str = "",
    require_funding: bool = False,
    drug_lines=None,
    **kwargs,
) -> dict:
    order_uuid = uuid_value(order_id, code="BILL_EXECUTION_EVIDENCE_MISSING", status=409)
    raw_type = str(execution_type or kwargs.get("action_type") or "MEDICATION").strip().upper()
    if raw_type in LAB_TYPES:
        kind = "LAB"
    elif raw_type in MED_TYPES:
        kind = "MEDICATION"
    else:
        kind = raw_type
    action_text = str(action or "EXECUTE").strip().upper()[:32]
    spec_uuid = uuid_or_none(specimen_id)
    plan_uuid = uuid_or_none(plan_id)
    key = str(idempotency_key or "").strip()[:160] or None
    request_hash = digest({
        "order_id": str(order_uuid), "execution_type": kind, "action": action_text,
        "specimen_id": str(spec_uuid) if spec_uuid else "",
        "plan_id": str(plan_uuid) if plan_uuid else "",
    }, purpose="billing-exec-request")
    if key is not None:
        existing = ExecutionEvidenceCheck.objects.filter(idempotency_key=key).first()
        if existing is not None:
            if existing.request_hash == request_hash:
                return _check_dto(existing, replayed=True)
            raise DomainError("BILL_EXECUTION_DUPLICATE", "幂等键已用于不同执行核验", 409)
    _authorize_actor(actor, kind)
    order = orders.get_order_for_diagnostics(order_uuid)
    base_context = {
        "order_id": order_uuid, "plan_id": plan_uuid,
        "encounter_id": uuid_or_none(order.get("encounter_id")) if order else None,
        "patient_id": uuid_or_none(order.get("patient_id")) if order else None,
        "action": action_text, "execution_type": kind, "specimen_id": spec_uuid,
        "actor": actor, "idempotency_key": key, "request_hash": request_hash,
        "snapshot": {},
    }
    if order is None:
        base_context["snapshot"] = {"missing": "order", "order_id": str(order_uuid)}
        _record_deny_and_raise(
            code="BILL_EXECUTION_EVIDENCE_MISSING", message="医嘱不存在或不可核验",
            status=409, context=base_context,
        )
    if not _assert_department_scope(actor, order.get("encounter_id")):
        base_context["snapshot"] = {"scope": "department_denied", "order_id": str(order_uuid)}
        _record_deny_and_raise(
            code="BILL_EVIDENCE_SCOPE_DENIED", message="跨科室/跨患者执行核验被拒绝",
            status=403, context=base_context,
        )
    snapshot = {
        "order": {
            "order_id": str(order_uuid), "status": order.get("status"),
            "is_stopped": order.get("is_stopped"), "version": order.get("version"),
            "encounter_id": order.get("encounter_id"), "patient_id": order.get("patient_id"),
        },
        "execution_type": kind, "action": action_text,
    }
    base_context["snapshot"] = snapshot
    if order.get("status") != "ACTIVE" or order.get("is_stopped"):
        _record_deny_and_raise(
            code="BILL_ORDER_STOPPED", message="医嘱已停嘱/作废/未生效，禁止确认",
            status=409, context=base_context,
        )
    specimen_docs = _specimen_list(actor, order)
    if spec_uuid is not None:
        detail = _get_specimen(actor, spec_uuid, order)
        if detail is None:
            snapshot["specimen"] = {"specimen_id": str(spec_uuid), "status": "NOT_FOUND"}
            _record_deny_and_raise(
                code="BILL_EXECUTION_EVIDENCE_MISSING", message="指定标本不存在或无证据",
                status=409, context=base_context,
            )
        if str(detail.get("order_id")) != str(order_uuid):
            snapshot["specimen"] = {"specimen_id": str(spec_uuid), "status": detail.get("status"),
                                    "order_id": detail.get("order_id")}
            _record_deny_and_raise(
                code="BILL_EVIDENCE_STALE", message="标本与当前医嘱版本/归属不匹配",
                status=409, context=base_context,
            )
        if not any(str(item.get("specimen_id")) == str(spec_uuid) for item in specimen_docs):
            specimen_docs.append(detail)
    any_rejected = [
        item for item in specimen_docs if str(item.get("status")).upper() == "REJECTED"
    ]
    if any_rejected:
        snapshot["specimens"] = [
            {"specimen_id": str(item.get("specimen_id")), "status": item.get("status")}
            for item in specimen_docs
        ]
        snapshot["rejected_specimen_ids"] = [str(item.get("specimen_id")) for item in any_rejected]
        _record_deny_and_raise(
            code="BILL_SPECIMEN_REJECTED", message="关联标本已拒收，禁止执行确认与计费放行",
            status=409, context=base_context,
        )
    if kind == "LAB":
        candidates = [
            item for item in specimen_docs
            if str(item.get("status")).upper() in VALID_SPECIMEN_STATUSES
            and (spec_uuid is None or str(item.get("specimen_id")) == str(spec_uuid))
        ]
        snapshot["specimens"] = [
            {"specimen_id": str(item.get("specimen_id")), "status": item.get("status")}
            for item in specimen_docs
        ]
        if not candidates:
            _record_deny_and_raise(
                code="BILL_EXECUTION_EVIDENCE_MISSING",
                message="缺少真实采集/接收的有效标本证据",
                status=409, context=base_context,
            )
        snapshot["specimen_status"] = candidates[0].get("status")
        snapshot["specimen_id"] = str(candidates[0].get("specimen_id"))
    else:
        if plan_uuid is not None:
            try:
                plan = orders.get_execution_plan(plan_uuid, actor=actor)
            except Exception:
                snapshot["plan"] = {"plan_id": str(plan_uuid), "status": "NOT_FOUND"}
                _record_deny_and_raise(
                    code="BILL_PLAN_MISMATCH", message="执行计划不存在或不可访问",
                    status=409, context=base_context,
                )
            if str(plan.get("order_id")) != str(order_uuid) or str(
                plan.get("status")
            ).upper() in ("CANCELLED", "FAILED"):
                snapshot["plan"] = {"plan_id": str(plan_uuid), "status": plan.get("status"),
                                    "order_id": plan.get("order_id")}
                _record_deny_and_raise(
                    code="BILL_PLAN_MISMATCH", message="执行计划与医嘱不匹配或已取消",
                    status=409, context=base_context,
                )
            snapshot["plan"] = {"plan_id": str(plan_uuid), "status": plan.get("status"),
                                "version": plan.get("version")}
        mars = []
        dispenses = []
        try:
            mars = list((orders.list_mars(order_id=order_uuid, actor=actor) or {}).get(
                "administrations") or [])
        except Exception:
            mars = []
        try:
            dispenses = list((orders.list_dispenses(order_uuid, actor=actor) or {}).get(
                "dispenses") or [])
        except Exception:
            dispenses = []
        valid_mars = [
            item for item in mars
            if str(item.get("status") or "").upper() in ("EXECUTED", "RETROSPECTIVE", "COMPLETED")
            and (plan_uuid is None or str(item.get("plan_id")) == str(plan_uuid))
        ]
        valid_dispenses = [
            item for item in dispenses
            if str(item.get("status") or "").upper() in (
                "DISPENSED", "PARTIALLY_RETURNED",
            )
        ]
        snapshot["mar_count"] = len(valid_mars)
        snapshot["dispense_count"] = len(valid_dispenses)
        if not valid_mars and not valid_dispenses:
            _record_deny_and_raise(
                code="BILL_EXECUTION_EVIDENCE_MISSING",
                message="缺少真实 MAR 给药或发药执行证据",
                status=409, context=base_context,
            )
    if require_funding:
        from .gate import assert_order_dispense_billing_eligible
        try:
            decision = assert_order_dispense_billing_eligible(
                order_uuid, drug_lines, actor=actor,
            )
            snapshot["funding"] = {"allowed": True, "matched_items": decision.get("matched_items")}
        except Exception as exc:
            snapshot["funding"] = {"allowed": False, "code": getattr(exc, "code", "FUNDING")}
            _record_deny_and_raise(
                code="BILL_FUNDING_BLOCKED", message="目标费用已退款/冻结/不足，禁止放行",
                status=409, context=base_context,
            )
    evidence_hash = digest(snapshot, purpose="exec-evidence")
    row = _record_check(
        order_id=order_uuid, plan_id=plan_uuid,
        encounter_id=uuid_or_none(order.get("encounter_id")),
        patient_id=uuid_or_none(order.get("patient_id")),
        action=action_text, execution_type=kind, specimen_id=spec_uuid,
        reason_code="OK", snapshot=snapshot, evidence_hash=evidence_hash,
        actor=actor, idempotency_key=key, request_hash=request_hash, decision="ALLOW",
    )
    return _check_dto(row, allowed=True, reason="ALLOW")


def confirm_execution(order_id, plan_id=None, action="EXECUTE", actor=None,
                      idempotency_key: str = "", **kwargs) -> dict:
    execution_type = kwargs.pop("execution_type", "MEDICATION")
    specimen_id = kwargs.pop("specimen_id", None)
    return verify_order_execution_evidence(
        order_id, execution_type=execution_type, specimen_id=specimen_id,
        plan_id=plan_id, action=action or "EXECUTE", actor=actor,
        idempotency_key=idempotency_key, **kwargs,
    )


def assert_specimen_not_rejected(order_id=None, specimen_id=None, barcode=None,
                                 actor=None, **kwargs) -> dict:
    order_uuid = uuid_or_none(order_id) if order_id else None
    order = orders.get_order_for_diagnostics(order_uuid) if order_uuid else None
    specs = []
    if specimen_id is not None:
        spec_uuid = uuid_value(specimen_id, code="BILL_EXECUTION_EVIDENCE_MISSING", status=409)
        try:
            detail = diag.get_detail(
                actor, "specimen", str(spec_uuid),
                patient_id=order.get("patient_id") if order else None,
                encounter_id=order.get("encounter_id") if order else None,
            )
            specs = [detail]
        except Exception:
            specs = []
    elif barcode:
        try:
            result = diag.list_specimens(actor, barcode=str(barcode), limit=10)
            specs = list(result.get("items") or result.get("specimens") or [])
        except Exception:
            specs = []
    elif order is not None:
        specs = _specimen_list(actor, order)
    if any(str(item.get("status")).upper() == "REJECTED" for item in specs):
        raise DomainError(
            "BILL_SPECIMEN_REJECTED", "关联标本已拒收，禁止放行", 409,
        )
    if not specs:
        raise DomainError(
            "BILL_EXECUTION_EVIDENCE_MISSING", "缺少有效标本证据", 409,
        )
    first = specs[0]
    return {
        "specimen_id": str(first.get("specimen_id") or first.get("id")),
        "order_id": str(first.get("order_id") or order_uuid or ""),
        "status": first.get("status"),
        "decision": "ALLOW",
        "reason_code": "OK",
        "count": len(specs),
    }


verify_evidence = verify_order_execution_evidence
