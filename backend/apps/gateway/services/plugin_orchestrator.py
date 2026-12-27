"""微插件 Gateway 组合根编排：实时鉴权、只读上下文组装、双点熔断与草稿落地。"""

from __future__ import annotations

import hashlib
from uuid import UUID, uuid4

from django.db import transaction

from apps.ai_twin import facade as ai_twin
from apps.diagnostics import facade as diagnostics
from apps.emr import facade as emr
from apps.orders_med import facade as orders
from dawn_his.exceptions import DomainError

from .patient_context import build_patient_context

_ORDER_KEYS = (
    "drug_code", "dose", "dose_unit", "route", "freq_code", "order_type",
    "start_at", "end_at", "min_interval_minutes", "window_seconds", "max_doses",
    "total_doses", "max_daily_dose", "prn_max_per_day", "indication_codes",
    "authorized_qty", "order_no",
)
_INPUT_NAMES = {"patient_context", "lab_trends", "active_orders", "allergies"}


def _scope_refs(data: dict) -> tuple[str, str]:
    encounter_id = data.get("encounter_id") or data.get("encounterId") or ""
    patient_id = data.get("patient_id") or data.get("patientId") or ""
    if not encounter_id and not patient_id:
        raise DomainError("INVALID_REQUEST_422", "需要 encounter_id 或 patient_id", 422)
    return str(encounter_id), str(patient_id)


