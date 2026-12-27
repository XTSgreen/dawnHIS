"""
Dawn HIS 外部系统与本地大模型模拟器 (sim)

纯 Python + FastAPI / Uvicorn 实现的毫秒级低资源模拟网关，覆盖：
  1. OpenAI-Compatible 本地微调开源模型协议模拟（vLLM / Ollama / SGLang 协议一致）
  2. LIS 检验系统模拟器（含 HL7 v2.5.1 ORU^R01 报文与危急值）
  3. PACS 影像系统模拟器（DICOM 元数据 + 中文影像报告）
  4. 国家医保结算模拟网关（含防重复扣款对账状态机 UNKNOWN -> RECONCILED）

硬件约束：绝不加载真实大模型 / PyTorch / GPU 依赖，全部为规则引擎 + 结构化模板。
"""

import asyncio
import json
import random
import re
import time
import uuid
from collections import Counter, deque
from datetime import datetime
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

# =============================================================================
# 全局常量与状态
# =============================================================================

APP_VERSION = "2.0.0"

SERVICE_INFO = {
    "status": "ok",
    "service": "dawn-his-simulator",
    "capabilities": ["openai_mock", "lis", "pacs", "insurance"],
}

# 故障注入配置面板
CONFIG: dict[str, Any] = {
    "llm_fault_mode": "normal",          # normal | timeout | error_500 | slow
    "llm_latency_ms": 35,                # 正常响应延迟
    "insurance_fault_mode": "normal",    # normal | timeout_after_deduct
    # 以下为可选扩展参数，便于验收时缩短超时等待
    "llm_slow_latency_ms": 5000,         # "slow" 模式下的延迟
    "llm_timeout_sleep_s": 65,           # "timeout" 模式 sleep 秒数（超过客户端超时）
}
CONFIG_LOCK = asyncio.Lock()

LLM_FAULT_MODES = {"normal", "timeout", "error_500", "slow"}
INSURANCE_FAULT_MODES = {"normal", "timeout_after_deduct"}

# 最近 200 条交互记录（便于排查）
LOGS: deque = deque(maxlen=200)

# 领域内存存储
LIS_ORDERS: dict[str, dict[str, Any]] = {}
PACS_ORDERS: dict[str, dict[str, Any]] = {}
INSURANCE_SETTLEMENTS: dict[str, dict[str, Any]] = {}

# =============================================================================
# 暴露的本地微调模型列表
# =============================================================================

MODELS_CREATED = int(time.time())

LLM_MODELS = [
    {
        "id": "dawn-med-14b-ft",
        "object": "model",
        "created": MODELS_CREATED,
        "owned_by": "dawn-his",
        "description": "医院微调临床主模型（14B，基于 Qwen 系列 LoRA 微调）",
    },
    {
        "id": "dawn-triage-7b-ft",
        "object": "model",
        "created": MODELS_CREATED,
        "owned_by": "dawn-his",
        "description": "急诊分诊专用模型（7B）",
    },
    {
        "id": "dawn-ops-qwen-14b-ft",
        "object": "model",
        "created": MODELS_CREATED,
        "owned_by": "dawn-his",
        "description": "医院运营预测与供需调配模型（14B）",
    },
]

# =============================================================================
# 日志与工具函数
# =============================================================================


def now_iso() -> str:
    return datetime.now().isoformat(timespec="milliseconds")


def record(method: str, path: str, status: str, summary: str,
           detail: Any = None, category: str = "sim") -> dict[str, Any]:
    """记录一条交互日志（最新在前）。"""
    entry = {
        "ts": now_iso(),
        "category": category,
        "method": method,
        "path": path,
        "status": status,
        "summary": summary,
        "detail": detail,
    }
    LOGS.appendleft(entry)
    return entry


def estimate_tokens(text: str) -> int:
    """轻量 token 估算：CJK 字符 ≈ 1 token，ASCII 单词 ≈ 1 token。"""
    if not text:
        return 0
    cjk = len(re.findall(r"[\u4e00-\u9fff]", text))
    ascii_words = len(re.findall(r"[A-Za-z0-9_]+", text))
    return max(1, cjk + ascii_words)


