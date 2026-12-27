"""按药码结构化皮试：开立、结果录入、独立双签与最新记录硬闸。"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.db import transaction

from apps.kernel import facade as kernel

from ..models import (
    ClinicalOrder, DrugCatalog, OrderExecutionPlan, SkinTestGateEvidence, SkinTestRecord,
    SkinTestRule, SkinTestSignature,
)
from .common import (
    CLINICAL, PHARMACISTS, PHYSICIANS, SHANGHAI, cas_update, command, db_now, digest, error,
    encounter_dto, expect_version, lock_row, require_care_relation, require_roles, row_or_404,
    sha256_text, staff_snapshot, text_value, today_shanghai, utc_iso, uuid_value, jsonable,
)
from .ward_scope import GLOBAL_READ_ROLES, authorized_encounter_ids, encounter_access_allowed


def skin_test_dto(record: SkinTestRecord, *, include_signatures: bool = True) -> dict:
    data = {
        "skin_test_id": str(record.pk), "plan_id": str(record.plan_id),
        "order_id": str(record.order_id), "encounter_id": str(record.encounter_id),
        "patient_id": str(record.patient_id), "drug_code": record.drug_code,
        "test_type": record.test_type, "result": record.result, "status": record.status,
        "executed_at": utc_iso(record.executed_at),
        "completed_at": utc_iso(record.completed_at),
        "valid_until": utc_iso(record.valid_until),
        "created_at": utc_iso(record.created_at), "version": int(record.version),
    }
    if include_signatures:
        data["signatures"] = [
            {
                "signature_id": str(sig.pk), "signer_id": str(sig.signer_id),
                "signer_role_snapshot": sig.signer_role_snapshot,
                "signer_slot": sig.signer_slot, "auth_method": sig.auth_method,
                "signed_at": utc_iso(sig.signed_at),
            }
            for sig in record.signatures.order_by("signer_slot")
        ]
    return data


def _require_clinical_access(ctx, encounter: dict, *, code: str = "SKIN_TEST_FORBIDDEN_403"):
    require_roles(ctx, CLINICAL, code=code)
    if ctx.role in PHYSICIANS:
        require_care_relation(ctx, encounter, roles=PHYSICIANS, code=code)
    elif ctx.role == "nurse":
        if ctx.staff.get("department_code") != encounter.get("department_code"):
            error(code, "缺少就诊科室关系", 403)


def _lock_order_and_plan(plan_id, *, require_order_active=True, lock_skin=False):
    plan = row_or_404(OrderExecutionPlan, plan_id, code="PLAN_NOT_FOUND_404", message="执行计划不存在")
    order = lock_row(ClinicalOrder, plan.order_id)
    plan = lock_row(OrderExecutionPlan, plan.pk)
    if plan.order_id != order.pk:
        error("PLAN_ORDER_MISMATCH_422", "计划不属于该医嘱", 422)
    if require_order_active and order.status != "ACTIVE":
        error("ORDER_NOT_ACTIVE_409", "医嘱未生效", 409)
    return order, plan


@command
def order_skin_test(ctx, plan_id, order_id=None, drug_code=None, test_type="INTRADERMAL"):
    plan = row_or_404(OrderExecutionPlan, plan_id, code="PLAN_NOT_FOUND_404", message="执行计划不存在")
    order = lock_row(ClinicalOrder, plan.order_id)
    plan = lock_row(OrderExecutionPlan, plan.pk)
    encounter = encounter_dto(order.encounter_id)
    _require_clinical_access(ctx, encounter)
    if order_id is not None and str(uuid_value(order_id)) != str(order.pk):
        error("SKIN_TEST_ORDER_MISMATCH_422", "皮试关联医嘱不匹配", 422)
    if order.status != "ACTIVE":
        error("ORDER_NOT_ACTIVE_409", "医嘱未生效", 409)
    target_code = order.drug_code if drug_code is None else str(drug_code)
    if target_code != order.drug_code:
        error("SKIN_TEST_DRUG_CODE_MISMATCH_422", "皮试药码必须与医嘱药码精确一致", 422)
    catalog = DrugCatalog.objects.filter(drug_code=target_code).first()
    if catalog is None or catalog.status != "ACTIVE":
        error("DRUG_CODE_UNKNOWN_422", "药品编码未登记", 422)
    if SkinTestRecord.objects.filter(plan=plan).exists():
        error("SKIN_TEST_DUPLICATE_409", "该计划已开立皮试", 409)
    now = db_now()
    record = SkinTestRecord.objects.create(
        plan=plan, order=order, encounter_id=order.encounter_id, patient_id=order.patient_id,
        drug_code=target_code, test_type=text_value(test_type or "INTRADERMAL", field="皮试类型", max_length=32),
        result="PENDING", status="ORDERED", created_at=now,
    )
    ctx.emit("skin_test", record.pk, "SkinTestOrdered", skin_test_id=record.pk,
             plan_id=plan.pk, order_id=order.pk, drug_code=target_code, status="ORDERED")
    ctx.commit("ORDER_SKIN_TEST", resource_type="skin_test", resource_id=record.pk,
               detail={"plan_id": str(plan.pk), "drug_code": target_code})
    return skin_test_dto(record)


@command
def record_skin_test(ctx, skin_test_id, result, batch_no="", notes=""):
    record = row_or_404(SkinTestRecord, skin_test_id, code="SKIN_TEST_NOT_FOUND_404",
                        message="皮试记录不存在")
    order = lock_row(ClinicalOrder, record.order_id)
    plan = lock_row(OrderExecutionPlan, record.plan_id)
    record = lock_row(SkinTestRecord, record.pk)
    encounter = encounter_dto(order.encounter_id)
    _require_clinical_access(ctx, encounter)
    if record.status != "ORDERED":
        error("SKIN_TEST_NOT_ORDERED_409", "皮试记录不在待执行状态", 409)
    value = str(result or "").strip().upper()
    if value not in ("NEGATIVE", "POSITIVE"):
        error("SKIN_TEST_INVALID_RESULT_422", "皮试结果必须为结构化 NEGATIVE/POSITIVE", 422)
    if record.result != "PENDING":
        error("SKIN_TEST_RESULT_ALREADY_RECORDED_409", "皮试结果已录入，等待双签", 409)
    now = db_now()
    cas_update(record, code="SKIN_TEST_STALE_409", result=value, executed_at=now)
    ctx.emit("skin_test", record.pk, "SkinTestRecorded", skin_test_id=record.pk,
             result=value, status=record.status, batch_no=str(batch_no or ""))
    ctx.commit("RECORD_SKIN_TEST", resource_type="skin_test", resource_id=record.pk,
               detail={"result": value, "status": record.status})
    return skin_test_dto(record)


@command
def dual_sign_skin_test(ctx, skin_test_id, password=None, result=None, expected_version=None):
    record = row_or_404(SkinTestRecord, skin_test_id, code="SKIN_TEST_NOT_FOUND_404",
                        message="皮试记录不存在")
    order = lock_row(ClinicalOrder, record.order_id)
    plan = lock_row(OrderExecutionPlan, record.plan_id)
    record = lock_row(SkinTestRecord, record.pk)
    encounter = encounter_dto(order.encounter_id)
    _require_clinical_access(ctx, encounter, code="SKIN_TEST_SIGN_AUTH_FAILED_403")
    if not password or not kernel.verify_staff_password(ctx.actor_id, str(password)):
        error("SKIN_TEST_SIGN_AUTH_FAILED_403", "签署人独立重认证失败", 403)
    if record.status != "ORDERED":
        error("SKIN_TEST_NOT_ORDERED_409", "皮试记录已终态或不可双签", 409)
    if expected_version is not None:
        expect_version(record, expected_version, code="SKIN_TEST_STALE_409")
    if result is not None:
        value = str(result).strip().upper()
        if value not in ("NEGATIVE", "POSITIVE"):
            error("SKIN_TEST_INVALID_RESULT_422", "皮试结果非法", 422)
        if record.result not in ("PENDING", value):
            error("SKIN_TEST_RESULT_ALREADY_RECORDED_409", "皮试结果已固化", 409)
        record.result = value
    existing = list(record.signatures.order_by("signer_slot"))
    if any(str(sig.signer_id) == str(ctx.actor_id) for sig in existing):
        if len(existing) == 1:
            error("SKIN_TEST_SELF_SIGN_403", "禁止同一账号双签或代签", 403)
        error("SKIN_TEST_SIGNER_DUPLICATE_422", "签署人重复", 422)
    if len(existing) >= 2:
        error("SKIN_TEST_ALREADY_SIGNED_409", "皮试记录已完成双签", 409)
    slot = "A" if not existing else "B"
    now = db_now()
    signature_hash = sha256_text(jsonable({
        "skin_test_id": str(record.pk), "signer_id": str(ctx.actor_id), "slot": slot,
        "signed_at": utc_iso(now), "drug_code": record.drug_code,
    }))
    SkinTestSignature.objects.create(
        skin_test=record, signer_id=ctx.actor_id, signer_role_snapshot=ctx.role,
        auth_method="PASSWORD_REAUTH", signature_hash=signature_hash, signed_at=now,
        signer_slot=slot,
    )
    if slot == "B":
        signatures = list(record.signatures.order_by("signer_slot"))
        distinct = {str(sig.signer_id) for sig in signatures}
        if len(signatures) != 2 or len(distinct) != 2:
            error("SKIN_TEST_SIGNER_DUPLICATE_422", "双签必须为两名不同签署人", 422)
        if record.result not in ("NEGATIVE", "POSITIVE"):
            error("SKIN_TEST_INVALID_RESULT_422", "未录入结构化皮试结果，不能完成", 422)
        rule = (
            SkinTestRule.objects.filter(
                drug_code=record.drug_code, test_type=record.test_type, status="PUBLISHED",
            ).order_by("-version").first()
        )
        validity_hours = int(rule.validity_hours) if rule else 72
        valid_until = now + timedelta(hours=validity_hours)
        cas_update(record, expected_version=expected_version, code="SKIN_TEST_STALE_409",
                   status="COMPLETED", result=record.result, completed_at=now,
                   valid_until=valid_until)
    elif record.result is not None and record.result != "PENDING":
        record.save(update_fields=["result", "updated_at"])
    ctx.emit("skin_test", record.pk, "SkinTestSigned", skin_test_id=record.pk,
             signer_slot=slot, status=record.status, result=record.result)
    if record.status == "COMPLETED":
        ctx.emit("skin_test", record.pk, "SkinTestCompleted", skin_test_id=record.pk,
                 order_id=order.pk, drug_code=record.drug_code, result=record.result,
                 valid_until=utc_iso(record.valid_until))
    ctx.commit("DUAL_SIGN_SKIN_TEST", resource_type="skin_test", resource_id=record.pk,
               detail={"slot": slot, "status": record.status, "result": record.result})
    result_dto = skin_test_dto(record)
    result_dto["signer_slot"] = slot
    return result_dto


def _record_rule_version(drug_code: str, test_type: str) -> str:
    rule = SkinTestRule.objects.filter(
        drug_code=drug_code, test_type=test_type, status="PUBLISHED",
    ).order_by("-version").first()
    return f"SKIN_RULE:v{int(rule.version) if rule else 1}"


def evaluate_skin_gate_in_tx(order: ClinicalOrder, plan: OrderExecutionPlan, *,
                             drug_code=None, now=None, persist=True) -> dict:
    """在调用方事务内按最新 (patient_id, drug_code) 记录裁定；写不可变证据。"""
    now = now or db_now()
    target_code = order.drug_code if drug_code is None else str(drug_code)
    if target_code != order.drug_code:
        decision, reason, latest = "BLOCK", "SKIN_TEST_DRUG_CODE_MISMATCH_422", None
        catalog = DrugCatalog.objects.filter(drug_code=target_code).first()
        _write_evidence(order, plan, latest, now, decision, reason, target_code, persist)
        return {"allowed": False, "reason_code": reason, "drug_code": target_code}
    catalog = DrugCatalog.objects.filter(drug_code=target_code).first()
    if catalog is None or catalog.status != "ACTIVE":
        _write_evidence(order, plan, None, now, "BLOCK", "SKIN_TEST_REQUIRED_409",
                        target_code, persist)
        return {"allowed": False, "reason_code": "SKIN_TEST_REQUIRED_409",
                "drug_code": target_code}
    if not catalog.requires_skin_test:
        _write_evidence(order, plan, None, now, "ALLOW", "SKIN_TEST_NOT_REQUIRED",
                        target_code, persist)
        return {"allowed": True, "reason_code": "SKIN_TEST_NOT_REQUIRED",
                "matched_record_id": None, "drug_code": target_code}
    ids = list(
        SkinTestRecord.objects.filter(
            patient_id=order.patient_id, drug_code=target_code,
        ).order_by("pk").values_list("id", flat=True)
    )
    if ids:
        kernel.lock_rows(SkinTestRecord, ids)
    latest = (
        SkinTestRecord.objects.filter(patient_id=order.patient_id, drug_code=target_code)
        .order_by("-created_at", "-id").first()
    )
    reason = ""
    allowed = False
    if latest is None:
        other = SkinTestRecord.objects.filter(patient_id=order.patient_id).exclude(
            drug_code=target_code,
        ).exists()
        reason = "SKIN_TEST_DRUG_CODE_MISMATCH_422" if other else "SKIN_TEST_REQUIRED_409"
    elif latest.result == "POSITIVE":
        reason = "SKIN_TEST_POSITIVE_409"
    elif latest.status == "EXPIRED" or (
        latest.status == "COMPLETED" and latest.valid_until is not None
        and latest.valid_until <= now
    ):
        reason = "SKIN_TEST_EXPIRED_409"
    elif latest.status != "COMPLETED" or latest.result == "PENDING":
        reason = "SKIN_TEST_NOT_COMPLETED_409"
    elif latest.result == "NEGATIVE" and latest.valid_until is not None and latest.valid_until > now:
        allowed = True
        reason = "SKIN_TEST_NEGATIVE_VALID"
    else:
        reason = "SKIN_TEST_NOT_COMPLETED_409"
    _write_evidence(order, plan, latest, now, "ALLOW" if allowed else "BLOCK",
                    reason, target_code, persist)
    return {
        "allowed": allowed, "reason_code": reason, "drug_code": target_code,
        "matched_record_id": str(latest.pk) if latest else None,
        "skin_test_id": str(latest.pk) if latest else None,
        "status_snapshot": latest.status if latest else "",
        "result_snapshot": latest.result if latest else "",
        "valid_until": utc_iso(latest.valid_until) if latest and latest.valid_until else None,
    }


def _write_evidence(order, plan, latest, now, decision, reason, drug_code, persist):
    if not persist:
        return None
    return SkinTestGateEvidence.objects.create(
        order=order, plan=plan, skin_test=latest, matched_record_id=latest.pk if latest else None,
        status_snapshot=latest.status if latest else "",
        result_snapshot=latest.result if latest else "",
        valid_until_snapshot=latest.valid_until if latest else None,
        checked_at=now, decision=decision, reason_code=reason, drug_code=drug_code,
        rule_version=_record_rule_version(drug_code, latest.test_type if latest else "INTRADERMAL"),
    )


def check_skin_test_gate(order_id=None, plan_id=None, patient_id=None, drug_code=None, actor=None,
                         idempotency_key=""):
    staff = staff_snapshot(actor)
    if staff["role"] not in CLINICAL | PHARMACISTS:
        error("FORBIDDEN_403", "无权执行皮试门禁判定", 403)
    if plan_id is not None:
        plan = row_or_404(OrderExecutionPlan, plan_id, code="PLAN_NOT_FOUND_404", message="执行计划不存在")
        order = row_or_404(ClinicalOrder, order_id or plan.order_id, code="ORDER_NOT_FOUND_404",
                           message="医嘱不存在")
    elif order_id is not None:
        order = row_or_404(ClinicalOrder, order_id, code="ORDER_NOT_FOUND_404", message="医嘱不存在")
        plan = OrderExecutionPlan.objects.filter(order=order).order_by("seq").first()
        if plan is None:
            error("PLAN_NOT_FOUND_404", "执行计划不存在", 404)
    else:
        error("INVALID_REQUEST_422", "缺少医嘱或计划标识", 422)
    if patient_id is not None and str(uuid_value(patient_id)) != str(order.patient_id):
        error("FORBIDDEN_403", "患者归属不一致", 403)
    result_code = None
    with transaction.atomic():
        order = lock_row(ClinicalOrder, order.pk)
        plan = lock_row(OrderExecutionPlan, plan.pk)
        result = evaluate_skin_gate_in_tx(order, plan, drug_code=drug_code)
        if not result["allowed"]:
            result_code = result["reason_code"]
    if result_code:
        error(result_code, "皮试硬闸未通过", 409,
              {"reason_code": result_code,
               "matched_record_id": result.get("matched_record_id")})
    return result


def expire_skin_tests(batch_size: int = 100):
    now = db_now()
    count = 0
    with transaction.atomic():
        ids = list(
            SkinTestRecord.objects.filter(status="COMPLETED", valid_until__lte=now)
            .order_by("pk").values_list("id", flat=True)[:max(1, int(batch_size))]
        )
        if ids:
            rows = kernel.lock_rows(SkinTestRecord, ids)
            for record in rows:
                if record.status == "COMPLETED" and record.valid_until and record.valid_until <= now:
                    cas_update(record, code="SKIN_TEST_STALE_409", status="EXPIRED")
                    count += 1
            kernel.record_audit(
                actor_id="system", actor_role="system", action="EXPIRE_SKIN_TESTS",
                resource_type="skin_test", resource_id="batch",
                detail={"expired_count": count},
            )
    return {"expired_count": count}


def get_skin_test(skin_test_id, actor=None):
    staff = staff_snapshot(actor)
    if staff["role"] not in CLINICAL | PHARMACISTS | GLOBAL_READ_ROLES:
        error("FORBIDDEN_403", "无权查看皮试记录", 403)
    record = row_or_404(SkinTestRecord, skin_test_id, code="SKIN_TEST_NOT_FOUND_404",
                        message="皮试记录不存在")
    if staff["role"] not in GLOBAL_READ_ROLES and not encounter_access_allowed(
        staff, record.encounter_id,
    ):
        error("SKIN_TEST_FORBIDDEN_403", "跨病区查看皮试记录被拒绝", 403)
    return skin_test_dto(record)


def list_skin_tests(patient_id=None, order_id=None, plan_id=None, actor=None):
    staff = staff_snapshot(actor)
    if staff["role"] not in CLINICAL | PHARMACISTS | GLOBAL_READ_ROLES:
        error("FORBIDDEN_403", "无权查看皮试记录", 403)
    rows = SkinTestRecord.objects.all().order_by("-created_at", "-id")
    explicit = any(value is not None for value in (patient_id, order_id, plan_id))
    if patient_id not in (None, ""):
        rows = rows.filter(patient_id=uuid_value(patient_id))
    if order_id not in (None, ""):
        rows = rows.filter(order_id=uuid_value(order_id))
    if plan_id not in (None, ""):
        rows = rows.filter(plan_id=uuid_value(plan_id))
    if staff["role"] not in GLOBAL_READ_ROLES:
        candidate_count = rows.count()
        rows = rows.filter(encounter_id__in=authorized_encounter_ids(staff))
        items = list(rows)
        if explicit and candidate_count > 0 and not items:
            error("SKIN_TEST_FORBIDDEN_403", "跨病区查看皮试记录被拒绝", 403)
    else:
        items = list(rows)
    return {"count": len(items), "skin_tests": [skin_test_dto(item) for item in items]}