def _require_run_id(data: dict) -> str:
    raw = data.get("run_id")
    if raw is None or not str(raw).strip():
        raise DomainError("PLUGIN_RUN_REQUIRED", "必须提供有效的运行凭据 run_id", 422)
    try:
        return str(UUID(str(raw)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise DomainError("PLUGIN_RUN_REQUIRED", "必须提供有效的运行凭据 run_id", 422) from exc


def _declared_inputs(dsl: dict) -> set[str]:
    raw = dsl.get("inputs") if isinstance(dsl, dict) else []
    names: set[str] = set()
    for item in raw if isinstance(raw, (list, tuple)) else []:
        if isinstance(item, str):
            name = item
        elif isinstance(item, dict):
            name = item.get("name") or item.get("type") or item.get("key")
        else:
            name = None
        if name in _INPUT_NAMES:
            names.add(name)
    return names


def _active_orders(actor, encounter_id: str) -> list:
    try:
        result = orders.list_orders(encounter_id, actor=actor) or {}
    except Exception:
        return []
    rows = result.get("orders") or result.get("items") or []
    return rows if isinstance(rows, list) else []


def run_plugin_with_context(actor, plugin_id, data: dict | None = None) -> dict:
    data = data if isinstance(data, dict) else {}
    encounter_id, patient_id = _scope_refs(data)
    # 始终先做实时患者/就诊权限校验，再按 DSL 声明裁剪只读上下文。
    patient_ctx = build_patient_context(
        actor, encounter_id=encounter_id or None, patient_id=patient_id or None,
    )
    enc_id = str(encounter_id or (patient_ctx.get("encounter") or {}).get("encounter_id") or "")
    if not enc_id:
        raise DomainError("INVALID_REQUEST_422", "未能解析有效就诊", 422)
    pid = str(patient_id or (patient_ctx.get("patient") or {}).get("patient_id") or "")
    plugin = ai_twin.get_plugin(actor, plugin_id)
    declared = _declared_inputs(plugin.get("dsl_json") or {})
    clinical_context: dict = {}
    if "patient_context" in declared:
        clinical_context["patient_context"] = patient_ctx
    if "lab_trends" in declared:
        trends = diagnostics.get_encounter_lab_trends(actor, enc_id)
        clinical_context["lab_trends"] = (
            trends.get("series") if isinstance(trends.get("series"), dict) else {}
        )
        clinical_context["lab_trends_meta"] = {
            "encounter_id": trends.get("encounter_id"),
            "window_hours": trends.get("window_hours"),
            "masked": bool(trends.get("masked")),
            "report_count": int(trends.get("report_count") or 0),
        }
    if "active_orders" in declared:
        clinical_context["active_orders"] = _active_orders(actor, enc_id)
    if "allergies" in declared:
        alerts = patient_ctx.get("alerts") if isinstance(patient_ctx.get("alerts"), dict) else {}
        clinical_context["allergies"] = alerts.get("allergies") or []
    result = ai_twin.execute_plugin_in_sandbox(
        actor, plugin_id, clinical_context=clinical_context,
        patient_id=pid, encounter_id=enc_id,
    )
    result["context_epoch_echo"] = str(
        data.get("context_epoch") or patient_ctx.get("generated_at") or ""
    )
    return result


def _find_template(plugin: dict, data: dict, action_type: str) -> dict:
    ref = (data.get("draft_id") or data.get("draft_key")
           or data.get("template_id") or data.get("draft_ref"))
    dsl = plugin.get("dsl_json") if isinstance(plugin.get("dsl_json"), dict) else {}
    templates = dsl.get("draft_templates")
    templates = templates if isinstance(templates, list) else []
    wanted = str(action_type or "").strip()
    if ref:
        for item in templates:
            if not isinstance(item, dict):
                continue
            refs = {str(item.get("id")), str(item.get("key")), str(item.get("code"))}
            if str(ref) in refs:
                if wanted and str(item.get("action_type") or "").strip() != wanted:
                    return {}
                return item
        return {}
    if not wanted:
        return {}
    for item in templates:
        if isinstance(item, dict) and str(item.get("action_type") or "").strip() == wanted:
            return item
    return {}


def _template_key(template: dict, action_type: str) -> str:
    return str(
        template.get("id") or template.get("key") or template.get("code") or action_type
    ).strip() or action_type


def _stable_idempotency_key(run_id: str, action_type: str, template_key: str) -> str:
    material = f"{run_id}|{action_type}|{template_key}".encode("utf-8")
    return "plugin-apply-" + hashlib.sha256(material).hexdigest()[:32]


def _draft_note(actor, encounter_id: str, ctx: dict, data: dict, template: dict,
                idempotency_key: str) -> dict:
    content = data.get("content_json")
    if content is None:
        content = data.get("content_jsonb")
    if content is None and isinstance(data.get("content"), dict):
        content = data.get("content")
    if content is None and isinstance(data.get("content"), str):
        content = {
            "chief_complaint": "微插件候选病历草稿",
            "assessment": data.get("content")[:500],
            "plan": "请医师人工复核后确认。",
        }
    if content is None:
        text = str(template.get("content") or template.get("body") or "").strip()
        content = {
            "chief_complaint": "微插件候选病历草稿",
            "assessment": (text or str(template.get("title") or "微插件草稿"))[:500],
            "plan": "请医师人工复核后确认。",
        }
    mode = str((ctx.get("encounter") or {}).get("encounter_type") or "").upper()
    default_type = {"INPATIENT": "PROGRESS", "EMERGENCY": "EMERGENCY"}.get(
        mode, "OUTPATIENT",
    )
    kwargs = {
        "content_json": content,
        "template_version": data.get("template_version", 1),
        "template_code": data.get("template_code"),
    }
    expected = data.get("note_expected_version", data.get("expected_note_version"))
    if expected is not None:
        kwargs["expected_version"] = expected
    if data.get("consult_id"):
        kwargs["consult_id"] = data.get("consult_id")
    return emr.save_note_draft(
        encounter_id, str(data.get("note_type") or default_type).strip().upper(),
        actor=actor, idempotency_key=idempotency_key, **kwargs,
    )


def _draft_order(actor, encounter_id: str, data: dict, template: dict,
                 idempotency_key: str) -> dict:
    merged = {}
    for key in ("params", "prefill", "order"):
        if isinstance(data.get(key), dict):
            merged.update(data[key])
    if isinstance(template.get("params"), dict):
        merged = {**template["params"], **merged}
    for key in _ORDER_KEYS:
        if data.get(key) is not None:
            merged[key] = data[key]
    drug_code = str(merged.get("drug_code") or "").strip()
    dose = merged.get("dose")
    if not drug_code or dose in (None, ""):
        raise DomainError("INVALID_REQUEST_422", "order_prefill 需要 drug_code 与 dose", 422)
    return orders.draft_order(
        encounter_id, drug_code, dose,
        dose_unit=str(merged.get("dose_unit") or "mg"),
        route=str(merged.get("route") or "PO"),
        freq_code=str(merged.get("freq_code") or "QD"),
        order_type=str(merged.get("order_type") or "DRUG"),
        start_at=merged.get("start_at"), end_at=merged.get("end_at"),
        min_interval_minutes=merged.get("min_interval_minutes") or 0,
        window_seconds=merged.get("window_seconds") or 0,
        max_doses=merged.get("max_doses"), total_doses=merged.get("total_doses"),
        max_daily_dose=merged.get("max_daily_dose") or 0,
        prn_max_per_day=merged.get("prn_max_per_day") or 0,
        indication_codes=merged.get("indication_codes"),
        authorized_qty=merged.get("authorized_qty"), order_no=merged.get("order_no"),
        actor=actor, idempotency_key=idempotency_key,
    )


def apply_plugin_draft(actor, plugin_id, data: dict | None = None) -> dict:
    data = data if isinstance(data, dict) else {}
    encounter_id, patient_id = _scope_refs(data)
    action_type = str(data.get("action_type") or "").strip()
    expected_version = data.get("expected_version")
    if expected_version is None:
        expected_version = data.get("plugin_version")
    run_id = _require_run_id(data)
    verified = None
    pid = str(patient_id or "")
    enc_id = str(encounter_id or "")
    try:
        with transaction.atomic():
            patient_ctx = build_patient_context(
                actor, encounter_id=encounter_id or None, patient_id=patient_id or None,
            )
            pid = str(patient_id or (patient_ctx.get("patient") or {}).get("patient_id") or "")
            enc_id = str(
                encounter_id or (patient_ctx.get("encounter") or {}).get("encounter_id") or ""
            )
            if not enc_id:
                raise DomainError("INVALID_REQUEST_422", "未能解析有效就诊", 422)
            verified = ai_twin.verify_plugin_for_draft_apply(
                actor, plugin_id, run_id=run_id, patient_id=pid,
                encounter_id=enc_id, action_type=action_type,
                expected_version=expected_version, lock_plugin=True,
            )
            template = _find_template(verified, data, action_type)
            if not template:
                raise DomainError(
                    "PLUGIN_TEMPLATE_NOT_FOUND", "未找到匹配的已审草稿模板", 400,
                )
            template_key = _template_key(template, action_type)
            key = _stable_idempotency_key(run_id, action_type, template_key)
            if action_type == "note_draft":
                applied = _draft_note(actor, enc_id, patient_ctx, data, template, key)
            elif action_type == "order_prefill":
                applied = _draft_order(actor, enc_id, data, template, key)
            else:
                raise DomainError("PLUGIN_TEMPLATE_NOT_FOUND", "未找到匹配的已审草稿模板", 400)
    except DomainError as exc:
        try:
            ai_twin.record_plugin_draft_apply_audit(
                actor, plugin_id, patient_id=pid or patient_id, encounter_id=enc_id or encounter_id,
                action_type=action_type or "unknown",
                status="BLOCKED" if exc.status_code == 409 else "FAILED",
                error_code=exc.code,
            )
        except Exception:
            pass
        raise
    digest = str(applied.get("note_id") or applied.get("order_id") or "")
    audit = ai_twin.record_plugin_draft_apply_audit(
        actor, plugin_id, patient_id=pid, encounter_id=enc_id,
        action_type=action_type, status="SUCCEEDED", output_digest=digest,
    )
    response = {
        "plugin_id": str(plugin_id), "plugin_version": int(verified.get("version") or 0),
        "action_type": action_type, "patient_id": pid, "encounter_id": enc_id,
        "status": "APPLIED", "audit": audit, "draft_audit": audit,
        "result": applied,
    }
    for name, value in applied.items():
        response.setdefault(name, value)
    return response


__all__ = ["apply_plugin_draft", "run_plugin_with_context"]
