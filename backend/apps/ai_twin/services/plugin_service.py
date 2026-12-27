"""声明式微插件生命周期服务：审批升级、熔断与双点校验。"""

from __future__ import annotations

import copy
import time
from uuid import UUID, uuid4

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.kernel import facade as kernel
from dawn_his.exceptions import DomainError

from ..models import MicroPluginAuditRun, MicroPluginDefinition
from .plugin_common import (
    ADMIN_ROLES, CLINICAL_ROLES, DEMO_PLUGIN_KEY, DEMO_PLUGIN_NAME,
    PROMOTE_DEPT_ROLES, SCOPE_ORDER,
    actor_context as _actor, audit as _audit, can_view as _can_view,
    dsl_hash as _dsl_hash, error as _error, get_plugin_or_404 as _get,
    is_admin as _is_admin, is_owner as _is_owner,
    plugin_to_dict as _to_dict, visible_or_403 as _visible_or_403,
)
from .plugin_dsl import (
    DEMO_CARDIOLOGY_PLUGIN_DSL, SYNTHETIC_PATIENT_SAMPLE, execute_dsl,
    validate_plugin_dsl,
)
from .plugin_generator import generate_plugin_draft  # noqa: F401

_EDIT_FIELDS = (
    "plugin_key", "name", "description", "department_code", "dsl_schema_version",
    "dsl_json", "dsl_hash", "version", "scope_level", "approved_by",
    "approved_at", "prompt_summary", "updated_at",
)


def _locked_plugin(plugin_id):
    try:
        key = UUID(str(plugin_id))
    except (TypeError, ValueError, AttributeError):
        _error("PLUGIN_NOT_FOUND", "微插件不存在", 404)
    try:
        return MicroPluginDefinition.objects.select_for_update().get(plugin_id=key)
    except MicroPluginDefinition.DoesNotExist:
        _error("PLUGIN_NOT_FOUND", "微插件不存在", 404)


def _check_expected(plugin, expected_version=None, expected_dsl_hash=None,
                    *, code="PLUGIN_VERSION_CONFLICT"):
    if expected_version is not None:
        try:
            expected = int(expected_version)
        except (TypeError, ValueError):
            _error("INVALID_REQUEST_422", "expected_version 无效", 422)
        if expected != int(plugin.version):
            _error(code, "微插件版本已变化，请刷新后重试", 409)
    if expected_dsl_hash is not None and str(expected_dsl_hash) != str(plugin.dsl_hash):
        _error(code, "微插件定义哈希已变化，请刷新后重试", 409)


def _department_for(info, payload, existing=None):
    if _is_admin(info):
        if "department_code" in payload:
            return str(payload.get("department_code") or "").strip()[:32]
        return existing.department_code if existing is not None else ""
    return str(info.get("department_code") or "").strip()[:32]


