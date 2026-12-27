"""面向 AI-Native 即插即用扩展的声明式 AI 插槽描述符注册表（只读）。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

AI_MODES: tuple[str, ...] = ("RULE_ONLY", "AI_SHADOW", "AI_HITL", "AI_AUTO")
HIGH_RISK_MAX_MODE = "AI_HITL"
HIGH_RISK_SLOT_KEYS: frozenset[str] = frozenset(
    {
        "emr.draft_assist",
        "pharmacy.pre_review",
        "triage.suggest",
        "diagnostics.critical_summary",
        "ops.schedule_optimize",
        "research.cohort_dsl",
    }
)


@dataclass(frozen=True)
class SlotDescriptor:
    slot_key: str
    display_name: str
    context_profile: str
    output_vocab: tuple[str, ...]
    rule_fallback_ref: str
    guardrail_chain: tuple[str, ...]
    max_allowed_mode: str = HIGH_RISK_MAX_MODE

    def __post_init__(self) -> None:
        if self.max_allowed_mode not in AI_MODES:
            raise ValueError(f"未知 AI 模式: {self.max_allowed_mode}")
        if self.slot_key in HIGH_RISK_SLOT_KEYS and self.max_allowed_mode != HIGH_RISK_MAX_MODE:
            raise ValueError(f"高危临床插槽 {self.slot_key} 模式上限必须为 {HIGH_RISK_MAX_MODE}")

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["output_vocab"] = list(self.output_vocab)
        data["guardrail_chain"] = list(self.guardrail_chain)
        return data


SLOT_DESCRIPTORS: dict[str, SlotDescriptor] = {
    descriptor.slot_key: descriptor
    for descriptor in (
        SlotDescriptor(
            slot_key="emr.draft_assist",
            display_name="病历草稿辅助",
            context_profile="encounter_clinical_context",
            output_vocab=("DRAFT_FIELD", "SUGGESTION", "EVIDENCE_REF"),
            rule_fallback_ref="emr_note_rules:v1",
            guardrail_chain=("GR_IDENTITY", "GR_PRIVACY", "GR_STATE", "GR_OUTPUT"),
            max_allowed_mode=HIGH_RISK_MAX_MODE,
        ),
        SlotDescriptor(
            slot_key="pharmacy.pre_review",
            display_name="处方预审",
            context_profile="prescription_medication_context",
            output_vocab=("REVIEW_DECISION", "FINDING", "DOSE_WARNING"),
            rule_fallback_ref="cpoe_safety_rules:v1",
            guardrail_chain=("GR_IDENTITY", "GR_DOSE", "GR_ALLERGY_SKIN", "GR_PRIVACY"),
            max_allowed_mode=HIGH_RISK_MAX_MODE,
        ),
        SlotDescriptor(
            slot_key="triage.suggest",
            display_name="预检分诊建议",
            context_profile="triage_vitals_complaint_context",
            output_vocab=("TRIAGE_LEVEL", "RED_FLAG", "EVIDENCE_REF"),
            rule_fallback_ref="triage_redflag_rules:v1",
            guardrail_chain=("GR_IDENTITY", "GR_PRIVACY", "GR_STATE"),
            max_allowed_mode=HIGH_RISK_MAX_MODE,
        ),
        SlotDescriptor(
            slot_key="diagnostics.critical_summary",
            display_name="危急值摘要",
            context_profile="critical_value_report_context",
            output_vocab=("CRITICAL_SUMMARY", "SEVERITY", "EVIDENCE_REF"),
            rule_fallback_ref="critical_value_rules:v1",
            guardrail_chain=("GR_IDENTITY", "GR_PRIVACY", "GR_REPORT", "GR_OUTPUT"),
            max_allowed_mode=HIGH_RISK_MAX_MODE,
        ),
        SlotDescriptor(
            slot_key="ops.schedule_optimize",
            display_name="排班优化建议",
            context_profile="operations_capacity_context",
            output_vocab=("SCHEDULE_SUGGESTION", "CAPACITY_DELTA", "EVIDENCE_REF"),
            rule_fallback_ref="ops_schedule_rules:v1",
            guardrail_chain=("GR_IDENTITY", "GR_PRIVACY", "GR_OUTPUT"),
            max_allowed_mode=HIGH_RISK_MAX_MODE,
        ),
        SlotDescriptor(
            slot_key="research.cohort_dsl",
            display_name="科研队列自然语言建队",
            context_profile="research_deidentified_context",
            output_vocab=("CRITERIA_DSL", "CONDITION", "CONFIDENCE"),
            rule_fallback_ref="research_dsl_rules:v1",
            guardrail_chain=("GR_IDENTITY", "GR_PRIVACY", "GR_OUTPUT"),
            max_allowed_mode=HIGH_RISK_MAX_MODE,
        ),
    )
}


SLOT_REGISTRY = SLOT_DESCRIPTORS
AI_SLOT_DESCRIPTORS = SLOT_DESCRIPTORS


def list_slot_descriptors() -> list[SlotDescriptor]:
    return list(SLOT_DESCRIPTORS.values())


def get_slot_descriptor(slot_key: str) -> SlotDescriptor | None:
    return SLOT_DESCRIPTORS.get(str(slot_key))


def serialize_slot_descriptors() -> list[dict[str, Any]]:
    return [descriptor.to_dict() for descriptor in SLOT_DESCRIPTORS.values()]