def extract_json(text: str) -> Optional[dict[str, Any]]:
    """从字符串中提取首个 JSON 对象（容忍 markdown 代码块与前后缀文本）。"""
    if not text:
        return None
    t = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", t, re.DOTALL)
    if m:
        t = m.group(1).strip()
    try:
        obj = json.loads(t)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    start = t.find("{")
    if start == -1:
        return None
    depth, in_str, esc = 0, False, False
    for i in range(start, len(t)):
        c = t[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        else:
            if c == '"':
                in_str = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(t[start:i + 1])
                        if isinstance(obj, dict):
                            return obj
                    except Exception:
                        pass
                    break
    return None


def normalize_content(content: Any) -> str:
    """将 OpenAI message.content 归一化为纯文本字符串。"""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        parts = []
        for p in content:
            if isinstance(p, str):
                parts.append(p)
            elif isinstance(p, dict):
                parts.append(str(p.get("text") or p.get("content") or ""))
            else:
                parts.append(str(p))
        return "\n".join(parts)
    return str(content)


# =============================================================================
# Pydantic 请求模型
# =============================================================================


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")
    role: str = "user"
    content: Any = ""


class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    model: str = "dawn-med-14b-ft"
    messages: list[ChatMessage] = Field(default_factory=list)
    temperature: Optional[float] = None
    top_p: Optional[float] = None
    max_tokens: Optional[int] = None
    stream: bool = False


class SimConfigUpdate(BaseModel):
    model_config = ConfigDict(extra="allow")
    llm_fault_mode: Optional[str] = None
    llm_latency_ms: Optional[int] = None
    insurance_fault_mode: Optional[str] = None
    llm_slow_latency_ms: Optional[int] = None
    llm_timeout_sleep_s: Optional[int] = None


class LisOrderItem(BaseModel):
    model_config = ConfigDict(extra="allow")
    test_code: Optional[str] = None
    test_name: str
    specimen: Optional[str] = None


class LisOrderRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    patient: dict[str, Any] = Field(default_factory=dict)
    clinical_info: str = ""
    priority: str = "常规"           # 常规 | 急诊 | 危急
    force_critical: bool = False
    tests: list[LisOrderItem] = Field(default_factory=list)


class PacsOrderRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    patient: dict[str, Any] = Field(default_factory=dict)
    clinical_info: str = ""
    exam_type: str = "CT"             # CT | DR | US | ECG
    body_part: str = ""
    priority: str = "常规"


class InsuranceItem(BaseModel):
    model_config = ConfigDict(extra="allow")
    name: str = ""
    catalog_code: Optional[str] = None
    catalog_class: str = "甲类"       # 甲类 | 乙类 | 丙类 | 自费
    price: float = 0.0
    qty: float = 1.0
    amount: float = 0.0
    self_pay_ratio: Optional[float] = None   # 乙类先行自付比例


class InsuranceSettleRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    settle_no: str
    patient_name: str = ""
    id_card: str = ""
    insurance_type: str = "职工医保"  # 职工医保 | 居民医保 | 自费
    insurance_no: str = ""
    hospital_level: str = "三级"      # 三级 | 二级 | 一级
    total_amount: Optional[float] = None
    items: list[InsuranceItem] = Field(default_factory=list)
    personal_account_balance: Optional[float] = None
    simulate_timeout: bool = False


class InsuranceRefundRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    settle_no: str
    refund_reason: str = ""
    refund_amount: Optional[float] = None


# =============================================================================
# FastAPI 应用
# =============================================================================

app = FastAPI(
    title="Dawn HIS External Systems Simulator",
    version=APP_VERSION,
    description="医院外部系统与本地微调大模型轻量模拟器（LIS / PACS / 医保 / OpenAI 协议）",
)


@app.get("/")
def root():
    record("GET", "/", "200", "根路径", SERVICE_INFO)
    return {"service": "dawn-his-simulator", "version": APP_VERSION,
            "docs": "/docs", "health": "/health"}


# -----------------------------------------------------------------------------
# 健康检查
# -----------------------------------------------------------------------------

@app.get("/health")
def health():
    record("GET", "/health", "200", "健康检查", SERVICE_INFO)
    return SERVICE_INFO


# -----------------------------------------------------------------------------
# 故障注入控制面板
# -----------------------------------------------------------------------------

@app.get("/sim/config")
async def get_config():
    record("GET", "/sim/config", "200", "读取故障注入配置", dict(CONFIG))
    return dict(CONFIG)


@app.post("/sim/config")
async def set_config(update: SimConfigUpdate):
    async with CONFIG_LOCK:
        changes = {}
        if update.llm_fault_mode is not None:
            if update.llm_fault_mode not in LLM_FAULT_MODES:
                raise HTTPException(
                    status_code=400,
                    detail=f"llm_fault_mode 必须为 {sorted(LLM_FAULT_MODES)} 之一")
            CONFIG["llm_fault_mode"] = update.llm_fault_mode
            changes["llm_fault_mode"] = update.llm_fault_mode
        if update.llm_latency_ms is not None:
            if update.llm_latency_ms < 0:
                raise HTTPException(status_code=400, detail="llm_latency_ms 不能为负")
            CONFIG["llm_latency_ms"] = update.llm_latency_ms
            changes["llm_latency_ms"] = update.llm_latency_ms
        if update.insurance_fault_mode is not None:
            if update.insurance_fault_mode not in INSURANCE_FAULT_MODES:
                raise HTTPException(
                    status_code=400,
                    detail=f"insurance_fault_mode 必须为 {sorted(INSURANCE_FAULT_MODES)} 之一")
            CONFIG["insurance_fault_mode"] = update.insurance_fault_mode
            changes["insurance_fault_mode"] = update.insurance_fault_mode
        if update.llm_slow_latency_ms is not None:
            CONFIG["llm_slow_latency_ms"] = max(0, update.llm_slow_latency_ms)
            changes["llm_slow_latency_ms"] = CONFIG["llm_slow_latency_ms"]
        if update.llm_timeout_sleep_s is not None:
            CONFIG["llm_timeout_sleep_s"] = max(1, update.llm_timeout_sleep_s)
            changes["llm_timeout_sleep_s"] = CONFIG["llm_timeout_sleep_s"]
        record("POST", "/sim/config", "200", "更新故障注入配置", changes)
        return {"changed": changes, "config": dict(CONFIG)}


@app.get("/sim/logs")
def get_logs(limit: int = Query(default=50, ge=1, le=200)):
    data = list(LOGS)[:limit]
    record("GET", "/sim/logs", "200", f"返回最近 {len(data)} 条日志", None)
    return {"count": len(data), "logs": data}


# =============================================================================
# 1) OpenAI-Compatible 本地微调模型协议模拟
# =============================================================================


@app.get("/v1/models")
def list_models():
    record("GET", "/v1/models", "200", f"返回 {len(LLM_MODELS)} 个模型")
    return {"object": "list", "data": LLM_MODELS}


# 业务节点识别关键字（显式点分标识优先于中文关键词）
NODE_KEYWORDS: dict[str, list[str]] = {
    "triage.acuity_routing": ["triage.acuity_routing", "acuity_routing", "预检分诊", "分诊定级", "分诊"],
    "emr.note_structuring": ["emr.note_structuring", "note_structuring", "病历结构化", "病历草稿"],
    "cpoe.order_safety_audit": ["cpoe.order_safety_audit", "order_safety_audit", "医嘱安全审核", "医嘱审核"],
    "pharmacy.prescription_review": ["pharmacy.prescription_review", "prescription_review", "审方", "处方审核"],
    "ops.supply_demand_advisor": ["ops.supply_demand_advisor", "supply_demand_advisor", "供需调配", "供需建议"],
    "research.cohort_nl_builder": ["research.cohort_nl_builder", "cohort_nl_builder", "队列条件树", "自然语言队列"],
}

MODEL_DEFAULT_NODE = {
    "dawn-triage-7b-ft": "triage.acuity_routing",
    "dawn-ops-qwen-14b-ft": "ops.supply_demand_advisor",
    "dawn-med-14b-ft": "emr.note_structuring",
}


def detect_node(text: str, ctx: Optional[dict[str, Any]], model: str) -> str:
    """根据 messages 中的业务节点提示词 / JSON 上下文识别业务节点。"""
    lowered = text.lower()
    # 1. 显式 JSON 上下文字段
    if ctx:
        for key in ("node", "task", "task_type", "intent", "business_node", "scene"):
            v = ctx.get(key)
            if isinstance(v, str):
                vlow = v.lower()
                for node in NODE_KEYWORDS:
                    if node in vlow or vlow in node:
                        return node
                for node, kws in NODE_KEYWORDS.items():
                    if any(kw in vlow for kw in kws):
                        return node
    # 2. 文本中的点分标识
    for node in NODE_KEYWORDS:
        if node in lowered:
            return node
    # 3. 中文关键词回退
    for node, kws in NODE_KEYWORDS.items():
        for kw in kws:
            if kw in text:
                return node
    # 4. 依据模型默认
    return MODEL_DEFAULT_NODE.get(model, "emr.note_structuring")


@app.post("/v1/chat/completions")
async def chat_completions(payload: ChatCompletionRequest):
    """OpenAI Chat Completions 兼容接口，带故障注入（熔断降级验收）。"""
    path = "/v1/chat/completions"
    mode = CONFIG["llm_fault_mode"]
    model = payload.model or "dawn-med-14b-ft"

    # 严格区分 system 提示词模板与 user 业务正文：
    # - system 消息仅用于辅助判断 node 路由标识；
    # - 所有分诊/病历/医嘱等业务规则匹配只扫描 user 消息正文，
    #   绝不扫描 system 模板中的示例红旗词（如“胸痛/呼吸困难/青霉素”）。
    msgs = payload.messages or []
    system_parts: list[str] = []
    user_parts: list[str] = []
    for m in msgs:
        role = str(getattr(m, "role", "user") or "user").strip().lower()
        content = normalize_content(m.content)
        if role == "system":
            system_parts.append(content)
        elif role == "user":
            user_parts.append(content)
    system_text = "\n".join(system_parts)
    user_text = "\n".join(user_parts)

    ctx: Optional[dict[str, Any]] = None
    for m in msgs:
        role = str(getattr(m, "role", "user") or "user").strip().lower()
        if role != "user":
            continue
        ctx = extract_json(normalize_content(m.content))
        if ctx:
            break
    if ctx is None:
        for m in msgs:
            role = str(getattr(m, "role", "user") or "user").strip().lower()
            if role != "system":
                continue
            ctx = extract_json(normalize_content(m.content))
            if ctx:
                break

    node = detect_node(system_text + "\n" + user_text, ctx, model)
    record("POST", path, "pending", f"LLM 请求 model={model} node={node}", {
        "model": model, "node": node, "fault_mode": mode, "messages": len(msgs)})

    # --- 故障注入 ---
    if mode == "error_500":
        record("POST", path, "503", "LLM 故障注入 error_500 -> 返回 503",
               {"model": model, "node": node})
        raise HTTPException(status_code=503, detail={
            "error": {"message": "simulated local model server error", "type": "server_error"},
            "hint": "llm_fault_mode=error_500，医院侧应触发 AI 熔断降级到规则引擎",
        })
    if mode == "timeout":
        record("POST", path, "504", "LLM 故障注入 timeout -> sleep 超过客户端超时",
               {"model": model, "sleep_s": CONFIG["llm_timeout_sleep_s"]})
        await asyncio.sleep(CONFIG["llm_timeout_sleep_s"])
        # 睡醒后客户端早已超时；仍构造一个响应以结束请求（无害）
        return _chat_response(payload, node, user_text, ctx, timed_out=True)
    if mode == "slow":
        await asyncio.sleep(CONFIG["llm_slow_latency_ms"] / 1000.0)
    else:
        await asyncio.sleep(CONFIG["llm_latency_ms"] / 1000.0)

    return _chat_response(payload, node, user_text, ctx, timed_out=False)


def _chat_response(payload: ChatCompletionRequest, node: str,
                   full_text: str, ctx: Optional[dict[str, Any]],
                   timed_out: bool = False) -> dict[str, Any]:
    """构造 OpenAI 兼容的 chat.completion 响应。"""
    model = payload.model or "dawn-med-14b-ft"
    result = build_business_result(node, full_text, ctx)
    content = json.dumps(result, ensure_ascii=False, separators=(",", ":"))

    prompt_tokens = sum(estimate_tokens(normalize_content(m.content))
                        for m in (payload.messages or []))
    completion_tokens = estimate_tokens(content)
    total_tokens = prompt_tokens + completion_tokens

    response = {
        "id": "chatcmpl-" + uuid.uuid4().hex,
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens,
        },
    }
    record("POST", "/v1/chat/completions", "200",
           f"LLM 返回 node={node}" + (" (超时后兜底)" if timed_out else ""),
           {"model": model, "node": node, "usage": response["usage"]})
    return response


# =============================================================================
# 业务节点结果构建（规则引擎 + 结构化模板）
# =============================================================================


def build_business_result(node: str, text: str,
                          ctx: Optional[dict[str, Any]]) -> dict[str, Any]:
    """分发到对应业务节点。"""
    if node == "triage.acuity_routing":
        return build_triage(text, ctx)
    if node == "emr.note_structuring":
        return build_emr(text, ctx)
    if node == "cpoe.order_safety_audit":
        return build_cpoe(text, ctx)
    if node == "pharmacy.prescription_review":
        return build_pharmacy(text, ctx)
    if node == "ops.supply_demand_advisor":
        return build_ops(text, ctx)
    if node == "research.cohort_nl_builder":
        return build_cohort(text, ctx)
    return {
        "node": "generic",
        "model": "dawn-med-14b-ft",
        "message": "未识别到具体业务节点，已返回通用临床辅助结构化结果。",
        "suggested_nodes": list(NODE_KEYWORDS.keys()),
    }