def create_or_update_plugin(actor, payload: dict, *, plugin_id=None) -> dict:
    info = _actor(actor)
    if not isinstance(payload, dict):
        _error("INVALID_REQUEST_422", "请求体必须为 JSON object", 422)
    with transaction.atomic():
        existing = _locked_plugin(plugin_id) if plugin_id is not None else None
        if existing is None and payload.get("plugin_key"):
            existing = MicroPluginDefinition.objects.select_for_update().filter(
                plugin_key=str(payload["plugin_key"]).strip(),
            ).first()
        if existing is not None:
            if not (_is_admin(info) or _is_owner(info, existing)):
                _error("FORBIDDEN_403", "仅所有者或管理员可修改微插件", 403)
            if "expected_version" in payload or "expected_dsl_hash" in payload:
                _check_expected(
                    existing, payload.get("expected_version"),
                    payload.get("expected_dsl_hash"),
                )
        raw_dsl = payload.get("dsl_json")
        if raw_dsl is None:
            if existing is None:
                _error("INVALID_REQUEST_422", "dsl_json 不能为空", 422)
            raw_dsl = existing.dsl_json
        validated = validate_plugin_dsl(raw_dsl)
        dsl_hash = _dsl_hash(validated)
        if existing is None:
            plugin_key = str(payload.get("plugin_key") or f"plugin_{uuid4().hex[:10]}").strip()[:80]
            if not plugin_key:
                _error("INVALID_REQUEST_422", "plugin_key 不能为空", 422)
            name = str(payload.get("name") or validated.get("title") or plugin_key).strip()[:120]
            try:
                plugin = MicroPluginDefinition.objects.create(
                    plugin_key=plugin_key, name=name,
                    description=str(payload.get("description") or ""),
                    scope_level="PRIVATE",
                    department_code=_department_for(info, payload),
                    owner_id=info["id"], owner_name=info.get("name", ""),
                    version=1, status="ACTIVE",
                    dsl_schema_version=str(validated.get("schema_version") or "micro_plugin_dsl_v1"),
                    dsl_json=validated, dsl_hash=dsl_hash,
                    prompt_summary=str(payload.get("prompt_summary") or ""),
                )
            except IntegrityError:
                _error("PLUGIN_KEY_CONFLICT", "plugin_key 已存在", 409)
            _audit(info, "MICRO_PLUGIN_CREATED", plugin, {
                "plugin_key": plugin.plugin_key, "version": 1, "dsl_hash": dsl_hash,
                "scope_level": plugin.scope_level,
            })
            return _to_dict(plugin, viewer_info=info)
        new_key = str(payload.get("plugin_key") or existing.plugin_key).strip()[:80]
        if not new_key:
            _error("INVALID_REQUEST_422", "plugin_key 不能为空", 422)
        if MicroPluginDefinition.objects.filter(plugin_key=new_key).exclude(
            plugin_id=existing.plugin_id,
        ).exists():
            _error("PLUGIN_KEY_CONFLICT", "plugin_key 已存在", 409)
        existing.plugin_key = new_key
        existing.name = str(payload.get("name") or existing.name).strip()[:120]
        if "description" in payload:
            existing.description = str(payload.get("description") or "")
        existing.department_code = _department_for(info, payload, existing)
        if "prompt_summary" in payload:
            existing.prompt_summary = str(payload.get("prompt_summary") or "")
        existing.dsl_schema_version = str(validated.get("schema_version") or "micro_plugin_dsl_v1")
        existing.dsl_json = validated
        existing.dsl_hash = dsl_hash
        existing.scope_level = "PRIVATE"
        existing.approved_by = ""
        existing.approved_at = None
        existing.version = int(existing.version) + 1
        existing.save(update_fields=list(_EDIT_FIELDS))
        _audit(info, "MICRO_PLUGIN_UPDATED", existing, {
            "plugin_key": existing.plugin_key, "version": int(existing.version),
            "dsl_hash": dsl_hash, "scope_level": "PRIVATE", "approval_reset": True,
        })
        return _to_dict(existing, viewer_info=info)


def list_visible_plugins(actor) -> list[dict]:
    info = _actor(actor)
    rows = MicroPluginDefinition.objects.all().order_by("-updated_at", "plugin_key")
    return [_to_dict(row, viewer_info=info) for row in rows if _can_view(info, row)]


def get_plugin(actor, plugin_id) -> dict:
    info = _actor(actor)
    return _to_dict(_visible_or_403(info, _get(plugin_id)), viewer_info=info)


def preview_plugin_synthetic(actor, *, plugin_id=None, dsl_json=None) -> dict:
    info = _actor(actor)
    plugin = _visible_or_403(info, _get(plugin_id)) if plugin_id is not None else None
    raw_dsl = plugin.dsl_json if plugin is not None else dsl_json
    if raw_dsl is None:
        _error("INVALID_REQUEST_422", "需要 plugin_id 或 dsl_json", 422)
    validated = validate_plugin_dsl(raw_dsl)
    start = time.perf_counter()
    try:
        result = execute_dsl(validated, copy.deepcopy(SYNTHETIC_PATIENT_SAMPLE))
    except DomainError as exc:
        if plugin is not None:
            MicroPluginAuditRun.objects.create(
                plugin=plugin, plugin_version=int(plugin.version), actor_id=info["id"],
                actor_role=info["role"], department_code=info["department_code"],
                mode="SYNTHETIC_PREVIEW", status="FAILED",
                duration_ms=round((time.perf_counter() - start) * 1000.0, 3),
                input_digest=_dsl_hash(validated), error_code=exc.code[:64],
            )
        raise
    payload = {
        "used_synthetic_only": True,
        "synthetic_patient_id": SYNTHETIC_PATIENT_SAMPLE["patient"]["patient_id"],
        "dsl_hash": _dsl_hash(validated), **result,
    }
    if plugin is not None:
        run = MicroPluginAuditRun.objects.create(
            plugin=plugin, plugin_version=int(plugin.version), actor_id=info["id"],
            actor_role=info["role"], department_code=info["department_code"],
            mode="SYNTHETIC_PREVIEW", status="SUCCEEDED",
            duration_ms=float(result.get("duration_ms") or 0.0),
            input_digest=_dsl_hash(validated),
            output_digest=_dsl_hash(result),
        )
        payload.update({"plugin_id": str(plugin.plugin_id), "run_id": str(run.run_id)})
    return payload


