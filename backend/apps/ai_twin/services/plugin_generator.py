"""自然语言候选微插件 DSL 生成器与脱敏样例试跑辅助。"""

from __future__ import annotations

import copy
import re
from uuid import uuid4

from .plugin_common import actor_context, error
from .plugin_dsl import (
    DEMO_CARDIOLOGY_PLUGIN_DSL, SYNTHETIC_PATIENT_SAMPLE, execute_dsl,
    validate_plugin_dsl,
)


def sanitize_prompt(text: str) -> str:
    cleaned = re.sub(r"[<>]", " ", str(text or "")).strip()
    cleaned = re.sub(
        r"(?i)__\w+__|javascript:|eval\s*\(|exec\s*\(|<\s*script", " ", cleaned,
    )
    return re.sub(r"\s+", " ", cleaned)[:300]


INTENT_RULES = (
    ("metric:K", ("血钾", "高钾", "低钾", "钾")),
    ("risk:HYPERKALEMIA", ("高钾",)),
    ("metric:BNP", ("bnp", "心衰", "心功能", "利钠肽")),
    ("risk:HEART_FAILURE", ("心衰", "心功能")),
    ("metric:CR", ("肌酐", "肾功能", "肾", "cr")),
    ("risk:RENAL_WATCH", ("肌酐", "肾")),
    ("metric:GLU", ("血糖", "高血糖", "glu", "糖")),
    ("risk:HYPERGLYCEMIA", ("血糖", "高血糖")),
    ("intent:TREND", ("趋势", "变化")),
    ("intent:ALERT", ("预警", "风险", "提示", "超过", "高于", "大于")),
    ("intent:DRAFT", ("草稿", "病历", "医嘱", "预填")),
)


def extract_intent_tags(prompt: str) -> list[str]:
    """仅输出受控白名单标签，绝不保留医生输入的原始自由文本。"""
    lowered = str(prompt or "").lower()
    return [
        tag for tag, keywords in INTENT_RULES
        if any(word.lower() in lowered for word in keywords)
    ][:8]


def _threshold(prompt: str, default: float) -> float:
    match = re.search(r"(?:超过|高于|大于|>=|>|阈值|达到)\s*(\d+(?:\.\d+)?)", prompt)
    if match:
        try:
            value = float(match.group(1))
            if 0 < value < 100000:
                return value
        except ValueError:
            pass
    return default


def customize_dsl(prompt: str, department_code: str) -> tuple[dict, str]:
    dsl = copy.deepcopy(DEMO_CARDIOLOGY_PLUGIN_DSL)
    lowered = prompt.lower()
    title = "心内科检验趋势与风险提示"
    if any(word in lowered for word in ("血钾", "高钾", "钾")):
        title = "血钾趋势与高钾风险提示"
        limit = _threshold(prompt, 5.5)
        for alert in dsl["alerts"]:
            if alert.get("key") == "hyperkalemia":
                alert["when"] = (
                    f"get(latest(get(lab_trends, 'K', [])), 'value', 0) >= {limit:g}"
                )
                alert["message"] = f"最新血钾达到 {limit:g} mmol/L 及以上，需复核。"
    elif any(word in lowered for word in ("bnp", "心衰", "心功能")):
        title = "BNP 趋势与心衰风险提示"
        limit = _threshold(prompt, 300)
        for alert in dsl["alerts"]:
            if alert.get("key") == "bnp_elevated":
                alert["when"] = (
                    f"get(latest(get(lab_trends, 'BNP', [])), 'value', 0) > {limit:g}"
                )
                alert["message"] = f"BNP 超过 {limit:g} pg/mL，建议结合心功能评估。"
    elif any(word in lowered for word in ("肌酐", "肾", "cr")):
        title = "肾功能与肌酐趋势风险提示"
        limit = _threshold(prompt, 120)
        for alert in dsl["alerts"]:
            if alert.get("key") == "renal_watch":
                alert["when"] = (
                    f"get(latest(get(lab_trends, 'CR', [])), 'value', 0) > {limit:g}"
                )
                alert["message"] = f"肌酐超过 {limit:g} umol/L，注意肾功能变化。"
    if any(word in lowered for word in ("血糖", "glu", "糖")):
        title = "血糖与检验趋势风险提示"
        limit = _threshold(prompt, 11.1)
        dsl["metrics"].append({
            "key": "glu_latest", "title": "最新血糖",
            "expr": "get(latest(get(lab_trends, 'GLU', [])), 'value', 0)",
            "unit": "mmol/L", "precision": 1,
        })
        dsl["alerts"].append({
            "key": "hyperglycemia", "title": "血糖升高提示",
            "when": f"get(latest(get(lab_trends, 'GLU', [])), 'value', 0) > {limit:g}",
            "severity": "WARN",
            "message": f"血糖超过 {limit:g} mmol/L，请结合临床评估。",
        })
        dsl["widgets"][2]["metrics"] = ["K", "BNP", "CR", "GLU"]
        dsl["widgets"].append({
            "type": "metric_card", "id": "w_glu", "title": "最新血糖",
            "metric": "glu_latest",
        })
    dsl["title"] = title
    dsl["department_scope"] = str(department_code or "").strip() or "CARDIO"
    dsl["summary"] = (
        "基于SYNTHETIC_PATIENT_SAMPLE脱敏样例生成的候选微插件，仅含规则化指标与提示。"
    )
    return dsl, title


def generate_plugin_draft(
    actor, *, prompt: str, department_code="", name="", plugin_key="",
) -> dict:
    actor_context(actor)
    prompt_text = str(prompt or "").strip()
    if not prompt_text:
        error("INVALID_REQUEST_422", "prompt 不能为空", 422)
    if len(prompt_text) > 2000:
        error("INVALID_REQUEST_422", "prompt 过长", 422)
    dsl, derived_title = customize_dsl(prompt_text, department_code)
    validated = validate_plugin_dsl(dsl)
    title = str(name or derived_title).strip()[:120] or derived_title
    validated["title"] = title
    validated = validate_plugin_dsl(validated)
    key = str(plugin_key or "").strip()[:80] or f"micro_plugin_{uuid4().hex[:10]}"
    preview = execute_dsl(validated, copy.deepcopy(SYNTHETIC_PATIENT_SAMPLE))
    tags = extract_intent_tags(prompt_text) or ["intent:GENERIC_LAB_TREND"]
    summary = "结构化意图标签：" + ",".join(tags)
    return {
        "plugin_key": key, "name": title,
        "description": f"{title}（依据合成脱敏样例生成，不含真实患者信息）",
        "department_code": str(department_code or "").strip(),
        "dsl_json": validated, "synthetic_preview": preview,
        "prompt_summary": summary, "intent_tags": tags,
        "used_synthetic_only": True,
    }


__all__ = [
    "customize_dsl", "extract_intent_tags", "generate_plugin_draft", "sanitize_prompt",
]