# --- 分诊定级 triage.acuity_routing -----------------------------------------

TRIAGE_LEVELS = {
    1: "Ⅰ级（濒危，立即抢救）",
    2: "Ⅱ级（危重，15 分钟内）",
    3: "Ⅲ级（急症，30 分钟内）",
    4: "Ⅳ级（亚急症/非急症，可候诊）",
}

DEPT_KEYWORDS = {
    "心血管内科": ["胸痛", "胸闷", "心前区", "心梗", "心肌梗死", "冠心病", "心悸", "压榨"],
    "呼吸内科": ["咳嗽", "咳痰", "呼吸困难", "气促", "喘息", "咯血", "憋气"],
    "神经内科": ["头痛", "头晕", "意识障碍", "昏迷", "抽搐", "肢体无力", "偏瘫", "口角歪斜"],
    "消化内科": ["腹痛", "腹泻", "呕血", "黑便", "恶心", "呕吐"],
    "普外科": ["外伤", "腹部包块", "阑尾", "急腹症"],
    "发热门诊": ["发热", "高热", "发烧"],
    "急诊科": ["中毒", "溺水", "电击", "大出血", "休克"],
}


def _extract_vitals(text: str, ctx: Optional[dict[str, Any]]) -> dict[str, Any]:
    vitals: dict[str, Any] = {}
    if ctx:
        for k in ("vitals", "vital_signs", "体征"):
            if isinstance(ctx.get(k), dict):
                vitals.update(ctx[k])
        for k in ("temperature", "spo2", "sbp", "dbp", "heart_rate", "resp_rate"):
            if k in ctx:
                try:
                    vitals[k] = float(ctx[k])
                except (TypeError, ValueError):
                    pass
    merged = text

    def num(pattern: str) -> Optional[float]:
        m = re.search(pattern, merged)
        return float(m.group(1)) if m else None

    if "temperature" not in vitals:
        t = num(r"体温[:：]?\s*(\d{2}(?:\.\d)?)")
        if t is None:
            t = num(r"\bT\s*(\d{2}(?:\.\d)?)")
        if t is not None:
            vitals["temperature"] = t
    if "spo2" not in vitals:
        s = num(r"(?:血氧|SPO2|SpO2|氧饱和)[^\d]{0,4}(\d{1,3})")
        if s is not None:
            vitals["spo2"] = s
    if "sbp" not in vitals:
        m = re.search(r"血压[:：]?\s*(\d{2,3})\s*/\s*(\d{2,3})", merged)
        if m:
            vitals["sbp"] = float(m.group(1))
            vitals["dbp"] = float(m.group(2))
    if "heart_rate" not in vitals:
        h = num(r"(?:心率|脉搏|HR)[^\d]{0,4}(\d{2,3})")
        if h is not None:
            vitals["heart_rate"] = h
    if "resp_rate" not in vitals:
        r = num(r"(?:呼吸|RR)[^\d]{0,4}(\d{1,2})")
        if r is not None:
            vitals["resp_rate"] = r
    return vitals


def build_triage(text: str, ctx: Optional[dict[str, Any]]) -> dict[str, Any]:
    vitals = _extract_vitals(text, ctx)
    red_flags: list[str] = []
    level = 4

    chest = any(k in text for k in ["胸痛", "胸闷", "心前区", "心梗", "心肌梗死", "急性冠脉", "压榨"])
    dyspnea = any(k in text for k in ["呼吸困难", "气促", "喘息", "憋气", "气短"])
    fever = any(k in text for k in ["发热", "高热", "发烧"])
    unconscious = any(k in text for k in ["意识障碍", "昏迷", "呼之不应", "晕厥", "抽搐", "意识不清"])
    bleeding = any(k in text for k in ["大出血", "呕血", "咯血", "黑便", "出血不止"])

    spo2 = vitals.get("spo2")
    sbp = vitals.get("sbp")
    hr = vitals.get("heart_rate")
    temp = vitals.get("temperature")

    # 红色警示与分级
    if unconscious or bleeding or (spo2 is not None and spo2 < 85) or (sbp is not None and sbp < 70):
        level = 1
        red_flags.append("濒危征象：需立即进入抢救室")
    elif chest or (spo2 is not None and spo2 < 90) or (sbp is not None and sbp < 90):
        level = 2
        if chest:
            red_flags.append("胸痛疑似 ACS，建议 10 分钟内完成首份心电图")
        if spo2 is not None and spo2 < 90:
            red_flags.append(f"低氧血症（SpO2 {spo2}%），建议立即氧疗")
        if sbp is not None and sbp < 90:
            red_flags.append("低血压，警惕休克")
    elif (fever and temp is not None and temp >= 39.0) or dyspnea or (hr is not None and (hr > 120 or hr < 50)):
        level = 3
        if fever and temp is not None and temp >= 39.0:
            red_flags.append(f"高热 {temp}℃，建议退热并完善感染指标")
        if dyspnea:
            red_flags.append("呼吸困难，建议监测血氧")
        if hr is not None and (hr > 120 or hr < 50):
            red_flags.append(f"心率异常 {hr} 次/分")
    else:
        level = 4

    dept = "急诊科"
    for d, kws in DEPT_KEYWORDS.items():
        if any(k in text for k in kws):
            dept = d
            break
    if level == 1 and dept == "急诊科":
        dept = "急诊科（抢救区）"

    rationale_parts = []
    if chest:
        rationale_parts.append("主诉提示胸痛，需排除急性冠脉综合征（ACS）/主动脉夹层/肺栓塞")
    if dyspnea:
        rationale_parts.append("存在呼吸困难，需评估呼吸与循环功能")
    if fever:
        rationale_parts.append("存在发热，需排查感染性疾病")
    if not rationale_parts:
        rationale_parts.append("生命体征相对平稳，未发现明显危及生命的征象")

    return {
        "node": "triage.acuity_routing",
        "triage_level": level,
        "triage_label": TRIAGE_LEVELS[level],
        "recommended_department": dept,
        "red_flags": red_flags or ["暂无明确红色警示"],
        "vital_signs": vitals,
        "rationale": "；".join(rationale_parts) + "。",
        "disposition": {
            1: "立即进入抢救室，启动绿色通道",
            2: "15 分钟内完成评估，优先安排床位/检查",
            3: "30 分钟内接诊，密切观察病情变化",
            4: "常规候诊，动态复评（建议 2 小时复评）",
        }[level],
        "reassess_time_min": {1: 0, 2: 15, 3: 30, 4: 120}[level],
    }


# --- 病历结构化 emr.note_structuring ----------------------------------------

ICD10_HINTS = {
    "胸痛": "R07.4 胸痛（未特指）",
    "发热": "R50.9 发热（未特指）",
    "咳嗽": "R05 咳嗽",
    "高血压": "I10 原发性高血压",
    "糖尿病": "E11.9 2型糖尿病（未伴并发症）",
    "冠心病": "I25.1 动脉粥样硬化性心脏病",
    "肺炎": "J18.9 肺炎（未特指）",
    "腹泻": "A09 感染性胃肠炎",
    "头晕": "R42 头晕",
    "腹痛": "R10.4 腹痛（未特指）",
}


def build_emr(text: str, ctx: Optional[dict[str, Any]]) -> dict[str, Any]:
    chief = _strip_directives(text)[:80]
    if ctx and isinstance(ctx.get("chief_complaint"), str):
        chief = ctx["chief_complaint"]
    if not chief:
        chief = "患者未提供明确主诉"

    # 症状 -> ICD10 建议
    diagnosis_hints = [v for k, v in ICD10_HINTS.items() if k in text]
    if not diagnosis_hints:
        diagnosis_hints = ["Z00.0 一般健康体检（待进一步检查明确）"]

    # 现病史 / 查体草稿
    hpi = "患者本次因「" + chief + "」就诊，病程及诱因、缓解加重因素、伴随症状、诊治经过均需进一步完善采集。"
    if any(k in text for k in ["胸痛", "胸闷"]):
        hpi = "患者诉胸痛/胸闷，需明确疼痛性质、部位、放射、持续时间、诱发与缓解因素，追问有无大汗、恶心、呼吸困难等伴随症状，完善心电图与心肌标志物排除 ACS。"
    elif any(k in text for k in ["发热", "高热"]):
        hpi = "患者以发热为主诉，需明确热程、热峰、热型、有无畏寒寒战、咳嗽咳痰、尿路刺激征、皮疹等，完善血常规、CRP 等感染指标。"

    pe = "神志清楚，生命体征需进一步测量记录；心肺腹及神经系统查体待补充。"
    if "血压" in text:
        pe = "生命体征已记录；心肺听诊、腹部触诊及神经系统查体需按规范补充。"

    return {
        "node": "emr.note_structuring",
        "document_type": "门诊病历草稿",
        "chief_complaint": chief,
        "present_illness_history": hpi,
        "past_history": "既往史、过敏史、用药史待采集（若已知过敏史请补充）。",
        "physical_exam": pe,
        "preliminary_diagnosis": "待明确（建议结合辅助检查）",
        "icd10_suggestion": diagnosis_hints,
        "treatment_plan": [
            "完善相关辅助检查（血常规、生化、影像学等）",
            "根据检查结果制定诊疗方案",
            "告知病情并安排随访",
        ],
        "note": "本结果由本地微调模型生成，仅供临床参考，需医师审核确认。",
    }