def execute_plugin_in_sandbox(actor, plugin_id, *, clinical_context: dict,
                              patient_id: str, encounter_id: str) -> dict:
    info = _actor(actor)
    plugin = _visible_or_403(info, _get(plugin_id))
    if plugin.status != "ACTIVE":
        MicroPluginAuditRun.objects.create(
            plugin=plugin, plugin_version=int(plugin.version), actor_id=info["id"],
            actor_role=info["role"], department_code=info["department_code"],
            mode="CLINICAL_RUN", patient_id=str(patient_id or ""),
            encounter_id=str(encounter_id or ""), status="BLOCKED",
            error_code="PLUGIN_TRIPPED",
        )
        _error("PLUGIN_TRIPPED", "微插件已熔断或停用，禁止执行", 409)
    start = time.perf_counter()
    input_digest = _dsl_hash({
        "patient_id": str(patient_id or ""), "encounter_id": str(encounter_id or ""),
        "context": clinical_context if isinstance(clinical_context, dict) else {},
    })
    try:
        result = execute_dsl(
            plugin.dsl_json, clinical_context if isinstance(clinical_context, dict) else {},
        )
    except DomainError as exc:
        MicroPluginAuditRun.objects.create(
            plugin=plugin, plugin_version=int(plugin.version), actor_id=info["id"],
            actor_role=info["role"], department_code=info["department_code"],
            mode="CLINICAL_RUN", patient_id=str(patient_id or ""),
            encounter_id=str(encounter_id or ""), status="FAILED",
            duration_ms=round((time.perf_counter() - start) * 1000.0, 3),
            input_digest=input_digest, error_code=str(exc.code)[:64],
        )
        raise
    duration = round((time.perf_counter() - start) * 1000.0, 3)
    run = MicroPluginAuditRun.objects.create(
        plugin=plugin, plugin_version=int(plugin.version), actor_id=info["id"],
        actor_role=info["role"], department_code=info["department_code"],
        mode="CLINICAL_RUN", patient_id=str(patient_id or ""),
        encounter_id=str(encounter_id or ""), status="SUCCEEDED",
        duration_ms=duration, input_digest=input_digest, output_digest=_dsl_hash(result),
    )
    _audit(info, "MICRO_PLUGIN_CLINICAL_RUN", plugin, {
        "run_id": str(run.run_id), "plugin_key": plugin.plugin_key,
        "plugin_version": int(plugin.version), "patient_id": str(patient_id or ""),
        "encounter_id": str(encounter_id or ""), "status": "SUCCEEDED",
    })
    return {
        "plugin_id": str(plugin.plugin_id), "plugin_key": plugin.plugin_key,
        "plugin_version": int(plugin.version), "scope_level": plugin.scope_level,
        "patient_id": str(patient_id or ""), "encounter_id": str(encounter_id or ""),
        "run_id": str(run.run_id), "dsl_hash": plugin.dsl_hash, **result,
    }