# --- 医嘱安全审核 cpoe.order_safety_audit -----------------------------------

PENICILLIN_DRUGS = ["青霉素", "阿莫西林", "氨苄西林", "哌拉西林", "美洛西林", "阿洛西林",
                    "苯唑西林", "氯唑西林", "头孢", "阿莫西林克拉维酸钾"]

# 常见药品名（用于无结构化医嘱时从自然语言文本中回退识别）
COMMON_DRUGS = ["华法林", "阿司匹林", "拜阿司匹林", "氯吡格雷", "替格瑞洛", "阿莫西林",
                "氨苄西林", "哌拉西林", "头孢曲松", "头孢呋辛", "阿奇霉素", "左氧氟沙星",
                "二甲双胍", "硝苯地平", "氨氯地平", "布洛芬", "双氯芬酸", "塞来昔布",
                "对乙酰氨基酚", "地高辛", "呋塞米", "螺内酯", "胰岛素", "阿托伐他汀",
                "奥美拉唑", "蒙脱石散"]


def _strip_directives(text: str) -> str:
    """移除 messages 中的 "node=xxx" / "task=xxx" 等前置指令，保留纯业务文本。"""
    t = re.sub(r"(node|task|task_type|intent|business_node|scene)\s*=\s*[A-Za-z0-9_.\-]+", "", text)
    return t.strip(" ：:，,。;；\n")


def _extract_orders(text: str, ctx: Optional[dict[str, Any]]) -> list[dict[str, Any]]:
    if ctx:
        for k in ("orders", "order_list", "items", "prescriptions"):
            v = ctx.get(k)
            if isinstance(v, list):
                return [o if isinstance(o, dict) else {"name": str(o)} for o in v]
    # 无结构化医嘱时，从自然语言文本中回退识别常见药品名
    found = [{"name": d} for d in COMMON_DRUGS if d in text]
    return found


def _extract_allergies(text: str, ctx: Optional[dict[str, Any]]) -> list[str]:
    if ctx:
        a = ctx.get("allergies")
        if isinstance(a, list):
            return [str(x) for x in a]
        if isinstance(a, str):
            return [a]
    allergies = []
    if "青霉素过敏" in text or "青霉素过敏史" in text:
        allergies.append("青霉素")
    if "磺胺过敏" in text:
        allergies.append("磺胺")
    return allergies


def build_cpoe(text: str, ctx: Optional[dict[str, Any]]) -> dict[str, Any]:
    orders = _extract_orders(text, ctx)
    allergies = _extract_allergies(text, ctx)
    findings: list[dict[str, Any]] = []
    max_risk = "LOW"

    def raise_risk(risk: str) -> None:
        nonlocal max_risk
        order = {"LOW": 0, "MEDIUM": 1, "HIGH": 2, "CRITICAL": 3}
        if order[risk] > order[max_risk]:
            max_risk = risk

    drugs = [o.get("name") or o.get("drug_name") or o.get("item_name") or "" for o in orders]

    # 1. 过敏禁忌
    if any("青霉素" in a for a in allergies):
        for o in orders:
            name = o.get("name") or o.get("drug_name") or o.get("item_name") or ""
            if any(k in name for k in PENICILLIN_DRUGS):
                findings.append({
                    "risk": "CRITICAL", "type": "过敏禁忌",
                    "detail": f"患者存在青霉素类过敏史，医嘱「{name}」属于 β-内酰胺类，存在严重过敏反应风险，禁止使用。",
                })
                raise_risk("CRITICAL")

    # 2. 药物相互作用
    has_warfarin = any("华法林" in d for d in drugs)
    has_aspirin = any(("阿司匹林" in d) for d in drugs)
    if has_warfarin and has_aspirin:
        findings.append({
            "risk": "HIGH", "type": "药物相互作用",
            "detail": "华法林与阿司匹林联用显著增加出血风险（胃肠道/颅内出血），建议评估 INR 并考虑调整抗血小板或抗凝方案。",
        })
        raise_risk("HIGH")

    # 3. 超剂量 / 重复检验
    for o in orders:
        name = o.get("name") or o.get("drug_name") or o.get("item_name") or ""
        dose = o.get("dose") or o.get("dosage")
        if dose and isinstance(dose, str) and "g" in dose:
            try:
                val = float(re.sub(r"[^\d.]", "", dose))
                if "对乙酰氨基酚" in name and val > 4:
                    findings.append({"risk": "HIGH", "type": "超剂量",
                                     "detail": f"对乙酰氨基酚单次/日剂量 {dose} 超过安全上限，存在肝损伤风险。"})
                    raise_risk("HIGH")
            except ValueError:
                pass
    lab_names = [o.get("name") for o in orders
                 if (o.get("type") in ("lab", "检验") or "检验" in str(o.get("name", "")) or "测定" in str(o.get("name", "")))]
    dup = [k for k, v in Counter(lab_names).items() if v > 1]
    for d in dup:
        findings.append({"risk": "MEDIUM", "type": "重复检验",
                         "detail": f"检验项目「{d}」在本次医嘱中重复开具，建议合并以避免重复抽血与医保违规。"})
        raise_risk("MEDIUM")

    if not findings:
        findings.append({"risk": "LOW", "type": "通过",
                         "detail": "未发现明显的用药安全风险，建议按常规执行。"})

    return {
        "node": "cpoe.order_safety_audit",
        "risk_level": max_risk,
        "audit_summary": f"共审核 {len(orders) if orders else 0} 条医嘱，发现 {len([f for f in findings if f['risk'] != 'LOW'])} 条风险提示。",
        "findings": findings,
        "allergies_considered": allergies,
        "recommendation": (
            "存在 CRITICAL/HIGH 风险医嘱，建议立即阻断并联系医师确认" if max_risk in ("CRITICAL", "HIGH")
            else "存在 MEDIUM 风险，建议提示医师复核" if max_risk == "MEDIUM"
            else "医嘱安全审核通过"
        ),
    }


# --- 药房审方 pharmacy.prescription_review ----------------------------------

def build_pharmacy(text: str, ctx: Optional[dict[str, Any]]) -> dict[str, Any]:
    orders = _extract_orders(text, ctx)
    allergies = _extract_allergies(text, ctx)
    risks: list[dict[str, Any]] = []
    counseling: list[str] = []
    max_risk = "LOW"

    def raise_risk(risk: str) -> None:
        nonlocal max_risk
        order = {"LOW": 0, "MEDIUM": 1, "HIGH": 2, "CRITICAL": 3}
        if order[risk] > order[max_risk]:
            max_risk = risk

    for o in orders:
        name = o.get("name") or o.get("drug_name") or o.get("item_name") or ""
        if any("青霉素" in a for a in allergies) and any(k in name for k in PENICILLIN_DRUGS):
            risks.append({"risk": "CRITICAL", "detail": f"「{name}」与青霉素过敏史冲突，禁止调配"})
            raise_risk("CRITICAL")
        if "华法林" in name:
            counseling.append("华法林需定期监测 INR，注意绿叶蔬菜摄入稳定，避免自行增减剂量")
        if "阿司匹林" in name:
            counseling.append("阿司匹林建议餐后服用以减少胃肠道刺激")
        if any(k in name for k in ["硝苯地平", "氨氯地平"]):
            counseling.append("钙通道阻滞剂避免与葡萄柚同服")
        if any(k in name for k in ["二甲双胍"]):
            counseling.append("二甲双胍随餐服用可减轻胃肠道反应，造影检查前需停药")
        if any(k in name for k in ["头孢"]):
            counseling.append("服用头孢类期间及停药 7 日内严禁饮酒")
        if any(k in name for k in ["布洛芬", "双氯芬酸", "塞来昔布"]):
            counseling.append("非甾体抗炎药建议饭后服用，长期使用需监测肾功能")

    if not risks:
        risks.append({"risk": "LOW", "detail": "处方审核通过，可按处方调配"})
    if not counseling:
        counseling.append("请遵医嘱按时按量服用，出现不适及时就医")

    return {
        "node": "pharmacy.prescription_review",
        "risk_level": max_risk,
        "review_risks": risks,
        "medication_counseling": counseling,
        "conclusion": "审核通过，可发药" if max_risk == "LOW" else "存在风险，需药师与医师沟通后再发药",
    }