def promote_plugin(actor, plugin_id, *, target_scope: str,
                   expected_version=None, expected_dsl_hash=None) -> dict:
    info = _actor(actor)
    with transaction.atomic():
        plugin = _locked_plugin(plugin_id)
        if (expected_version is None or isinstance(expected_version, bool)
                or not isinstance(expected_version, int) or expected_version <= 0):
            _error("PLUGIN_VERSION_REQUIRED", "升级必须提供正整数 expected_version", 422)
        if plugin.status != "ACTIVE":
            _error("PLUGIN_TRIPPED", "微插件已熔断或停用，禁止升级", 409)
        _check_expected(plugin, expected_version, expected_dsl_hash)
        target = str(target_scope or "").strip().upper()
        if target not in SCOPE_ORDER:
            _error("INVALID_REQUEST_422", "目标共享级别无效", 422)
        current = plugin.scope_level
        if target == "DEPT_SHARED":
            if current != "PRIVATE":
                _error("PLUGIN_SCOPE_INVALID", "仅 PRIVATE 插件可升级为科室共享", 409)
            same_dept = bool(
                plugin.department_code and info["department_code"] == plugin.department_code
            )
            if not _is_admin(info) and not (
                info["role"] in PROMOTE_DEPT_ROLES and same_dept
            ):
                _error("FORBIDDEN_403", "无权跨科或越权升级为科室共享", 403)
        elif target == "HOSPITAL_APPROVED":
            if current != "DEPT_SHARED":
                _error("PLUGIN_SCOPE_INVALID", "仅 DEPT_SHARED 插件可升级为全院认证", 409)
            if not _is_admin(info):
                _error("FORBIDDEN_403", "仅管理员可批准全院认证", 403)
        else:
            _error("PLUGIN_SCOPE_INVALID", "不支持降级或同级升级", 409)
        plugin.scope_level = target
        plugin.approved_by = info["id"]
        plugin.approved_at = timezone.now()
        plugin.save(update_fields=["scope_level", "approved_by", "approved_at", "updated_at"])
        _audit(info, "MICRO_PLUGIN_PROMOTED", plugin, {
            "plugin_key": plugin.plugin_key, "from_scope": current, "to_scope": target,
            "version": int(plugin.version), "approved_by": info["id"],
        })
        return _to_dict(plugin, viewer_info=info)


def trip_plugin(actor, plugin_id, *, reason: str) -> dict:
    info = _actor(actor)
    with transaction.atomic():
        plugin = _locked_plugin(plugin_id)
        if not (_is_admin(info) or _is_owner(info, plugin)):
            _error("FORBIDDEN_403", "仅所有者或管理员可熔断微插件", 403)
        text = str(reason or "").strip() or "手动熔断"
        plugin.status = "TRIPPED"
        plugin.tripped_by = info["id"]
        plugin.tripped_reason = text[:500]
        plugin.tripped_at = timezone.now()
        plugin.save(update_fields=[
            "status", "tripped_by", "tripped_reason", "tripped_at", "updated_at",
        ])
        _audit(info, "MICRO_PLUGIN_TRIPPED", plugin, {
            "plugin_key": plugin.plugin_key, "reason": plugin.tripped_reason,
            "version": int(plugin.version),
        })
        return _to_dict(plugin, viewer_info=info)


def restore_plugin(actor, plugin_id) -> dict:
    info = _actor(actor)
    with transaction.atomic():
        plugin = _locked_plugin(plugin_id)
        if not _is_admin(info):
            _error("FORBIDDEN_403", "仅管理员可恢复微插件", 403)
        previous = plugin.status
        plugin.status = "ACTIVE"
        plugin.tripped_by = ""
        plugin.tripped_reason = ""
        plugin.tripped_at = None
        plugin.save(update_fields=[
            "status", "tripped_by", "tripped_reason", "tripped_at", "updated_at",
        ])
        _audit(info, "MICRO_PLUGIN_RESTORED", plugin, {
            "plugin_key": plugin.plugin_key, "previous_status": previous,
            "restored_by": info["id"],
        })
        return _to_dict(plugin, viewer_info=info)


def _parse_run_uuid(run_id):
    try:
        return UUID(str(run_id))
    except (TypeError, ValueError, AttributeError):
        _error("PLUGIN_RUN_REQUIRED", "必须提供有效的运行凭据 run_id", 422)


def verify_plugin_for_draft_apply(actor, plugin_id, *, run_id=None, patient_id="",
                                  encounter_id="", action_type="", expected_version=None,
                                  lock_plugin=True) -> dict:
    info = _actor(actor)
    run_uuid = _parse_run_uuid(run_id)
    with transaction.atomic():
        plugin = _locked_plugin(plugin_id) if lock_plugin else _get(plugin_id)
        _visible_or_403(info, plugin)
        if plugin.status != "ACTIVE":
            _error("PLUGIN_TRIPPED", "微插件已熔断或停用，禁止应用草稿", 409)
        if expected_version is not None:
            _check_expected(plugin, expected_version, code="PLUGIN_VERSION_MISMATCH")
        run = MicroPluginAuditRun.objects.filter(run_id=run_uuid).first()
        valid_run = bool(
            run is not None
            and str(run.plugin_id) == str(plugin.plugin_id)
            and run.mode == "CLINICAL_RUN" and run.status == "SUCCEEDED"
            and str(run.actor_id) == info["id"]
            and str(run.patient_id or "") == str(patient_id or "")
            and str(run.encounter_id or "") == str(encounter_id or "")
            and int(run.plugin_version) == int(plugin.version)
        )
        if not valid_run:
            if run is not None and int(run.plugin_version) != int(plugin.version):
                _error("PLUGIN_VERSION_MISMATCH", "运行凭据版本与当前插件版本不一致，请重新运行", 409)
            _error("PLUGIN_RUN_INVALID", "运行凭据无效或与当前操作者/患者/就诊不匹配", 409)
        action = str(action_type or "").strip()
        dsl = plugin.dsl_json if isinstance(plugin.dsl_json, dict) else {}
        raw_templates = dsl.get("draft_templates")
        templates = raw_templates if isinstance(raw_templates, list) else []
        matched = [
            item for item in templates
            if isinstance(item, dict) and str(item.get("action_type") or "").strip() == action
        ]
        if not action or not matched:
            _error("PLUGIN_TEMPLATE_NOT_FOUND", "未找到匹配的已审草稿模板", 400)
        return _to_dict(plugin, viewer_info=info)