# --- 运营供需建议 ops.supply_demand_advisor ---------------------------------

def build_ops(text: str, ctx: Optional[dict[str, Any]]) -> dict[str, Any]:
    qlen = 0
    doctors = 0
    bed_occ = 0.0
    if ctx:
        for k in ("queue_length", "queue", "waiting", "排队人数"):
            if isinstance(ctx.get(k), (int, float)):
                qlen = int(ctx[k])
                break
        for k in ("on_duty_doctors", "doctors", "在岗医生"):
            if isinstance(ctx.get(k), (int, float)):
                doctors = int(ctx[k])
                break
        for k in ("bed_occupancy", "bed_occupancy_rate", "床位占用率"):
            v = ctx.get(k)
            if isinstance(v, (int, float)):
                bed_occ = float(v)
                break
    # 兜底从文本中解析
    m = re.search(r"(?:排队|候诊|等待)[^\d]{0,4}(\d+)", text)
    if m and not qlen:
        qlen = int(m.group(1))
    m = re.search(r"(?:在岗医生|医生)[^\d]{0,4}(\d+)\s*名?", text)
    if m and not doctors:
        doctors = int(m.group(1))
    m = re.search(r"(?:床位占用|占床)[^\d]{0,4}(\d{1,3})\s*%", text)
    if m and not bed_occ:
        bed_occ = float(m.group(1))

    suggestions: list[str] = []
    ratio = qlen / doctors if doctors > 0 else 999

    if ratio >= 8:
        suggestions.append("候诊/医生比达到 %.1f，建议增开 %d 个诊室并抽调医生支援" % (ratio, max(1, qlen // 8)))
    elif ratio >= 5:
        suggestions.append("候诊压力偏高（%.1f 人/医生），建议启动弹性排班或分流部分轻症到分诊护士" % ratio)
    if bed_occ >= 90:
        suggestions.append("床位占用率 %.0f%%，接近满负荷，建议启动入院预控并评估转科/出院评估" % bed_occ)
    elif bed_occ >= 75:
        suggestions.append("床位占用率 %.0f%%，建议预留缓冲床位并加快周转" % bed_occ)
    if doctors <= 0:
        suggestions.append("当前在岗医生为 0，需立即启动应急排班")
    if not suggestions:
        suggestions.append("当前供需相对平衡，建议维持现有排班并持续监测")

    return {
        "node": "ops.supply_demand_advisor",
        "metrics": {
            "queue_length": qlen,
            "on_duty_doctors": doctors,
            "bed_occupancy_rate": bed_occ,
            "queue_doctor_ratio": round(ratio, 1) if doctors else None,
        },
        "suggestions": suggestions,
        "forecast_hint": "预计未来 2 小时就诊量将维持高位，建议提前储备导诊与分诊人力。",
    }


# --- 科研自然语言转队列条件树 research.cohort_nl_builder ---------------------

DEPT_LIST = ["心血管内科", "呼吸内科", "神经内科", "消化内科", "肾内科", "内分泌科",
             "普外科", "骨科", "儿科", "妇产科", "急诊科", "ICU", "心内科"]

# 常见检验指标名（用于科研队列条件树中的指标条件识别）
LAB_ITEMS = ["血红蛋白", "血糖", "肌酐", "肌钙蛋白", "血钾", "血钠", "白细胞", "血小板",
             "CRP", "C反应蛋白", "ALT", "AST", "INR", "尿酸", "尿素氮", "白蛋白"]


def build_cohort(text: str, ctx: Optional[dict[str, Any]]) -> dict[str, Any]:
    nodes: list[dict[str, Any]] = []
    parsed_fields: list[str] = []

    # 1. 时间窗
    m = re.search(r"近\s*(\d+)\s*(小时|分钟|天|周|月|年)", text)
    if m:
        nodes.append({"field": "visit_time", "operator": "within_last",
                      "value": int(m.group(1)), "unit": m.group(2)})
        parsed_fields.append(f"时间窗：近{m.group(1)}{m.group(2)}")

    # 2. 科室
    dept = next((d for d in DEPT_LIST if d in text), None)
    if dept:
        nodes.append({"field": "visit_department", "operator": "=", "value": dept})
        parsed_fields.append(f"科室：{dept}")

    # 3. 诊断（或/且）
    m = re.search(r"诊断(?:为|是)?\s*([^，,。；;且和]+)", text)
    if m:
        seg = m.group(1)
        dxs = [d.strip("。的与和及 ") for d in re.split(r"或|或者|、", seg) if d.strip()]
        if len(dxs) == 1:
            nodes.append({"field": "diagnosis", "operator": "=", "value": dxs[0]})
        elif len(dxs) > 1:
            nodes.append({"logic": "OR", "conditions": [
                {"field": "diagnosis", "operator": "=", "value": d} for d in dxs]})
        parsed_fields.append(f"诊断：{' / '.join(dxs)}")

    # 4. 年龄
    m = re.search(r"年龄\s*(大于|小于|大于等于|小于等于|≥|≤|>|<|>=|<=|=)?\s*(\d+)\s*岁?", text)
    if m:
        op_map = {"大于": ">", "小于": "<", "大于等于": ">=", "小于等于": "<=",
                  "≥": ">=", "≤": "<=", ">": ">", "<": "<", ">=": ">=", "<=": "<=", "=": "="}
        op = op_map.get(m.group(1) or ">", ">")
        nodes.append({"field": "age", "operator": op, "value": int(m.group(2))})
        parsed_fields.append(f"年龄：{op}{m.group(2)} 岁")

    # 5. 性别
    m = re.search(r"(男|女)性", text)
    if m:
        nodes.append({"field": "gender", "operator": "=", "value": m.group(1)})
        parsed_fields.append(f"性别：{m.group(1)}性")

    # 6. 检验/指标（仅识别已知指标名，避免误匹配）
    for item in LAB_ITEMS:
        m = re.search(re.escape(item) + r"\s*(大于|小于|大于等于|小于等于|≥|≤|>|<|=)\s*([\d.]+)\s*(mmol/L|umol/L|ng/mL|g/L|mg/L|%)?", text)
        if m:
            op_map = {"大于": ">", "小于": "<", "大于等于": ">=", "小于等于": "<=",
                      "≥": ">=", "≤": "<=", ">": ">", "<": "<", ">=": ">=", "<=": "<=", "=": "="}
            op = op_map.get(m.group(1), ">")
            nodes.append({"field": "lab_result", "item": item,
                          "operator": op, "value": float(m.group(2)), "unit": m.group(3) or ""})
            parsed_fields.append(f"指标：{item}{op}{m.group(2)}{m.group(3) or ''}")
            break

    if not nodes:
        nodes.append({"field": "all_patients", "operator": "=", "value": True})
        parsed_fields.append("未解析出明确条件，默认纳入全部患者")

    root = {"logic": "AND", "conditions": nodes} if len(nodes) > 1 else nodes[0]

    return {
        "node": "research.cohort_nl_builder",
        "cohort_name": ctx.get("cohort_name") if ctx and isinstance(ctx.get("cohort_name"), str) else "自然语言队列",
        "original_text": _strip_directives(text),
        "parsed_fields": parsed_fields,
        "condition_tree": root,
        "estimated_icd10": [v for k, v in ICD10_HINTS.items() if k in text],
        "note": "条件树为规则解析结果，建议科研人员在科研平台复核后发布。",
    }


# =============================================================================
# 2) LIS 检验系统模拟器
# =============================================================================

# 检验项目 -> 指标（参考范围、正常值区间）
LIS_INDICATORS: dict[str, list[dict[str, Any]]] = {
    "血常规": [
        {"code": "WBC", "name": "白细胞计数", "unit": "10^9/L", "ref": "3.5-9.5", "lo": 3.5, "hi": 9.5},
        {"code": "NEUTP", "name": "中性粒细胞百分比", "unit": "%", "ref": "40-75", "lo": 40, "hi": 75},
        {"code": "LYMP", "name": "淋巴细胞百分比", "unit": "%", "ref": "20-50", "lo": 20, "hi": 50},
        {"code": "RBC", "name": "红细胞计数", "unit": "10^12/L", "ref": "4.3-5.8", "lo": 4.3, "hi": 5.8},
        {"code": "HGB", "name": "血红蛋白", "unit": "g/L", "ref": "130-175", "lo": 130, "hi": 175},
        {"code": "PLT", "name": "血小板计数", "unit": "10^9/L", "ref": "125-350", "lo": 125, "hi": 350},
    ],
    "心肌酶": [
        {"code": "CK", "name": "肌酸激酶", "unit": "U/L", "ref": "40-200", "lo": 40, "hi": 200},
        {"code": "CKMB", "name": "肌酸激酶同工酶MB", "unit": "U/L", "ref": "0-25", "lo": 0, "hi": 25},
        {"code": "LDH", "name": "乳酸脱氢酶", "unit": "U/L", "ref": "120-250", "lo": 120, "hi": 250},
    ],
    "肌钙蛋白": [
        {"code": "cTnI", "name": "肌钙蛋白I", "unit": "ng/mL", "ref": "0-0.04", "lo": 0.0, "hi": 0.04},
        {"code": "MYO", "name": "肌红蛋白", "unit": "ng/mL", "ref": "0-70", "lo": 0, "hi": 70},
    ],
    "肝功能": [
        {"code": "ALT", "name": "丙氨酸氨基转移酶", "unit": "U/L", "ref": "9-50", "lo": 9, "hi": 50},
        {"code": "AST", "name": "天门冬氨酸氨基转移酶", "unit": "U/L", "ref": "15-40", "lo": 15, "hi": 40},
        {"code": "TBIL", "name": "总胆红素", "unit": "umol/L", "ref": "3.4-17.1", "lo": 3.4, "hi": 17.1},
        {"code": "ALB", "name": "白蛋白", "unit": "g/L", "ref": "40-55", "lo": 40, "hi": 55},
    ],
    "肾功能": [
        {"code": "Cr", "name": "肌酐", "unit": "umol/L", "ref": "57-97", "lo": 57, "hi": 97},
        {"code": "BUN", "name": "尿素氮", "unit": "mmol/L", "ref": "3.1-8.0", "lo": 3.1, "hi": 8.0},
        {"code": "UA", "name": "尿酸", "unit": "umol/L", "ref": "208-428", "lo": 208, "hi": 428},
    ],
    "血糖": [
        {"code": "GLU", "name": "空腹血糖", "unit": "mmol/L", "ref": "3.9-6.1", "lo": 3.9, "hi": 6.1},
    ],
    "CRP": [
        {"code": "hsCRP", "name": "超敏C反应蛋白", "unit": "mg/L", "ref": "0-8", "lo": 0, "hi": 8},
    ],
    "电解质": [
        {"code": "K", "name": "血钾", "unit": "mmol/L", "ref": "3.5-5.3", "lo": 3.5, "hi": 5.3},
        {"code": "Na", "name": "血钠", "unit": "mmol/L", "ref": "137-147", "lo": 137, "hi": 147},
    ],
    "凝血": [
        {"code": "PT", "name": "凝血酶原时间", "unit": "s", "ref": "9.6-12.8", "lo": 9.6, "hi": 12.8},
        {"code": "APTT", "name": "活化部分凝血活酶时间", "unit": "s", "ref": "25-35", "lo": 25, "hi": 35},
        {"code": "INR", "name": "国际标准化比值", "unit": "", "ref": "0.8-1.2", "lo": 0.8, "hi": 1.2},
    ],
}

# 危急值阈值
CRITICAL_RULES = [
    ("cTnI", "H", 0.5, "肌钙蛋白I升高提示心肌损伤/梗死"),
    ("K", "H", 6.5, "高钾血症，存在心律失常风险"),
    ("K", "L", 2.8, "低钾血症，存在心律失常风险"),
    ("GLU", "H", 33.3, "血糖危急高值"),
    ("GLU", "L", 2.2, "低血糖危急值"),
    ("HGB", "L", 60, "重度贫血"),
    ("WBC", "H", 30, "白细胞危急高值"),
    ("WBC", "L", 1.5, "白细胞危急低值"),
    ("PLT", "L", 30, "血小板危急低值，出血风险"),
]

CHEST_PAIN_HINTS = ["胸痛", "胸闷", "心梗", "心肌梗死", "ACS", "急性冠脉", "心前区", "肌钙蛋白"]


def _match_test(test_name: str) -> Optional[str]:
    for key in LIS_INDICATORS:
        if key in test_name or test_name in key:
            return key
    # 别名
    alias = {"血常规": "血常规", "心肌酶": "心肌酶", "肌钙": "肌钙蛋白",
             "cTnI": "肌钙蛋白", "肝功": "肝功能", "肾功": "肾功能",
             "葡萄糖": "血糖", "c反应蛋白": "CRP", "C反应蛋白": "CRP"}
    low = test_name.lower()
    for k, v in alias.items():
        if k.lower() in low:
            return v
    return None


def generate_lis_results(order: dict[str, Any]) -> dict[str, Any]:
    clinical = order.get("clinical_info", "") + " " + json.dumps(order.get("patient", {}), ensure_ascii=False)
    force = bool(order.get("force_critical", False))
    critical_mode = force or any(k in clinical for k in CHEST_PAIN_HINTS)

    results: list[dict[str, Any]] = []
    matched_tests: list[str] = []
    for t in order.get("tests", []):
        key = _match_test(t.get("test_name", ""))
        if not key:
            continue
        matched_tests.append(t.get("test_name", ""))
        for ind in LIS_INDICATORS[key]:
            value = round(random.uniform(ind["lo"], ind["hi"]), 2)
            flag = "N"
            critical = False
            # 危急值：心梗指征下心肌酶谱升高
            if critical_mode and ind["code"] == "cTnI":
                value = 2.85
                flag = "H"
                critical = True
            elif critical_mode and ind["code"] == "CKMB":
                value = 48.5
                flag = "H"
                critical = True
            elif critical_mode and ind["code"] == "CK":
                value = 486.0
                flag = "H"
                critical = True
            elif critical_mode and ind["code"] == "MYO":
                value = 320.0
                flag = "H"
            # 常规危急值规则
            for code, direction, threshold, _msg in CRITICAL_RULES:
                if ind["code"] == code:
                    if direction == "H" and value > threshold:
                        flag, critical = "H", True
                    elif direction == "L" and value < threshold:
                        flag, critical = "L", True
            msg = None
            if critical:
                msg = f"{ind['name']} = {value} {ind['unit']} (CRITICAL)"
            results.append({
                "code": ind["code"],
                "name": ind["name"],
                "value": value,
                "unit": ind["unit"],
                "ref_range": ind["ref"],
                "flag": flag,      # H / L / N
                "critical": critical,
                "critical_message": msg,
            })

    # 若无匹配项目，兜底给出血常规
    if not results:
        matched_tests.append("血常规")
        for ind in LIS_INDICATORS["血常规"]:
            value = round(random.uniform(ind["lo"], ind["hi"]), 2)
            results.append({
                "code": ind["code"], "name": ind["name"], "value": value,
                "unit": ind["unit"], "ref_range": ind["ref"], "flag": "N",
                "critical": False, "critical_message": None,
            })

    return {
        "matched_tests": matched_tests,
        "critical_mode": critical_mode,
        "results": results,
        "has_critical": any(r["critical"] for r in results),
    }


def build_hl7_oru(order_id: str, order: dict[str, Any],
                  results: list[dict[str, Any]]) -> str:
    patient = order.get("patient", {})
    now = datetime.now().strftime("%Y%m%d%H%M%S")
    segs: list[str] = []
    segs.append(
        f"MSH|^~\\&|DAWN_LIS|DAWN_HIS|DAWN_LIS|DAWN_HIS|{now}||ORU^R01|{order_id}|P|2.5.1||||||UTF-8")
    segs.append(
        f"PID|1||{patient.get('mrn', '')}^^^MRN||{patient.get('name', '')}^^^^||{patient.get('dob', '')}|{patient.get('gender', '')}|||{patient.get('address', '')}")
    for i, t in enumerate(order.get("tests", []) or [{}], start=1):
        segs.append(
            f"OBR|{i}|{order_id}|{i}||{t.get('test_code', '')}^{t.get('test_name', '')}^L|||{now}|||||||||{order.get('clinical_info', '')}|||||||||||||||F")
        for j, r in enumerate(results, start=1):
            raw_flag = str(r.get("flag") or "N").strip().upper()
            if r.get("critical"):
                # 危急值必须输出 HH/LL，确保与 JSON critical=True 及 HL7 网关危急值识别一致
                if raw_flag in {"LL", "L"} or raw_flag.startswith("L"):
                    flag = "LL"
                elif raw_flag in {"HH", "H"} or raw_flag.startswith("H"):
                    flag = "HH"
                else:
                    flag = "HH"
                    try:
                        ref_match = re.match(
                            r"^\s*([-+]?\d+(?:\.\d+)?)\s*[-~]\s*([-+]?\d+(?:\.\d+)?)\s*$",
                            str(r.get("ref_range") or ""),
                        )
                        if ref_match and float(r.get("value")) < float(ref_match.group(1)):
                            flag = "LL"
                    except (TypeError, ValueError):
                        pass
            else:
                flag = {
                    "H": "H",
                    "L": "L",
                    "HH": "H",
                    "LL": "L",
                    "N": "N",
                }.get(raw_flag, "N")
            segs.append(
                f"OBX|{j}|NM|{r['code']}^{r['name']}^L||{r['value']}|{r['unit']}|{r['ref_range']}|{flag}|||F")
    return "\r".join(segs) + "\r"


@app.post("/lis/orders")
def lis_order(payload: LisOrderRequest):
    order_id = "LIS" + datetime.now().strftime("%Y%m%d%H%M%S") + str(random.randint(100, 999))
    order = payload.model_dump()
    order["order_id"] = order_id
    order["created_at"] = now_iso()
    data = generate_lis_results(order)
    order["_results"] = data
    LIS_ORDERS[order_id] = order
    record("POST", "/lis/orders", "200", f"LIS 检验申请单 {order_id}",
           {"tests": data["matched_tests"], "critical_mode": data["critical_mode"]})
    return {
        "order_id": order_id,
        "status": "RECEIVED",
        "tests": data["matched_tests"],
        "critical_mode": data["critical_mode"],
        "message": "检验申请单已接收，正在检验中，请稍后通过 /lis/results/{order_id} 查询结果",
    }


@app.get("/lis/results/{order_id}")
def lis_results(order_id: str):
    order = LIS_ORDERS.get(order_id)
    if not order:
        record("GET", f"/lis/results/{order_id}", "404", "LIS 结果不存在")
        raise HTTPException(status_code=404, detail="检验申请单不存在")
    data = order["_results"]
    results = data["results"]
    hl7 = build_hl7_oru(order_id, order, results)
    record("GET", f"/lis/results/{order_id}", "200", "LIS 返回检验结果",
           {"critical": data["has_critical"], "count": len(results)})
    return {
        "order_id": order_id,
        "status": "COMPLETED",
        "patient": order.get("patient", {}),
        "clinical_info": order.get("clinical_info", ""),
        "matched_tests": data["matched_tests"],
        "critical_mode": data["critical_mode"],
        "has_critical": data["has_critical"],
        "results": results,
        "hl7_oru_r01": hl7,
        "reported_at": now_iso(),
    }


# =============================================================================
# 3) PACS 影像系统模拟器
# =============================================================================

PACS_MODALITY = {
    "CT": "CT", "计算机断层": "CT", "CT扫描": "CT",
    "DR": "DR", "CR": "DR", "X光": "DR", "胸片": "DR", "摄片": "DR", "平片": "DR",
    "US": "US", "超声": "US", "B超": "US", "彩超": "US",
    "ECG": "ECG", "心电图": "ECG", "EKG": "ECG",
}

PACS_REPORTS: dict[str, dict[str, str]] = {
    "CT": {
        "胸部": {
            "findings": "两肺纹理清晰，未见明确实质性病灶；气管及主支气管通畅；纵隔居中，未见肿大淋巴结；双侧胸腔未见积液；心影不大。",
            "impression": "胸部CT平扫未见明确异常，建议结合临床。",
        },
        "头颅": {
            "findings": "脑实质内未见明确异常密度影；脑室系统形态正常；中线结构居中；颅骨未见明确骨折。",
            "impression": "头颅CT平扫未见明确异常。",
        },
    },
    "DR": {
        "胸部": {
            "findings": "两肺纹理增多增粗，未见明确实变影；心影形态大小正常；双膈面光整，肋膈角锐利。",
            "impression": "胸部正位片：两肺纹理增多，建议结合临床随访。",
        },
    },
    "US": {
        "腹部": {
            "findings": "肝脏形态大小正常，实质回声均匀；胆囊大小形态正常，壁光滑，腔内未见明确结石；胰腺、脾脏未见异常；双肾形态大小正常，集合系统无分离。",
            "impression": "腹部超声未见明确异常。",
        },
    },
    "ECG": {
        "心脏": {
            "findings": "窦性心律，心率约 78 次/分；PR 间期、QRS 时限正常；ST-T 未见明显异常改变。",
            "impression": "心电图未见明确异常。",
        },
    },
}

CHEST_CT_ABNORMAL = {
    "findings": "右肺上叶见磨玻璃样密度增高影，边界模糊，大小约 1.2cm；余肺野清晰；纵隔内见数枚小淋巴结；双侧胸腔未见积液。",
    "impression": "右肺上叶磨玻璃影，性质待定，建议结合临床、随访复查或进一步检查。",
}


def _pick_modality(exam_type: str) -> str:
    for k, v in PACS_MODALITY.items():
        if k in exam_type:
            return v
    return PACS_MODALITY.get(exam_type.upper(), "CT")


@app.post("/pacs/orders")
def pacs_order(payload: PacsOrderRequest):
    order_id = "PACS" + datetime.now().strftime("%Y%m%d%H%M%S") + str(random.randint(100, 999))
    modality = _pick_modality(payload.exam_type)
    study_uid = "2.25." + str(uuid.uuid4().int)
    series_uid = "2.25." + str(uuid.uuid4().int)
    sop_uid = "2.25." + str(uuid.uuid4().int)

    body_part = payload.body_part or ("胸部" if modality in ("CT", "DR") else "心脏" if modality == "ECG" else "腹部")
    rep = PACS_REPORTS.get(modality, {}).get(body_part)
    if not rep:
        rep = PACS_REPORTS.get(modality, {}).get("胸部") or {
            "findings": "检查部位未见明确异常，图像质量良好。",
            "impression": "未见明确异常，建议结合临床。",
        }
    # 胸部 CT + 胸痛/肺结节指征时给出异常报告
    if modality == "CT" and body_part == "胸部" and any(
            k in payload.clinical_info for k in ["胸痛", "胸闷", "结节", "肺结节", "磨玻璃"]):
        rep = CHEST_CT_ABNORMAL

    study = {
        "order_id": order_id,
        "study_instance_uid": study_uid,
        "series_instance_uid": series_uid,
        "sop_instance_uid": sop_uid,
        "accession_number": order_id,
        "modality": modality,
        "body_part": body_part,
        "study_description": f"{body_part}{modality}检查",
        "patient": payload.patient,
        "clinical_info": payload.clinical_info,
        "findings": rep["findings"],
        "impression": rep["impression"],
        "study_status": "COMPLETED",
        "created_at": now_iso(),
        "reported_at": now_iso(),
    }
    PACS_ORDERS[order_id] = study
    record("POST", "/pacs/orders", "200", f"PACS 检查申请 {order_id}",
           {"modality": modality, "body_part": body_part})
    return {
        "order_id": order_id,
        "status": "SCHEDULED",
        "modality": modality,
        "body_part": body_part,
        "message": "检查申请已受理，完成后请通过 /pacs/studies/{order_id} 获取报告",
    }


@app.get("/pacs/studies/{order_id}")
def pacs_study(order_id: str):
    study = PACS_ORDERS.get(order_id)
    if not study:
        record("GET", f"/pacs/studies/{order_id}", "404", "PACS 检查不存在")
        raise HTTPException(status_code=404, detail="检查申请单不存在")
    record("GET", f"/pacs/studies/{order_id}", "200",
           f"PACS 返回 {study['modality']} 报告")
    return study


# =============================================================================
# 4) 国家医保结算模拟网关
# =============================================================================

DEDUCTIBLE = {
    "三级": {"职工医保": 800.0, "居民医保": 1200.0},
    "二级": {"职工医保": 600.0, "居民医保": 800.0},
    "一级": {"职工医保": 300.0, "居民医保": 400.0},
}
RATIO = {
    "三级": {"职工医保": 0.85, "居民医保": 0.70},
    "二级": {"职工医保": 0.88, "居民医保": 0.78},
    "一级": {"职工医保": 0.92, "居民医保": 0.85},
}


def _money(x: float) -> float:
    return round(x, 2)


def compute_settlement(req: InsuranceSettleRequest) -> dict[str, Any]:
    items = req.items or []
    total = req.total_amount if req.total_amount is not None else sum(
        (i.amount if i.amount else i.price * i.qty) for i in items)
    total = _money(total)

    ins = req.insurance_type
    level = req.hospital_level if req.hospital_level in DEDUCTIBLE else "三级"

    if ins == "自费":
        return {
            "status": "SETTLED",
            "total_amount": total,
            "pool_payment": 0.0,          # 统筹基金支付
            "personal_account_payment": 0.0,  # 个人账户支付
            "self_pay": total,            # 个人自付
            "deductible": 0.0,
            "reimbursement_ratio": 0.0,
            "itemized": [{"name": i.name, "catalog_class": i.catalog_class,
                          "amount": _money(i.amount if i.amount else i.price * i.qty)} for i in items],
            "note": "自费患者，不纳入医保统筹报销",
        }

    pool_base = 0.0
    self_pay_before = 0.0
    itemized = []
    for i in items:
        amt = _money(i.amount if i.amount else i.price * i.qty)
        cls = i.catalog_class
        if cls == "甲类":
            pool_base += amt
            itemized.append({"name": i.name, "catalog_class": cls, "amount": amt, "pool_eligible": amt})
        elif cls == "乙类":
            ratio = i.self_pay_ratio if i.self_pay_ratio is not None else 0.10
            before = _money(amt * ratio)
            eligible = _money(amt * (1 - ratio))
            self_pay_before += before
            pool_base += eligible
            itemized.append({"name": i.name, "catalog_class": cls, "amount": amt,
                             "self_pay_ratio": ratio, "pool_eligible": eligible})
        else:  # 丙类 / 自费
            self_pay_before += amt
            itemized.append({"name": i.name, "catalog_class": cls, "amount": amt, "pool_eligible": 0.0})

    deductible = DEDUCTIBLE[level][ins] if ins in DEDUCTIBLE[level] else 800.0
    ratio = RATIO[level][ins] if ins in RATIO[level] else 0.85
    above = max(0.0, pool_base - deductible)
    pool_payment = _money(above * ratio)

    personal_account_payment = 0.0
    if ins == "职工医保":
        remaining_self = _money(total - pool_payment)
        balance = req.personal_account_balance
        if balance is None:
            balance = remaining_self
        personal_account_payment = _money(min(balance, remaining_self))

    self_pay = _money(total - pool_payment - personal_account_payment)

    return {
        "status": "SETTLED",
        "total_amount": total,
        "pool_payment": pool_payment,
        "personal_account_payment": personal_account_payment,
        "self_pay": self_pay,
        "self_pay_before": _money(self_pay_before),
        "deductible": deductible,
        "reimbursement_ratio": ratio,
        "insurance_type": ins,
        "hospital_level": level,
        "itemized": itemized,
        "note": "结算成功",
    }


def _settle_record(req: InsuranceSettleRequest) -> dict[str, Any]:
    result = compute_settlement(req)
    result["settle_no"] = req.settle_no
    result["external_tx_no"] = f"NHSA-{req.settle_no}"
    result["patient_name"] = req.patient_name
    result["id_card"] = req.id_card
    result["settled_at"] = now_iso()
    result["deducted_once"] = True
    result["history"] = [{"state": "SETTLED", "ts": now_iso()}]
    return result


@app.post("/insurance/settle")
async def insurance_settle(payload: InsuranceSettleRequest):
    """医保结算（幂等）。故障注入 timeout_after_deduct 时：先记录扣款成功，再返回 504。"""
    path = "/insurance/settle"
    fault = CONFIG["insurance_fault_mode"]
    simulate_timeout = payload.simulate_timeout or fault == "timeout_after_deduct"

    # 幂等：已结算过则直接回放，绝不复扣
    existing = INSURANCE_SETTLEMENTS.get(payload.settle_no)
    if existing:
        replay = dict(existing)
        replay["idempotent_replay"] = True
        replay["message"] = "该结算单号已结算成功，重复请求未发生二次扣款（幂等回放）"
        record("POST", path, "200", f"医保结算幂等回放 {payload.settle_no}", {"settle_no": payload.settle_no})
        return replay

    # 计算并记录扣款成功
    record_settle = _settle_record(payload)
    INSURANCE_SETTLEMENTS[payload.settle_no] = record_settle

    if simulate_timeout:
        record("POST", path, "504", f"医保结算扣款成功但回执超时 {payload.settle_no}",
               {"settle_no": payload.settle_no, "deducted": True,
                "hint": f"调用 GET /insurance/reconcile/{payload.settle_no} 对账恢复"})
        return JSONResponse(status_code=504, content={
            "error": "gateway timeout: 医保端已扣款成功，但医院端未收到结算回执",
            "settle_no": payload.settle_no,
            "state_hint": "医院侧应标记 UNKNOWN，并调用 /insurance/reconcile/{settle_no} 对账，避免重复扣款",
        })

    record("POST", path, "200", f"医保结算成功 {payload.settle_no}",
           {"settle_no": payload.settle_no, "pool_payment": record_settle["pool_payment"]})
    return record_settle


@app.get("/insurance/reconcile/{settle_no}")
def insurance_reconcile(settle_no: str):
    rec = INSURANCE_SETTLEMENTS.get(settle_no)
    if not rec:
        record("GET", f"/insurance/reconcile/{settle_no}", "404", "对账失败：结算单号不存在")
        raise HTTPException(status_code=404, detail="结算单号不存在，请核实")
    result = dict(rec)
    result["reconciled"] = True
    result["settle_status"] = rec.get("status", "SETTLED")
    result["message"] = ("对账成功：医保端确认已结算，未发生重复扣款。"
                         "医院侧状态机 UNKNOWN -> RECONCILED。")
    if "RECONCILED" not in [h["state"] for h in rec.get("history", [])]:
        rec["history"].append({"state": "RECONCILED", "ts": now_iso()})
    result["history"] = rec["history"]
    record("GET", f"/insurance/reconcile/{settle_no}", "200",
           f"医保对账成功 {settle_no}（防重复扣款）", {"settle_no": settle_no})
    return result


@app.post("/insurance/refund")
def insurance_refund(payload: InsuranceRefundRequest):
    rec = INSURANCE_SETTLEMENTS.get(payload.settle_no)
    if not rec:
        record("POST", "/insurance/refund", "404", "退费失败：结算单号不存在")
        raise HTTPException(status_code=404, detail="结算单号不存在，请核实")
    rec.setdefault("history", [])
    rec.setdefault("refunds", [])
    if not rec["refunds"] and isinstance(rec.get("refund"), dict):
        legacy_refund = dict(rec["refund"])
        legacy_refund.setdefault("refunds", [])
        legacy_refund.setdefault(
            "refund_tx_no",
            f"NHSA-REF-{payload.settle_no}-1",
        )
        rec["refunds"].append(legacy_refund)
    if rec.get("status") == "REFUNDED":
        refunded = dict(rec)
        last_refund = rec["refunds"][-1] if rec["refunds"] else rec.get("refund", {})
        if isinstance(last_refund, dict):
            refunded.update(last_refund)
        refunded["status"] = "REFUNDED"
        refunded["idempotent_replay"] = True
        refunded["message"] = "该结算单号已退费，重复请求未发生二次退费（幂等回放）"
        record("POST", "/insurance/refund", "200", f"医保退费幂等回放 {payload.settle_no}")
        return refunded

    total_amount = _money(rec.get("total_amount", 0.0))
    already_refunded = _money(
        sum(float(item.get("refund_amount", 0.0) or 0.0) for item in rec["refunds"])
    )
    remaining = _money(max(0.0, total_amount - already_refunded))
    if payload.refund_amount is not None:
        request_amount = _money(float(payload.refund_amount))
    else:
        request_amount = remaining
    if request_amount <= 0:
        raise HTTPException(status_code=400, detail="退费金额必须大于 0")
    if request_amount - remaining > 0.001:
        raise HTTPException(
            status_code=400,
            detail=f"退费金额 {request_amount} 超过可退余额 {remaining}",
        )
    new_total_refunded = _money(already_refunded + request_amount)
    new_status = (
        "REFUNDED"
        if new_total_refunded >= total_amount - 0.001
        else "PARTIAL_REFUNDED"
    )
    ratio = (request_amount / total_amount) if total_amount > 0 else 0.0
    refund_tx_no = f"NHSA-REF-{payload.settle_no}-{len(rec['refunds']) + 1}"
    refund = {
        "settle_no": payload.settle_no,
        "refund_tx_no": refund_tx_no,
        "refund_amount": request_amount,
        "total_refunded": new_total_refunded,
        "remaining_amount": _money(max(0.0, total_amount - new_total_refunded)),
        "refund_pool": _money(round(float(rec.get("pool_payment", 0.0)) * ratio, 2)),
        "refund_personal_account": _money(
            round(float(rec.get("personal_account_payment", 0.0)) * ratio, 2)
        ),
        "refund_self_pay": _money(round(float(rec.get("self_pay", 0.0)) * ratio, 2)),
        "refund_reason": payload.refund_reason or "患者退费",
        "refunded_at": now_iso(),
        "status": new_status,
    }
    rec["refunds"].append(refund)
    rec["status"] = new_status
    rec["refund"] = refund
    rec["history"].append({"state": new_status, "ts": now_iso()})
    record(
        "POST",
        "/insurance/refund",
        "200",
        f"医保退费成功 {payload.settle_no}（{new_status}）",
        {
            "settle_no": payload.settle_no,
            "refund_tx_no": refund_tx_no,
            "refund_amount": refund["refund_amount"],
            "status": new_status,
        },
    )
    return {
        **refund,
        "refunds": rec["refunds"],
        "status": new_status,
        "total_refunded": new_total_refunded,
        "history": rec["history"],
    }


# =============================================================================
# 启动入口说明（由 uvicorn 启动：uvicorn app:app --host 0.0.0.0 --port 8090）
# =============================================================================

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app:app", host="0.0.0.0", port=8090)