def record_plugin_draft_apply_audit(actor, plugin_id, *, patient_id: str, encounter_id: str,
                                    action_type: str, status: str, error_code: str = "",
                                    output_digest: str = "") -> dict:
    info = _actor(actor)
    plugin = _get(plugin_id)
    run_status = str(status or "").upper()
    if run_status not in {"SUCCEEDED", "BLOCKED", "FAILED"}:
        run_status = "FAILED"
    input_digest = _dsl_hash({
        "action_type": str(action_type or ""), "patient_id": str(patient_id or ""),
        "encounter_id": str(encounter_id or ""),
    })
    run = MicroPluginAuditRun.objects.create(
        plugin=plugin, plugin_version=int(plugin.version), actor_id=info["id"],
        actor_role=info["role"], department_code=info["department_code"],
        mode="DRAFT_APPLY", patient_id=str(patient_id or "")[:64],
        encounter_id=str(encounter_id or "")[:64], status=run_status,
        input_digest=input_digest, output_digest=str(output_digest or "")[:64],
        error_code=str(error_code or "")[:64],
    )
    return {
        "run_id": str(run.run_id), "status": run_status,
        "plugin_id": str(plugin.plugin_id),
    }


def ensure_demo_cardiology_plugin(*, owner_id="system", owner_name="系统种子",
                                  department_code="CARD") -> dict:
    existing = MicroPluginDefinition.objects.filter(plugin_key=DEMO_PLUGIN_KEY).first()
    if existing is not None:
        return _to_dict(existing)
    dsl = validate_plugin_dsl(copy.deepcopy(DEMO_CARDIOLOGY_PLUGIN_DSL))
    now = timezone.now()
    plugin = MicroPluginDefinition.objects.create(
        plugin_key=DEMO_PLUGIN_KEY, name=DEMO_PLUGIN_NAME,
        description="合成脱敏示范插件：汇总 K+/BNP/CR 趋势并生成候选草稿动作。",
        scope_level="HOSPITAL_APPROVED", department_code=department_code,
        owner_id=str(owner_id), owner_name=str(owner_name), version=1, status="ACTIVE",
        dsl_schema_version=str(dsl.get("schema_version") or "micro_plugin_dsl_v1"),
        dsl_json=dsl, dsl_hash=_dsl_hash(dsl),
        prompt_summary="系统种子内置心内科检验趋势示范插件",
        approved_by=str(owner_id), approved_at=now,
    )
    try:
        kernel.record_audit(
            actor_id=str(owner_id), actor_name=str(owner_name), actor_role="system",
            action="MICRO_PLUGIN_SEEDED", resource_type="micro_plugin",
            resource_id=str(plugin.plugin_id),
            detail={"plugin_key": plugin.plugin_key, "scope_level": plugin.scope_level},
        )
    except Exception:
        pass
    return _to_dict(plugin)


__all__ = [
    "ADMIN_ROLES", "CLINICAL_ROLES", "DEMO_PLUGIN_KEY", "DEMO_PLUGIN_NAME",
    "PROMOTE_DEPT_ROLES", "SCOPE_ORDER", "create_or_update_plugin",
    "ensure_demo_cardiology_plugin", "execute_plugin_in_sandbox",
    "generate_plugin_draft", "get_plugin", "list_visible_plugins",
    "preview_plugin_synthetic", "promote_plugin",
    "record_plugin_draft_apply_audit", "restore_plugin", "trip_plugin",
    "verify_plugin_for_draft_apply",
]
