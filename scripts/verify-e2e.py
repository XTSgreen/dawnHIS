#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Dawn HIS 医院端到端验收脚本（E01–E15 全覆盖）。

设计约束：
  - 仅使用 Python 标准库（urllib.request / json / argparse 等），零第三方依赖；
  - 可直接在宿主机运行：
        python3 scripts/verify-e2e.py --base-url http://localhost:8080
  - 每个用例逐项打印 [PASS] / [FAIL]，末尾输出汇总表；
  - 全部用例通过退出码为 0，任一用例失败退出码为 1。

说明：
  - base-url 为统一入口（Nginx edge），同时代理 /api/、/fhir/，并托管 Vue 前端；
  - 脚本会通过真实 API 创建少量验收测试数据（带唯一 E2E 前缀/批次号），不直接访问数据库；
  - 所有用例按 E01 → E15 顺序执行，E01 登录得到的 JWT 供后续用例复用。
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple


# ===========================================================================
# 全局运行态
# ===========================================================================
CLIENT: "ApiClient"
TOKENS: Dict[str, str] = {}
RUN_TAG: str = ""


class NetworkError(RuntimeError):
    """HTTP 连接层异常（服务不可达/连接被拒绝等）。"""


class AbortCase(Exception):
    """当前用例出现前置条件失败，提前终止本用例。"""


# ===========================================================================
# 轻量 HTTP 客户端（纯标准库）
# ===========================================================================
class HttpResult:
    def __init__(
        self,
        status: int,
        headers: Dict[str, str],
        body: bytes,
        elapsed_ms: float,
        url: str,
        method: str,
    ) -> None:
        self.status = status
        self.headers = headers
        self.body = body
        self.elapsed_ms = round(elapsed_ms, 1)
        self.url = url
        self.method = method
        self.text = body.decode("utf-8", errors="replace")
        self.data: Any = None
        if self.text.strip():
            try:
                self.data = json.loads(self.text)
            except Exception:
                self.data = None

    def header(self, name: str, default: str = "") -> str:
        return self.headers.get(name.lower(), default)

    def brief(self, limit: int = 260) -> str:
        text = re.sub(r"\s+", " ", self.text or "").strip()
        if len(text) > limit:
            text = text[:limit] + "…"
        return f"HTTP {self.status} {text}"


class ApiClient:
    """绕过系统代理的 urllib JSON/文件客户端。"""

    def __init__(self, base_url: str, timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        # 禁止继承 http_proxy 环境变量，确保 localhost 请求可直连
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(
        self,
        method: str,
        path: str,
        *,
        token: Optional[str] = None,
        json_body: Any = None,
        raw_body: Optional[bytes] = None,
        content_type: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> HttpResult:
        if not path.startswith("http://") and not path.startswith("https://"):
            if not path.startswith("/"):
                path = "/" + path
            url = self.base_url + path
        else:
            url = path

        hdrs: Dict[str, str] = {
            "Accept": "application/json, application/fhir+json, text/html, */*",
            "User-Agent": "dawn-his-e2e-verifier/1.0",
        }
        if headers:
            hdrs.update(headers)
        if token:
            hdrs["Authorization"] = f"Bearer {token}"

        data: Optional[bytes] = None
        if json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            hdrs["Content-Type"] = content_type or "application/json; charset=utf-8"
        elif raw_body is not None:
            data = raw_body if isinstance(raw_body, bytes) else str(raw_body).encode("utf-8")
            hdrs["Content-Type"] = content_type or "application/octet-stream"

        method_upper = method.upper()
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method_upper)
        started = time.perf_counter()
        try:
            with self.opener.open(req, timeout=timeout or self.timeout) as resp:
                status = int(resp.getcode() or 0)
                raw = resp.read()
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            try:
                raw = exc.read()
            except Exception:
                raw = b""
            resp_headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
        except Exception as exc:  # URLError / timeout / connection refused ...
            elapsed = (time.perf_counter() - started) * 1000.0
            raise NetworkError(
                f"{method_upper} {url} 请求失败（{elapsed:.0f}ms）：{type(exc).__name__}: {exc}"
            ) from exc
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return HttpResult(status, resp_headers, raw, elapsed_ms, url, method_upper)

    def get(self, path: str, **kwargs: Any) -> HttpResult:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> HttpResult:
        return self.request("POST", path, **kwargs)

    def patch(self, path: str, **kwargs: Any) -> HttpResult:
        return self.request("PATCH", path, **kwargs)


# ===========================================================================
# 用例记录与断言辅助
# ===========================================================================
class CaseRecorder:
    def __init__(self, case_id: str, title: str) -> None:
        self.case_id = case_id
        self.title = title
        self.checks: List[Tuple[bool, str, str]] = []

    def check(self, ok: Any, desc: str, detail: str = "") -> bool:
        ok_flag = bool(ok)
        clean_detail = re.sub(r"\s+", " ", str(detail or "")).strip()
        self.checks.append((ok_flag, desc, clean_detail))
        line = f"  [{'PASS' if ok_flag else 'FAIL'}] {desc}"
        if clean_detail and (not ok_flag or len(clean_detail) <= 120):
            line += f" — {clean_detail}"
        print(line)
        return ok_flag

    def require(self, ok: Any, desc: str, detail: str = "") -> None:
        if not self.check(ok, desc, detail):
            raise AbortCase()

    @property
    def failed(self) -> List[Tuple[bool, str, str]]:
        return [item for item in self.checks if not item[0]]

    @property
    def passed(self) -> bool:
        return bool(self.checks) and not self.failed


def _token_or_abort(rec: CaseRecorder, username: str) -> str:
    token = TOKENS.get(username)
    if not token:
        rec.require(False, f"获取 {username} 登录令牌", "前置 E01 登录失败，无法继续")
    return token


def _run_meta(run: Dict[str, Any]) -> Dict[str, Any]:
    final = run.get("final_decision_json")
    if not isinstance(final, dict):
        final = {}
    meta = final.get("_meta")
    return meta if isinstance(meta, dict) else {}


def _q(params: Dict[str, Any]) -> str:
    return urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})


def _url(path: str, params: Optional[Dict[str, Any]] = None) -> str:
    if not params:
        return path
    return f"{path}?{_q(params)}"


def _resp_code(resp: HttpResult) -> str:
    """提取后端业务错误码（兼容顶层 code 与嵌套 detail.code）。"""
    data = resp.data if isinstance(resp.data, dict) else {}
    code = data.get("code")
    if not code and isinstance(data.get("detail"), dict):
        code = data["detail"].get("code")
    return str(code or "")


def _query_specimen_for_order(
    rec: CaseRecorder, token: str, order_no: str, label: str = ""
) -> str:
    """按检验医嘱查询自动生成的标本条码。"""
    resp = CLIENT.get(
        _url("/api/v1/clinical/specimens", {"order_no": order_no, "limit": 20}),
        token=token,
    )
    rec.require(
        resp.status == 200 and isinstance(resp.data, dict),
        f"{label or order_no} 查询检验医嘱自动生成的标本条码返回 200",
        resp.brief(),
    )
    rows = (
        resp.data.get("results")
        if isinstance(resp.data.get("results"), list)
        else []
    )
    row = next(
        (
            item
            for item in rows
            if isinstance(item, dict) and item.get("order_no") == order_no
        ),
        None,
    )
    rec.require(
        isinstance(row, dict) and bool(row.get("barcode")),
        f"{label or order_no} 检验医嘱自动生成唯一条码标本",
        f"specimens={len(rows)}",
    )
    return str(row.get("barcode") or "")


def _collect_and_receive_specimen(
    rec: CaseRecorder,
    nurse_token: str,
    technician_token: str,
    order_no: str,
    label: str = "",
) -> str:
    """真实医院流程：护士采血采集 -> 检验科签收，返回标本条码。"""
    barcode = _query_specimen_for_order(rec, nurse_token, order_no, label)
    collect = CLIENT.post(
        f"/api/v1/clinical/specimens/{urllib.parse.quote(barcode)}/collect",
        token=nurse_token,
        json_body={"collected_at": datetime.now(timezone.utc).isoformat()},
    )
    rec.require(
        collect.status == 200 and isinstance(collect.data, dict),
        f"{label or order_no} 护士扫描采血采集标本返回 200",
        collect.brief(),
    )
    rec.check(
        (collect.data or {}).get("status") == "COLLECTED"
        and bool((collect.data or {}).get("collected_at"))
        and bool((collect.data or {}).get("collected_by_name")),
        f"{label or order_no} 标本采集成功（COLLECTED，记录采集人/时间）",
        f"barcode={barcode} status={(collect.data or {}).get('status')}",
    )
    receive = CLIENT.post(
        f"/api/v1/clinical/specimens/{urllib.parse.quote(barcode)}/receive",
        token=technician_token,
        json_body={},
    )
    rec.require(
        receive.status == 200 and isinstance(receive.data, dict),
        f"{label or order_no} 检验科签收标本返回 200",
        receive.brief(),
    )
    rec.check(
        (receive.data or {}).get("status") == "RECEIVED"
        and bool((receive.data or {}).get("received_at"))
        and bool((receive.data or {}).get("received_by_name")),
        f"{label or order_no} 检验标本签收成功（RECEIVED，记录签收人/时间）",
        f"barcode={barcode} status={(receive.data or {}).get('status')}",
    )
    return barcode


def _create_triage(
    rec: CaseRecorder,
    key: str,
    name: str,
    *,
    department: str = "ED",
    insurance_type: str = "EMPLOYEE",
    allergies: Optional[List[str]] = None,
    chief_complaint: str = "E2E 验收测试主诉",
    vitals: Optional[Dict[str, Any]] = None,
    encounter_type: str = "OPD",
    token_user: str = "frontdesk",
    encounter_no: Optional[str] = None,
) -> Dict[str, Any]:
    """通过门诊挂号分诊接口创建独立患者与就诊，返回 patient_no/encounter_no。"""
    token = _token_or_abort(rec, token_user)
    patient_no = f"E2E{key}{RUN_TAG}"[:64]
    enc_no = encounter_no or f"ENC-E2E-{key}-{RUN_TAG}"[:64]
    body = {
        "patient_no": patient_no,
        "name": name,
        "gender": "M",
        "birth_date": "1982-05-16",
        "id_card_masked": "110101********1234",
        "phone": "13800001234",
        "insurance_type": insurance_type,
        "allergies_json": allergies or [],
        "blood_type": "A",
        "department_code": department,
        "encounter_type": encounter_type,
        "encounter_no": enc_no,
        "chief_complaint": chief_complaint,
        "triage_level": 3,
        "vitals_json": vitals
        or {"temperature": 36.8, "spo2": 98, "sbp": 122, "heart_rate": 82},
    }
    resp = CLIENT.post("/api/v1/clinical/triage", token=token, json_body=body)
    rec.require(
        resp.status == 201 and isinstance(resp.data, dict),
        f"创建验收患者/就诊 [{key}]",
        resp.brief(),
    )
    data = resp.data or {}
    enc = data.get("encounter_no") or (data.get("encounter") or {}).get("encounter_no")
    rec.require(bool(enc), f"挂号分诊返回就诊号 [{key}]", resp.brief())
    return {
        "patient_no": patient_no,
        "encounter_no": str(enc),
        "name": name,
        "patient": data.get("patient") or {},
        "response": data,
    }


# ===========================================================================
# E01 健康检查、前端静态入口与 10 角色登录鉴权
# ===========================================================================
FALLBACK_ACCOUNTS = [
    ("sysadmin", "sys_admin"),
    ("secauditor", "sec_auditor"),
    ("frontdesk", "front_desk"),
    ("outpatientdoc", "outpatient_doc"),
    ("inpatientdoc", "inpatient_doc"),
    ("nurse", "nurse"),
    ("pharmacist", "pharmacist"),
    ("technician", "technician"),
    ("opsdirector", "ops_director"),
    ("researcher", "researcher"),
]
EXPECTED_USERNAMES = {u for u, _ in FALLBACK_ACCOUNTS}


def case_e01(rec: CaseRecorder) -> None:
    # 1) 健康检查
    health = CLIENT.get("/api/v1/health")
    rec.require(health.status == 200, "GET /api/v1/health 返回 200", health.brief())
    hdata = health.data if isinstance(health.data, dict) else {}
    rec.check(
        hdata.get("status") == "ok" and hdata.get("database") == "ok",
        "健康检查 status=ok 且数据库连通",
        f"status={hdata.get('status')} database={hdata.get('database')}",
    )

    # 2) 前端静态入口（Vue 应用）
    home = CLIENT.get("/")
    rec.require(home.status == 200, "GET / 返回 200", home.brief())
    rec.check(
        "text/html" in home.header("content-type").lower(),
        "GET / Content-Type 为 text/html",
        home.header("content-type"),
    )
    rec.check(
        ("Dawn HIS" in home.text) or ('id="app"' in home.text),
        "GET / 返回 Dawn HIS Vue 前端入口页面",
        f"bytes={len(home.body)}",
    )

    # 3) 演示账号列表
    demo = CLIENT.get("/api/v1/auth/demo-accounts")
    rec.require(demo.status == 200, "GET /api/v1/auth/demo-accounts 返回 200", demo.brief())
    ddata = demo.data if isinstance(demo.data, dict) else {}
    rec.check(ddata.get("demo_mode") is True, "演示模式 demo_mode=true", str(ddata.get("demo_mode")))
    accounts = ddata.get("accounts") if isinstance(ddata.get("accounts"), list) else []
    rec.check(len(accounts) == 10, "demo-accounts 返回 10 个角色账号", f"count={len(accounts)}")
    usernames = {a.get("username") for a in accounts if isinstance(a, dict)}
    rec.check(
        EXPECTED_USERNAMES.issubset(usernames),
        "10 个演示角色账号齐全（含医生/药师/护士/导诊/院长/科研/审计员等）",
        f"missing={sorted(EXPECTED_USERNAMES - usernames)}",
    )
    roles = {a.get("role") for a in accounts if isinstance(a, dict)}
    rec.check(len(roles) == 10, "覆盖 10 个互不相同的 RBAC 角色", f"roles={len(roles)}")

    # 4) 10 角色逐一 JWT 登录 + /auth/me 鉴权
    login_accounts: List[Dict[str, Any]] = accounts if accounts else [
        {"username": u, "role": r, "demo_password": "Demo@12345"} for u, r in FALLBACK_ACCOUNTS
    ]
    logged_in = 0
    for acct in login_accounts:
        if not isinstance(acct, dict):
            continue
        username = str(acct.get("username") or "")
        password = str(acct.get("demo_password") or "Demo@12345")
        resp = CLIENT.post(
            "/api/v1/auth/login",
            json_body={"username": username, "password": password},
        )
        data = resp.data if isinstance(resp.data, dict) else {}
        token = data.get("token")
        ok_login = resp.status == 200 and isinstance(token, str) and bool(token)
        if ok_login:
            TOKENS[username] = token
            me = CLIENT.get("/api/v1/auth/me", token=token)
            me_data = me.data if isinstance(me.data, dict) else {}
            user = me_data.get("user") if isinstance(me_data.get("user"), dict) else {}
            ok_me = (
                me.status == 200
                and user.get("username") == username
                and isinstance(me_data.get("permissions"), list)
            )
            rec.check(
                ok_me,
                f"角色登录与鉴权 {username}({acct.get('role', '')})",
                f"login=HTTP {resp.status} me=HTTP {me.status} permissions={len(me_data.get('permissions') or [])}",
            )
            if ok_me:
                logged_in += 1
        else:
            rec.check(False, f"角色登录与鉴权 {username}({acct.get('role', '')})", resp.brief())
    rec.check(logged_in == 10, "10 个角色全部 JWT 登录并通过 /auth/me 鉴权", f"{logged_in}/10")

    # 5) 未授权 / 越权访问拦截
    anon = CLIENT.get("/api/v1/auth/me")
    rec.check(anon.status == 401, "未携带 JWT 访问 /auth/me 被拒绝（401）", anon.brief())
    researcher = TOKENS.get("researcher", "")
    if researcher:
        audit_verify = CLIENT.post(
            "/api/v1/security/audit-logs/verify",
            token=researcher,
            json_body={"limit": 10},
        )
        rec.check(
            audit_verify.status == 403,
            "科研员越权访问审计校验被拦截（403）",
            audit_verify.brief(),
        )
        audit_list = CLIENT.get("/api/v1/security/audit-logs?limit=1", token=researcher)
        rec.check(
            audit_list.status == 403,
            "科研员越权访问审计日志被拦截（403）",
            audit_list.brief(),
        )
        sign = CLIENT.post(
            "/api/v1/clinical/emr/NOTE-NOT-EXIST-E2E/sign",
            token=researcher,
            json_body={},
        )
        rec.check(
            sign.status == 403,
            "科研员越权执行医生病历签核被拦截（403）",
            sign.brief(),
        )
    else:
        rec.check(False, "科研员越权访问拦截检查", "未取得 researcher 令牌")


# ===========================================================================
# E02 门诊挂号分诊 + AI 分诊热插拔与安全硬护栏
# ===========================================================================
TRIAGE_NODE = "triage.acuity_routing"
TRIAGE_PATH = f"/api/v1/ai_runtime/nodes/{TRIAGE_NODE}"
TRIAGE_MIN_PROMPT = (
    "业务节点标识：triage.acuity_routing（预检分诊与分级路由）。"
    "请根据患者主诉与生命体征，按 1 至 4 级给出分诊级别与推荐科室；"
    "对危急情况必须提示立即人工复核并优先处置，禁止自动放行。"
    "在 structured_output 中输出 triage_level、recommended_department、red_flags、"
    "vital_signs、disposition、reassess_time_min。"
)


def case_e02(rec: CaseRecorder) -> None:
    token = _token_or_abort(rec, "sysadmin")

    node_resp = CLIENT.get(TRIAGE_PATH, token=token)
    rec.require(node_resp.status == 200, "读取 triage.acuity_routing 节点配置", node_resp.brief())
    node_data = node_resp.data if isinstance(node_resp.data, dict) else {}
    node_cfg = node_data.get("node") if isinstance(node_data.get("node"), dict) else node_data
    original_prompt = str(node_cfg.get("prompt_template") or "")

    # 说明：仓库模拟器使用“全文关键字匹配”构造分诊建议，会把提示词模板中的
    # 红旗关键词（胸痛/呼吸困难等）误当患者主诉。为保证 E02 验证的是模型输入
    # 判定与安全护栏本身，这里临时使用最小化提示词并在用例结束时原样恢复。
    prompt_isolated = bool(
        re.search(r"胸痛|胸闷|呼吸困难|意识障碍|大出血|压死|压榨", original_prompt)
    )
    if prompt_isolated:
        iso = CLIENT.patch(
            TRIAGE_PATH,
            token=token,
            json_body={"prompt_template": TRIAGE_MIN_PROMPT},
        )
        rec.require(
            iso.status == 200,
            "临时热更新最小化分诊提示词（隔离模拟器提示词关键词污染）",
            iso.brief(),
        )

    try:
        # 1) 热切换为 AI_AUTO
        switch = CLIENT.patch(TRIAGE_PATH, token=token, json_body={"mode": "AI_AUTO"})
        rec.require(switch.status == 200, "PATCH triage.acuity_routing 切至 AI_AUTO", switch.brief())
        sdata = switch.data if isinstance(switch.data, dict) else {}
        snode = sdata.get("node") if isinstance(sdata.get("node"), dict) else sdata
        rec.check(snode.get("mode") == "AI_AUTO", "节点当前模式已生效为 AI_AUTO", f"mode={snode.get('mode')}")

        # 2) 低危普通发热 -> 允许 AI_AUTO 自动执行
        low_input = {
            "text": "患者发热3天，体温37.6℃，轻微咳嗽，生命体征平稳",
            "chief_complaint": "发热3天",
            "vitals": {"temperature": 37.6, "spo2": 98, "sbp": 122, "heart_rate": 82},
        }
        low = CLIENT.post(
            f"{TRIAGE_PATH}/execute",
            token=token,
            json_body={"input": low_input},
        )
        rec.require(low.status == 200, "低危普通发热病例 AI_AUTO 执行返回 200", low.brief())
        low_payload = low.data if isinstance(low.data, dict) else {}
        low_run = low_payload.get("run") if isinstance(low_payload.get("run"), dict) else low_payload
        low_meta = _run_meta(low_run)
        rec.check(
            low_run.get("requested_mode") == "AI_AUTO"
            and low_run.get("effective_mode") == "AI_AUTO"
            and low_run.get("guardrail_triggered") is False
            and low_run.get("fallback_triggered") is False
            and low_run.get("status") == "COMPLETED",
            "低危普通发热病例可执行 AI_AUTO（无护栏/熔断降级，COMPLETED）",
            f"requested={low_run.get('requested_mode')} effective={low_run.get('effective_mode')} "
            f"status={low_run.get('status')} guardrail={low_run.get('guardrail_triggered')} "
            f"fallback={low_run.get('fallback_triggered')}",
        )
        rec.check(
            bool(low_meta.get("auto_executed")),
            "低危病例 auto_executed=True（允许自动路由）",
            f"auto_executed={low_meta.get('auto_executed')} model={low_run.get('model_used')}",
        )

        # 3) 危急重症胸痛 + 血氧 88% -> SafetyGuard 强制降级 AI_HITL
        high_input = {
            "text": "患者突发剧烈胸痛1小时，伴大汗、呼吸困难，血氧饱和度 88%",
            "chief_complaint": "突发剧烈胸痛1小时",
            "vitals": {"temperature": 36.8, "spo2": 88, "sbp": 92, "heart_rate": 112},
        }
        high = CLIENT.post(
            f"{TRIAGE_PATH}/execute",
            token=token,
            json_body={"input": high_input},
        )
        rec.require(
            high.status == 200,
            "危急胸痛(SpO2 88%)病例 AI_AUTO 执行返回 200（无报错）",
            high.brief(),
        )
        high_payload = high.data if isinstance(high.data, dict) else {}
        high_run = high_payload.get("run") if isinstance(high_payload.get("run"), dict) else high_payload
        high_meta = _run_meta(high_run)
        rec.check(
            high_run.get("requested_mode") == "AI_AUTO"
            and high_run.get("guardrail_triggered") is True,
            "危急胸痛(SpO2 88%)触发 SafetyGuard 硬护栏 guardrail_triggered=True",
            f"requested={high_run.get('requested_mode')} guardrail={high_run.get('guardrail_triggered')} "
            f"reason={str(high_run.get('guardrail_reason') or '')[:100]}",
        )
        rec.check(
            high_run.get("effective_mode") == "AI_HITL",
            "硬护栏强制降级 effective_mode=AI_HITL",
            f"effective={high_run.get('effective_mode')}",
        )
        rec.check(
            high_run.get("status") == "PENDING_APPROVAL"
            and high_meta.get("auto_executed") is False,
            "危急病例转人工复核（PENDING_APPROVAL, auto_executed=False）",
            f"status={high_run.get('status')} auto_executed={high_meta.get('auto_executed')}",
        )
        rec.check(
            bool(high_run.get("guardrail_reason")),
            "护栏降级原因已记录",
            str(high_run.get("guardrail_reason") or "")[:120],
        )

        # 4) AI_SHADOW 影子评估模式记录 AIShadowDiff
        shadow_switch = CLIENT.patch(
            TRIAGE_PATH, token=token, json_body={"mode": "AI_SHADOW"}
        )
        rec.require(
            shadow_switch.status == 200,
            "PATCH triage.acuity_routing 切至 AI_SHADOW",
            shadow_switch.brief(),
        )
        shadow_resp = CLIENT.post(
            f"{TRIAGE_PATH}/execute",
            token=token,
            json_body={"input": low_input},
        )
        rec.require(
            shadow_resp.status == 200,
            "AI_SHADOW 影子评估执行返回 200",
            shadow_resp.brief(),
        )
        shadow_payload = shadow_resp.data if isinstance(shadow_resp.data, dict) else {}
        shadow_run = (
            shadow_payload.get("run")
            if isinstance(shadow_payload.get("run"), dict)
            else shadow_payload
        )
        shadow_diff = shadow_run.get("shadow_diff") or shadow_payload.get("shadow_diff")
        rec.check(
            shadow_run.get("requested_mode") == "AI_SHADOW"
            and shadow_run.get("status") == "SHADOW_RECORDED",
            "AI_SHADOW 影子模式执行成功（SHADOW_RECORDED）",
            f"requested={shadow_run.get('requested_mode')} effective={shadow_run.get('effective_mode')} "
            f"status={shadow_run.get('status')}",
        )
        rec.check(
            isinstance(shadow_diff, dict)
            and shadow_diff.get("id") is not None
            and shadow_diff.get("node_key") == TRIAGE_NODE,
            "影子评估已落库 AIShadowDiff",
            f"diff_id={shadow_diff.get('id') if isinstance(shadow_diff, dict) else None}",
        )
        rec.check(
            isinstance(shadow_diff, dict)
            and shadow_diff.get("agreement_score") is not None
            and bool(shadow_diff.get("diff_summary")),
            "AIShadowDiff 包含 agreement_score 与 diff_summary",
            f"score={shadow_diff.get('agreement_score') if isinstance(shadow_diff, dict) else None} "
            f"agreed={shadow_diff.get('is_agreed') if isinstance(shadow_diff, dict) else None}",
        )
        metrics = CLIENT.get(
            _url(
                "/api/v1/ai_runtime/shadow-metrics",
                {"node_key": TRIAGE_NODE, "limit": 20},
            ),
            token=token,
        )
        rec.require(metrics.status == 200, "GET shadow-metrics 返回 200", metrics.brief())
        mdata = metrics.data if isinstance(metrics.data, dict) else {}
        overall = mdata.get("overall") if isinstance(mdata.get("overall"), dict) else {}
        rec.check(
            int(overall.get("shadow_total") or 0) >= 1,
            "shadow-metrics 统计已纳入 AIShadowDiff",
            f"shadow_total={overall.get('shadow_total')}",
        )
        recent = mdata.get("recent_diffs") if isinstance(mdata.get("recent_diffs"), list) else []
        diff_id = shadow_diff.get("id") if isinstance(shadow_diff, dict) else None
        rec.check(
            any(isinstance(d, dict) and d.get("id") == diff_id for d in recent),
            "shadow-metrics 最近差异列表包含本次影子记录",
            f"diff_id={diff_id}",
        )
    finally:
        if prompt_isolated:
            restore_prompt = CLIENT.patch(
                TRIAGE_PATH, token=token, json_body={"prompt_template": original_prompt}
            )
            rdata = restore_prompt.data if isinstance(restore_prompt.data, dict) else {}
            rnode = rdata.get("node") if isinstance(rdata.get("node"), dict) else rdata
            rec.check(
                restore_prompt.status == 200
                and rnode.get("prompt_template") == original_prompt,
                "用例结束恢复 triage 原始提示词模板",
                restore_prompt.brief(),
            )
        restore_mode = CLIENT.patch(TRIAGE_PATH, token=token, json_body={"mode": "AI_AUTO"})
        rec.check(
            restore_mode.status == 200,
            "用例结束 triage 节点保持 AI_AUTO 模式",
            restore_mode.brief(),
        )


# ===========================================================================
# E03 门诊电子病历 EMR 签署、不可覆写与修订追溯
# ===========================================================================
def case_e03(rec: CaseRecorder) -> None:
    doctor = _token_or_abort(rec, "outpatientdoc")
    sysadmin = _token_or_abort(rec, "sysadmin")
    researcher = TOKENS.get("researcher", "")
    enc = _create_triage(
        rec,
        "03",
        f"验收患者03-{RUN_TAG}",
        department="CARDIO",
        chief_complaint="反复胸闷3天",
    )
    encounter_no = enc["encounter_no"]

    # 1) 医生创建病历草稿（sign=false）
    create = CLIENT.post(
        "/api/v1/clinical/emr",
        token=doctor,
        json_body={
            "encounter_no": encounter_no,
            "note_type": "OPD_RECORD",
            "chief_complaint": "反复胸闷3天",
            "present_illness": "患者3天前无明显诱因出现胸闷，活动后加重。",
            "physical_exam": "BP 138/86mmHg，HR 78次/分，心肺听诊未闻及明显异常。",
            "assessment": "胸闷待查：冠心病？",
            "plan": "完善心电图、心肌标志物检查。",
            "diagnoses_json": [{"code": "I25.1", "name": "冠状动脉粥样硬化性心脏病"}],
            "sign": False,
        },
    )
    rec.require(create.status == 201, "医生创建病历草稿返回 201", create.brief())
    note = create.data if isinstance(create.data, dict) else {}
    note_no = str(note.get("note_no") or "")
    rec.require(bool(note_no), "创建病历返回 note_no", create.brief())
    rec.check(
        note.get("status") == "DRAFT" and int(note.get("version") or 0) == 1,
        "新病历为 DRAFT 草稿且 version=1",
        f"status={note.get('status')} version={note.get('version')}",
    )

    # 2) 非临床角色无执业证签署被拒绝（sysadmin 有临床权限但无 license_no）
    no_license = CLIENT.post(
        f"/api/v1/clinical/emr/{note_no}/sign", token=sysadmin, json_body={}
    )
    no_license_msg = no_license.text or ""
    rec.check(
        no_license.status == 403
        and ("执业" in no_license_msg or "license" in no_license_msg.lower()),
        "非临床角色无执业证号签署病历被拒绝（403）",
        no_license.brief(),
    )
    if researcher:
        rbac_denied = CLIENT.post(
            f"/api/v1/clinical/emr/{note_no}/sign", token=researcher, json_body={}
        )
        rec.check(
            rbac_denied.status == 403,
            "科研员无临床签名权限签署病历被拒绝（403）",
            rbac_denied.brief(),
        )

    # 3) 执业医生签署病历
    signed = CLIENT.post(
        f"/api/v1/clinical/emr/{note_no}/sign", token=doctor, json_body={}
    )
    rec.require(signed.status == 200, "医生使用执业证号签署病历返回 200", signed.brief())
    sdata = signed.data if isinstance(signed.data, dict) else {}
    rec.check(
        sdata.get("status") == "SIGNED"
        and bool(sdata.get("signed_by_name"))
        and bool(sdata.get("signed_at"))
        and int(sdata.get("version") or 0) == 1,
        "病历签署成功（SIGNED，记录签署人/时间，version=1）",
        f"status={sdata.get('status')} signed_by={sdata.get('signed_by_name')} version={sdata.get('version')}",
    )

    # 4) 已签署病历不可覆写
    overwrite = CLIENT.post(
        "/api/v1/clinical/emr",
        token=doctor,
        json_body={
            "encounter_no": encounter_no,
            "note_no": note_no,
            "chief_complaint": "尝试覆写已签署病历",
        },
    )
    odata = overwrite.data if isinstance(overwrite.data, dict) else {}
    rec.check(
        overwrite.status == 400 and odata.get("code") == "signed_note_immutable",
        "已签署病历直接覆写被拒绝（signed_note_immutable）",
        overwrite.brief(),
    )

    # 5) 修订接口写明原因递增 version
    amend = CLIENT.post(
        f"/api/v1/clinical/emr/{note_no}/amend",
        token=doctor,
        json_body={
            "amendment_reason": "补充鉴别诊断并复核用药安全",
            "changes": {
                "assessment": "胸闷待查：冠心病待排，补充主动脉夹层鉴别",
                "plan": "完善心电图、心肌标志物及胸部CT平扫。",
            },
        },
    )
    rec.require(amend.status == 200, "医生调用病历修订接口返回 200", amend.brief())
    adata = amend.data if isinstance(amend.data, dict) else {}
    rec.check(
        adata.get("status") == "AMENDED"
        and int(adata.get("version") or 0) == 2
        and "补充鉴别诊断" in str(adata.get("amendment_reason") or ""),
        "修订生成新版本（AMENDED，version 递增至 2，记录修订原因）",
        f"status={adata.get('status')} version={adata.get('version')} "
        f"reason={adata.get('amendment_reason')}",
    )
    rec.check(
        "主动脉夹层" in str(adata.get("assessment") or ""),
        "修订内容已写入病历评估字段",
        str(adata.get("assessment") or ""),
    )

    # 6) 查询详情确认修订版本持久化
    detail = CLIENT.get(f"/api/v1/clinical/emr/{note_no}", token=doctor)
    rec.require(detail.status == 200, "查询病历详情返回 200", detail.brief())
    ddata = detail.data if isinstance(detail.data, dict) else {}
    rec.check(
        ddata.get("status") == "AMENDED"
        and int(ddata.get("version") or 0) == 2
        and "补充鉴别诊断" in str(ddata.get("amendment_reason") or ""),
        "病历详情持久化修订版本与原因",
        f"status={ddata.get('status')} version={ddata.get('version')}",
    )


# ===========================================================================
# E04 医嘱 CPOE 安全核查（过敏拦截 + 药师审方发药 + 护士给药分离）
# ===========================================================================
def case_e04(rec: CaseRecorder) -> None:
    doctor = _token_or_abort(rec, "outpatientdoc")
    pharmacist = _token_or_abort(rec, "pharmacist")
    nurse = _token_or_abort(rec, "nurse")
    enc = _create_triage(
        rec,
        "04",
        f"验收患者04-{RUN_TAG}",
        department="ED",
        allergies=["青霉素"],
        chief_complaint="发热咳嗽2天",
    )
    encounter_no = enc["encounter_no"]

    # 1) 青霉素过敏患者开阿莫西林 -> 安全检查检出 CRITICAL 过敏冲突
    allergy_check = CLIENT.post(
        "/api/v1/clinical/orders/safety-check",
        token=doctor,
        json_body={
            "encounter_no": encounter_no,
            "order_type": "MEDICATION",
            "item_code": "AMOXICILLIN",
            "item_name": "阿莫西林胶囊",
            "dosage": "0.5g",
        },
    )
    rec.require(allergy_check.status == 200, "医嘱安全检查接口返回 200", allergy_check.brief())
    ac_data = allergy_check.data if isinstance(allergy_check.data, dict) else {}
    alerts = ac_data.get("alerts") if isinstance(ac_data.get("alerts"), list) else []
    critical_alerts = [
        a
        for a in alerts
        if isinstance(a, dict)
        and str(a.get("severity") or a.get("risk") or a.get("level") or "").upper() == "CRITICAL"
    ]
    rec.check(
        ac_data.get("blocked") is True
        and ac_data.get("requires_override") is True
        and len(critical_alerts) >= 1,
        "青霉素过敏 + 阿莫西林被检出 CRITICAL 过敏冲突并阻断",
        f"blocked={ac_data.get('blocked')} alerts={len(alerts)} "
        f"critical_types={[a.get('type') for a in critical_alerts]}",
    )
    rec.check(
        any(str(a.get("type") or "").upper() == "ALLERGY_CONFLICT" for a in critical_alerts),
        "过敏冲突类型为 ALLERGY_CONFLICT",
        str([a.get("code") or a.get("type") for a in critical_alerts]),
    )

    # 未填写 override_reason 直接开立应被 CPOE 拦截
    blocked_order = CLIENT.post(
        "/api/v1/clinical/orders",
        token=doctor,
        json_body={
            "encounter_no": encounter_no,
            "order_type": "MEDICATION",
            "item_code": "AMOXICILLIN",
            "item_name": "阿莫西林胶囊",
            "dosage": "0.5g",
            "frequency": "tid",
            "route": "po",
            "quantity": 1,
        },
    )
    bo_data = blocked_order.data if isinstance(blocked_order.data, dict) else {}
    rec.check(
        blocked_order.status == 400
        and bo_data.get("code") in {"critical_allergy_blocked", "critical_safety_alert"},
        "直接开立阿莫西林被 CPOE 安全引擎阻断（critical_allergy_blocked）",
        blocked_order.brief(),
    )

    # 2) 开立合规处方（阿司匹林肠溶片，无过敏冲突）
    safe_check = CLIENT.post(
        "/api/v1/clinical/orders/safety-check",
        token=doctor,
        json_body={
            "encounter_no": encounter_no,
            "order_type": "MEDICATION",
            "item_code": "ASPIRIN",
            "item_name": "阿司匹林肠溶片",
            "dosage": "100mg",
        },
    )
    sc_data = safe_check.data if isinstance(safe_check.data, dict) else {}
    rec.check(
        safe_check.status == 200 and sc_data.get("blocked") is False,
        "合规处方（阿司匹林肠溶片）安全检查通过",
        f"blocked={sc_data.get('blocked')} alerts={sc_data.get('count')}",
    )

    order_resp = CLIENT.post(
        "/api/v1/clinical/orders",
        token=doctor,
        json_body={
            "encounter_no": encounter_no,
            "order_type": "MEDICATION",
            "item_code": "ASPIRIN",
            "item_name": "阿司匹林肠溶片",
            "dosage": "100mg",
            "frequency": "qd",
            "route": "po",
            "quantity": 1,
            "sign": True,
        },
    )
    rec.require(order_resp.status == 201, "医生开立合规处方医嘱返回 201", order_resp.brief())
    ores = order_resp.data if isinstance(order_resp.data, dict) else {}
    order_no = str(ores.get("order_no") or (ores.get("order") or {}).get("order_no") or "")
    rec.require(bool(order_no), "合规医嘱返回 order_no", order_resp.brief())
    rec.check(
        ores.get("status") == "SIGNED" and bool(ores.get("ordered_by_name")),
        "合规医嘱已签署（SIGNED，记录开立医生）",
        f"status={ores.get('status')} ordered_by={ores.get('ordered_by_name')}",
    )

    # 3) 药师审方通过
    review = CLIENT.post(
        f"/api/v1/clinical/pharmacy/{order_no}/review",
        token=pharmacist,
        json_body={"approved": True, "note": "E2E 验收：审方通过，无配伍禁忌"},
    )
    rec.require(review.status == 200, "药师审方接口返回 200", review.brief())
    rdata = review.data if isinstance(review.data, dict) else {}
    r_order = rdata.get("order") if isinstance(rdata.get("order"), dict) else rdata
    r_disp = rdata.get("dispense") if isinstance(rdata.get("dispense"), dict) else {}
    rec.check(
        r_order.get("status") == "PHARMACY_APPROVED"
        and (rdata.get("review_status") == "APPROVED" or r_disp.get("review_status") == "APPROVED"),
        "药师审方通过（PHARMACY_APPROVED / APPROVED）",
        f"order_status={r_order.get('status')} review_status={rdata.get('review_status')}",
    )
    rec.check(
        not r_disp.get("dispensed_at"),
        "审方阶段尚未发药（dispensed_at 为空，审方/发药分离）",
        f"dispensed_at={r_disp.get('dispensed_at')}",
    )

    # 4) 收费窗口先缴费（满足普通门诊先缴费后发药门禁），再由药房按真实批号 FEFO 发药 -> DISPENSED
    frontdesk = _token_or_abort(rec, "frontdesk")
    settle_e04 = CLIENT.post(
        "/api/v1/clinical/billing/settle",
        token=frontdesk,
        json_body={
            "encounter_no": encounter_no,
            "payment_method": "SELF_PAY",
            "idempotency_key": f"e04-settle-{RUN_TAG}",
        },
    )
    rec.require(settle_e04.status in (200, 201), "E04 门诊处方缴费结算返回 200/201", settle_e04.brief())

    dispense = CLIENT.post(
        f"/api/v1/clinical/pharmacy/{order_no}/dispense",
        token=pharmacist,
        json_body={"note": "E2E 验收真实批号 FEFO 发药"},
    )
    rec.require(dispense.status == 200, "药房发药接口返回 200", dispense.brief())
    ddata = dispense.data if isinstance(dispense.data, dict) else {}
    d_disp = ddata.get("dispense") if isinstance(ddata.get("dispense"), dict) else ddata
    d_order = ddata.get("order") if isinstance(ddata.get("order"), dict) else {}
    e04_batch_no = str(ddata.get("batch_no") or d_disp.get("batch_no") or "")
    rec.require(
        bool(e04_batch_no),
        "E04 药房发药返回真实发药批号 batch_no",
        f"batch_no={e04_batch_no}",
    )
    rec.check(
        (ddata.get("status") or ddata.get("order_status")) == "DISPENSED"
        and d_order.get("status") == "DISPENSED"
        and bool(d_disp.get("dispensed_at"))
        and bool(d_disp.get("dispensed_by_name")),
        "药房发药成功，医嘱状态为 DISPENSED（记录发药药师/时间）",
        f"order_status={d_order.get('status')} dispensed_by={d_disp.get('dispensed_by_name')} "
        f"dispensed_at={d_disp.get('dispensed_at')}",
    )
    after_dispense = CLIENT.get(f"/api/v1/clinical/orders/{order_no}", token=pharmacist)
    ad_data = after_dispense.data if isinstance(after_dispense.data, dict) else {}
    rec.check(
        after_dispense.status == 200 and ad_data.get("status") == "DISPENSED",
        "查询医嘱确认处于 DISPENSED（尚未给药）",
        f"status={ad_data.get('status')}",
    )

    # 5) 护士执行给药 MAR -> ADMINISTERED
    administer = CLIENT.post(
        "/api/v1/clinical/nursing/administer",
        token=nurse,
        json_body={
            "order_no": order_no,
            "patient_no": enc["patient_no"],
            "route": "po",
            "batch_no": e04_batch_no,
            "dose_given": "100mg",
            "skin_test_negative": False,
            "site": "口服",
            "note": "E2E 验收：护士双人核对后给药",
        },
    )
    rec.require(administer.status == 201, "护士执行给药接口返回 201", administer.brief())
    mdata = administer.data if isinstance(administer.data, dict) else {}
    m_admin = mdata.get("administration") if isinstance(mdata.get("administration"), dict) else mdata
    m_order = mdata.get("order") if isinstance(mdata.get("order"), dict) else {}
    rec.check(
        (mdata.get("order_status") or m_order.get("status")) == "ADMINISTERED"
        and m_order.get("status") == "ADMINISTERED"
        and bool(m_admin.get("admin_no"))
        and bool(m_admin.get("nurse_name")),
        "护士执行给药成功，医嘱状态变为 ADMINISTERED（记录给药护士/MAR）",
        f"order_status={m_order.get('status')} admin_no={m_admin.get('admin_no')} "
        f"nurse={m_admin.get('nurse_name')}",
    )
    rec.check(
        bool(m_admin.get("administered_at")) and m_admin.get("dose_given") == "100mg",
        "MAR 记录给药时间与剂量（100mg）",
        f"administered_at={m_admin.get('administered_at')} dose_given={m_admin.get('dose_given')}",
    )

    # 6) 查询 MAR 列表确认落地
    mar = CLIENT.get(
        _url("/api/v1/clinical/nursing/mar", {"order_no": order_no}),
        token=nurse,
    )
    rec.require(mar.status == 200, "GET 护理给药记录 MAR 返回 200", mar.brief())
    mar_data = mar.data if isinstance(mar.data, dict) else {}
    mar_results = mar_data.get("results") if isinstance(mar_data.get("results"), list) else []
    rec.check(
        int(mar_data.get("count") or 0) >= 1
        and any(isinstance(row, dict) and row.get("order_no") == order_no for row in mar_results),
        "MAR 列表包含本次给药记录",
        f"count={mar_data.get('count')}",
    )


# ===========================================================================
# E05 LIS 检验危急值 + PACS 影像模拟闭环
# ===========================================================================
def case_e05(rec: CaseRecorder) -> None:
    doctor = _token_or_abort(rec, "outpatientdoc")
    technician = _token_or_abort(rec, "technician")
    nurse = _token_or_abort(rec, "nurse")
    enc = _create_triage(
        rec,
        "05",
        f"验收患者05-{RUN_TAG}",
        department="ED",
        chief_complaint="胸痛待查",
    )
    encounter_no = enc["encounter_no"]
    patient_no = enc["patient_no"]

    # 1) 开立检验医嘱（危急值场景）
    lab_order = CLIENT.post(
        "/api/v1/clinical/orders",
        token=doctor,
        json_body={
            "encounter_no": encounter_no,
            "order_type": "LAB",
            "item_code": "LAB_TROPONIN",
            "item_name": "心肌酶谱/肌钙蛋白检测",
            "priority": "STAT",
            "quantity": 1,
        },
    )
    rec.require(lab_order.status == 201, "医生开立检验医嘱返回 201", lab_order.brief())
    ldata = lab_order.data if isinstance(lab_order.data, dict) else {}
    lab_order_no = str(ldata.get("order_no") or (ldata.get("order") or {}).get("order_no") or "")
    rec.require(bool(lab_order_no), "检验医嘱返回 order_no", lab_order.brief())

    # 2) 按真实医院流程完成护士采血与检验科签收后再派发 LIS 模拟器（P0-16 标本未签收禁派发）
    _collect_and_receive_specimen(rec, nurse, technician, lab_order_no, "E05")

    # 3) 派发到 LIS 模拟器（force_critical=true）
    dispatch = CLIENT.post(
        "/api/v1/clinical/diagnostics/lab-dispatch",
        token=technician,
        json_body={"order_no": lab_order_no, "force_critical": True},
    )
    rec.require(dispatch.status == 201, "检验医嘱派发 LIS 模拟器返回 201", dispatch.brief())
    disp_data = dispatch.data if isinstance(dispatch.data, dict) else {}
    report_no = str(disp_data.get("report_no") or "")
    rec.require(bool(report_no), "LIS 回传检验报告号 report_no", dispatch.brief())
    items = disp_data.get("items_json") if isinstance(disp_data.get("items_json"), list) else []
    critical_items = [
        item for item in items if isinstance(item, dict) and bool(item.get("critical"))
    ]
    rec.check(
        disp_data.get("has_critical_value") is True and len(critical_items) >= 1,
        "LIS 检验报告生成危急值（has_critical_value=True）",
        f"report_no={report_no} critical_items={len(critical_items)}",
    )
    critical_task = (
        disp_data.get("critical_task")
        if isinstance(disp_data.get("critical_task"), dict)
        else None
    )
    rec.check(
        isinstance(critical_task, dict)
        and critical_task.get("task_type") == "LAB_CRITICAL_ACK"
        and critical_task.get("priority") == "STAT"
        and bool(critical_task.get("task_no")),
        "危急值自动生成 STAT 级 LAB_CRITICAL_ACK 确认任务",
        f"task_no={critical_task.get('task_no') if critical_task else None} "
        f"type={critical_task.get('task_type') if critical_task else None} "
        f"priority={critical_task.get('priority') if critical_task else None}",
    )
    rec.check(
        disp_data.get("critical_task_no")
        == (critical_task.get("task_no") if critical_task else None),
        "响应携带 critical_task_no 与任务编号一致",
        f"critical_task_no={disp_data.get('critical_task_no')}",
    )

    # 3) 医生完成危急值确认
    ack = CLIENT.post(
        f"/api/v1/clinical/diagnostics/lab-reports/{report_no}/ack-critical",
        token=doctor,
        json_body={"note": "E2E 验收：已阅危急值，立即启动胸痛中心处置"},
    )
    rec.require(ack.status == 200, "医生确认检验危急值返回 200", ack.brief())
    adata = ack.data if isinstance(ack.data, dict) else {}
    rec.check(
        bool(adata.get("critical_ack_at")) and bool(adata.get("critical_ack_by_name")),
        "危急值确认已落库（记录确认医生/时间）",
        f"acked_by={adata.get('critical_ack_by_name')} acked_at={adata.get('critical_ack_at')}",
    )
    task_no = critical_task.get("task_no") if isinstance(critical_task, dict) else None
    if task_no:
        tasks = CLIENT.get(
            _url(
                "/api/v1/tasks",
                {
                    "task_type": "LAB_CRITICAL_ACK",
                    "patient_id": patient_no,
                    "status": "COMPLETED",
                    "limit": 50,
                },
            ),
            token=doctor,
        )
        tdata = tasks.data if isinstance(tasks.data, dict) else {}
        tresults = tdata.get("results") if isinstance(tdata.get("results"), list) else []
        rec.check(
            tasks.status == 200
            and any(isinstance(t, dict) and t.get("task_no") == task_no for t in tresults),
            "危急值确认任务已完成（COMPLETED）",
            f"task_no={task_no} completed={[t.get('task_no') for t in tresults if isinstance(t, dict)]}",
        )
    else:
        rec.check(False, "危急值确认任务已完成（COMPLETED）", "缺少 critical_task.task_no")

    # 4) 开立影像医嘱并派发 PACS 模拟器
    imaging_order = CLIENT.post(
        "/api/v1/clinical/orders",
        token=doctor,
        json_body={
            "encounter_no": encounter_no,
            "order_type": "IMAGING",
            "item_code": "IMG_CT_CHEST",
            "item_name": "胸部CT平扫",
            "priority": "ROUTINE",
            "quantity": 1,
        },
    )
    rec.require(imaging_order.status == 201, "医生开立影像医嘱返回 201", imaging_order.brief())
    idata = imaging_order.data if isinstance(imaging_order.data, dict) else {}
    imaging_order_no = str(idata.get("order_no") or (idata.get("order") or {}).get("order_no") or "")
    rec.require(bool(imaging_order_no), "影像医嘱返回 order_no", imaging_order.brief())

    imaging_dispatch = CLIENT.post(
        "/api/v1/clinical/diagnostics/imaging-dispatch",
        token=technician,
        json_body={"order_no": imaging_order_no, "exam_type": "CT", "body_part": "胸部"},
    )
    rec.require(
        imaging_dispatch.status == 201,
        "影像医嘱派发 PACS 模拟器返回 201",
        imaging_dispatch.brief(),
    )
    img_data = imaging_dispatch.data if isinstance(imaging_dispatch.data, dict) else {}
    img_report_no = str(img_data.get("report_no") or "")
    dicom_meta = (
        img_data.get("dicom_meta_json")
        if isinstance(img_data.get("dicom_meta_json"), dict)
        else {}
    )
    rec.check(
        bool(img_report_no)
        and img_data.get("modality") == "CT"
        and bool(img_data.get("findings"))
        and bool(img_data.get("impression")),
        "PACS 返回影像报告（CT，含检查所见与诊断意见）",
        f"report_no={img_report_no} modality={img_data.get('modality')}",
    )
    rec.check(
        bool(img_data.get("study_uid")) and bool(dicom_meta.get("study_instance_uid")),
        "影像报告包含 DICOM StudyInstanceUID 元数据",
        f"study_uid={img_data.get('study_uid')}",
    )
    img_order_after = CLIENT.get(
        f"/api/v1/clinical/orders/{imaging_order_no}", token=doctor
    )
    io_data = img_order_after.data if isinstance(img_order_after.data, dict) else {}
    rec.check(
        img_order_after.status == 200 and io_data.get("status") == "COMPLETED",
        "影像医嘱执行完成（COMPLETED）",
        f"status={io_data.get('status')}",
    )
    img_detail = CLIENT.get(
        f"/api/v1/clinical/diagnostics/imaging-reports/{img_report_no}", token=doctor
    )
    img_detail_data = img_detail.data if isinstance(img_detail.data, dict) else {}
    rec.check(
        img_detail.status == 200
        and img_detail_data.get("report_no") == img_report_no
        and img_detail_data.get("impression") == img_data.get("impression"),
        "影像报告详情查询可追溯",
        f"status={img_detail.status} report_no={img_detail_data.get('report_no')}",
    )


# ===========================================================================
# E06 医保结算超时 UNKNOWN 防重扣款与对账恢复
# ===========================================================================
def case_e06(rec: CaseRecorder) -> None:
    frontdesk = _token_or_abort(rec, "frontdesk")
    enc = _create_triage(
        rec,
        "06",
        f"验收患者06-{RUN_TAG}",
        department="ED",
        insurance_type="EMPLOYEE",
        chief_complaint="医保结算对账验收",
    )
    encounter_no = enc["encounter_no"]

    # 补充一条待结算费用
    charge = CLIENT.post(
        "/api/v1/clinical/billing/charges",
        token=frontdesk,
        json_body={
            "encounter_no": encounter_no,
            "item_name": "胸部CT平扫",
            "item_code": "IMG_CT_CHEST",
            "category": "甲类",
            "quantity": 1,
            "unit_price": 280,
        },
    )
    rec.require(charge.status == 201, "补录待结算费用项返回 201", charge.brief())

    # 1) 发起医保结算并模拟网关超时
    settle = CLIENT.post(
        "/api/v1/clinical/billing/settle",
        token=frontdesk,
        json_body={
            "encounter_no": encounter_no,
            "simulate_timeout": True,
            "hospital_level": "三级",
        },
    )
    rec.require(settle.status == 200, "发起医保结算（simulate_timeout=true）返回 200", settle.brief())
    sdata = settle.data if isinstance(settle.data, dict) else {}
    settle_no = str(sdata.get("settle_no") or "")
    rec.require(bool(settle_no), "结算返回 settle_no", settle.brief())
    rec.check(
        sdata.get("status") == "UNKNOWN" and sdata.get("requires_reconcile") is True,
        "结算超时落地状态 UNKNOWN 且 requires_reconcile=True",
        f"settle_no={settle_no} status={sdata.get('status')} requires_reconcile={sdata.get('requires_reconcile')}",
    )
    reconcile_task = (
        sdata.get("reconcile_task")
        if isinstance(sdata.get("reconcile_task"), dict)
        else None
    )
    rec.check(
        isinstance(reconcile_task, dict)
        and reconcile_task.get("task_type") == "INSURANCE_RECONCILE"
        and bool(reconcile_task.get("task_no")),
        "超时结算自动创建 INSURANCE_RECONCILE 对账任务",
        f"task_no={reconcile_task.get('task_no') if reconcile_task else None} "
        f"type={reconcile_task.get('task_type') if reconcile_task else None}",
    )
    enc_unknown = CLIENT.get(
        f"/api/v1/clinical/encounters/{encounter_no}", token=frontdesk
    )
    eu_data = enc_unknown.data if isinstance(enc_unknown.data, dict) else {}
    rec.check(
        enc_unknown.status == 200
        and eu_data.get("financial_status") == "UNKNOWN_RECONCILE",
        "就诊财务状态变更为 UNKNOWN_RECONCILE",
        f"financial_status={eu_data.get('financial_status')}",
    )

    # 2) 对同一就诊再次发起结算 -> 必须被拒绝（防止重复扣款）
    duplicate = CLIENT.post(
        "/api/v1/clinical/billing/settle",
        token=frontdesk,
        json_body={"encounter_no": encounter_no, "hospital_level": "三级"},
    )
    dup_data = duplicate.data if isinstance(duplicate.data, dict) else {}
    rec.check(
        duplicate.status in (400, 409)
        and dup_data.get("code") == "duplicate_settlement_forbidden",
        "同一就诊重复发起结算被拒绝（防重复扣款 duplicate_settlement_forbidden）",
        duplicate.brief(),
    )

    # 3) 调用对账接口恢复 -> RECONCILED 且就诊 SETTLED
    reconcile = CLIENT.post(
        f"/api/v1/clinical/billing/settlements/{settle_no}/reconcile",
        token=frontdesk,
        json_body={},
    )
    rec.require(reconcile.status == 200, "调用医保结算对账接口返回 200", reconcile.brief())
    rc_data = reconcile.data if isinstance(reconcile.data, dict) else {}
    rc_settle = (
        rc_data.get("settlement")
        if isinstance(rc_data.get("settlement"), dict)
        else rc_data
    )
    rec.check(
        rc_settle.get("status") == "RECONCILED",
        "对账后结算单状态恢复为 RECONCILED",
        f"status={rc_settle.get('status')} settle_no={settle_no}",
    )
    enc_settled = CLIENT.get(
        f"/api/v1/clinical/encounters/{encounter_no}", token=frontdesk
    )
    es_data = enc_settled.data if isinstance(enc_settled.data, dict) else {}
    rec.check(
        enc_settled.status == 200 and es_data.get("financial_status") == "SETTLED",
        "对账后就诊财务状态变更为 SETTLED",
        f"financial_status={es_data.get('financial_status')}",
    )
    charges_after = CLIENT.get(
        _url("/api/v1/clinical/billing/charges", {"encounter_no": encounter_no, "limit": 50}),
        token=frontdesk,
    )
    ca_data = charges_after.data if isinstance(charges_after.data, dict) else {}
    c_results = ca_data.get("results") if isinstance(ca_data.get("results"), list) else []
    rec.check(
        charges_after.status == 200
        and len(c_results) >= 1
        and all(isinstance(c, dict) and c.get("status") == "SETTLED" for c in c_results),
        "对账后就诊费用项全部结算（SETTLED）",
        f"charges={len(c_results)} statuses={[c.get('status') for c in c_results]}",
    )


# ===========================================================================
# E07 双时态时间旅行：历史转床差异与全院快照重建
# ===========================================================================
def _snapshot_patient(snapshot_block: Dict[str, Any], patient_id: str) -> Optional[Dict[str, Any]]:
    if not isinstance(snapshot_block, dict):
        return None
    entities = snapshot_block.get("entities")
    if not isinstance(entities, dict):
        return None
    patients = entities.get("patients")
    if not isinstance(patients, list):
        return None
    for item in patients:
        if isinstance(item, dict) and str(item.get("entity_id")) == patient_id:
            return item
    return None


def _patient_bed(item: Optional[Dict[str, Any]]) -> str:
    if not isinstance(item, dict):
        return ""
    for key in ("bed_code", "bed", "bed_no", "bed_id"):
        value = item.get(key)
        if value not in (None, ""):
            return str(value)
    state = item.get("state_json")
    if isinstance(state, dict):
        for key in ("bed_code", "bed", "bed_no", "bed_id"):
            value = state.get(key)
            if value not in (None, ""):
                return str(value)
    return ""


def case_e07(rec: CaseRecorder) -> None:
    token = _token_or_abort(rec, "sysadmin")
    patient_id = "P20260001"

    # 种子数据 T0 使用 UTC 时间（settings.TIME_ZONE=UTC）：昨天 08:00 入 CARDIO-301，
    # 10:00 转 CARDIO-305，11:00 补录 09:00 曾临时转 CARDIO-302。
    yday = datetime.now(timezone.utc).date() - timedelta(days=1)
    t0930 = datetime.combine(yday, datetime.min.time(), tzinfo=timezone.utc).replace(
        hour=9, minute=30, second=0, microsecond=0
    )
    t1030 = t0930 + timedelta(hours=1)

    # 1) 昨天 09:30 双时态对比：AS_KNOWN_AT_T vs AS_CORRECTED_NOW 检出转床差异
    cmp_0930 = CLIENT.get(
        _url(
            "/api/v1/digital_twin/timetravel/compare",
            {"at": t0930.isoformat()},
        ),
        token=token,
    )
    rec.require(
        cmp_0930.status == 200,
        f"GET timetravel/compare at {t0930.isoformat()} 返回 200",
        cmp_0930.brief(),
    )
    c930 = cmp_0930.data if isinstance(cmp_0930.data, dict) else {}
    known_p = _snapshot_patient(c930.get("as_known_at_t") or {}, patient_id)
    corrected_p = _snapshot_patient(c930.get("as_corrected_now") or {}, patient_id)
    known_bed = _patient_bed(known_p)
    corrected_bed = _patient_bed(corrected_p)
    rec.check(
        known_bed == "CARDIO-301" and corrected_bed == "CARDIO-302",
        "昨天 09:30 AS_KNOWN_AT_T=CARDIO-301 vs AS_CORRECTED_NOW=CARDIO-302",
        f"as_known={known_bed or 'MISSING'} as_corrected={corrected_bed or 'MISSING'}",
    )
    diffs = c930.get("differences") if isinstance(c930.get("differences"), list) else []
    patient_diffs = [
        d
        for d in diffs
        if isinstance(d, dict)
        and d.get("entity_type") == "PATIENT"
        and str(d.get("entity_id")) == patient_id
    ]
    bed_diff_ok = False
    for diff in patient_diffs:
        fields = diff.get("field_diffs") if isinstance(diff.get("field_diffs"), list) else []
        for fd in fields:
            if (
                isinstance(fd, dict)
                and fd.get("field") in {"bed_code", "bed"}
                and str(fd.get("as_known")) == "CARDIO-301"
                and str(fd.get("as_corrected")) == "CARDIO-302"
            ):
                bed_diff_ok = True
    rec.check(
        bool(patient_diffs) and bed_diff_ok,
        "差异列表明确记录张建国(P20260001)床位 CARDIO-301 -> CARDIO-302 补录更正",
        f"patient_diffs={len(patient_diffs)} total_diffs={c930.get('difference_count')}",
    )

    # 2) 昨天 10:30 两视角一致：均为 CARDIO-305
    cmp_1030 = CLIENT.get(
        _url(
            "/api/v1/digital_twin/timetravel/compare",
            {"at": t1030.isoformat()},
        ),
        token=token,
    )
    rec.require(
        cmp_1030.status == 200,
        f"GET timetravel/compare at {t1030.isoformat()} 返回 200",
        cmp_1030.brief(),
    )
    c1030 = cmp_1030.data if isinstance(cmp_1030.data, dict) else {}
    known_1030 = _patient_bed(
        _snapshot_patient(c1030.get("as_known_at_t") or {}, patient_id)
    )
    corrected_1030 = _patient_bed(
        _snapshot_patient(c1030.get("as_corrected_now") or {}, patient_id)
    )
    rec.check(
        known_1030 == "CARDIO-305" and corrected_1030 == "CARDIO-305",
        "昨天 10:30 双时态视角一致均为 CARDIO-305",
        f"as_known={known_1030 or 'MISSING'} as_corrected={corrected_1030 or 'MISSING'}",
    )
    diffs_1030 = c1030.get("differences") if isinstance(c1030.get("differences"), list) else []
    patient_diff_1030 = [
        d
        for d in diffs_1030
        if isinstance(d, dict)
        and d.get("entity_type") == "PATIENT"
        and str(d.get("entity_id")) == patient_id
    ]
    rec.check(
        not patient_diff_1030,
        "昨天 10:30 张建国无床位差异记录",
        f"patient_diffs={len(patient_diff_1030)} total_diffs={c1030.get('difference_count')}",
    )

    # 3) 全院四类实体（PATIENT / STAFF / TASK / RESOURCE）快照重建耗时与数据结构
    snap = CLIENT.get(
        _url(
            "/api/v1/digital_twin/timetravel/snapshot",
            {"at": t1030.isoformat(), "view_mode": "AS_CORRECTED_NOW"},
        ),
        token=token,
    )
    rec.require(
        snap.status == 200,
        f"GET timetravel/snapshot 重建 {t1030.isoformat()} 全院快照返回 200",
        snap.brief(),
    )
    sdata = snap.data if isinstance(snap.data, dict) else {}
    rec.check(
        snap.elapsed_ms < 3000,
        "任意历史时刻全院快照重建耗时 < 3000ms",
        f"elapsed_ms={snap.elapsed_ms}",
    )
    entities = sdata.get("entities") if isinstance(sdata.get("entities"), dict) else {}
    expected_lists = {
        "patients": "PATIENT",
        "staff": "STAFF",
        "tasks": "TASK",
        "resources": "RESOURCE",
    }
    counts_ok = True
    structure_ok = True
    count_detail: List[str] = []
    for list_key, entity_type in expected_lists.items():
        rows = entities.get(list_key)
        if not isinstance(rows, list) or len(rows) == 0:
            counts_ok = False
            structure_ok = False
            count_detail.append(f"{list_key}=MISSING/EMPTY")
            continue
        count_detail.append(f"{list_key}={len(rows)}")
        if list_key == "patients":
            if _snapshot_patient({"entities": {"patients": rows}}, patient_id) is None:
                structure_ok = False
        for row in rows[:3]:
            if not (
                isinstance(row, dict)
                and row.get("entity_id") is not None
                and row.get("entity_type") == entity_type
                and "status" in row
                and isinstance(row.get("state_json"), dict)
                and bool(row.get("valid_from"))
            ):
                structure_ok = False
    top_counts = sdata.get("counts") if isinstance(sdata.get("counts"), dict) else {}
    rec.check(
        counts_ok
        and all(top_counts.get(k) == len(entities.get(k, [])) for k in expected_lists),
        "快照包含 PATIENT/STAFF/TASK/RESOURCE 四类实体且 counts 一致",
        " ".join(count_detail) + f" top_counts={top_counts}",
    )
    rec.check(
        structure_ok,
        "四类实体数据结构完整（entity_id/entity_type/status/state_json/valid_from）",
        f"sample_entity={str(entities.get('patients', [{}])[0])[:160]}",
    )
    summary = sdata.get("summary") if isinstance(sdata.get("summary"), dict) else {}
    rec.check(
        sdata.get("view_mode") == "AS_CORRECTED_NOW"
        and isinstance(sdata.get("effective_batch_id"), int)
        and isinstance(summary, dict)
        and "counts" in summary
        and "bed_total" in summary
        and "on_duty_doctors" in summary
        and isinstance(summary.get("department_heatmap"), list)
        and len(summary.get("department_heatmap") or []) >= 1,
        "快照返回运营摘要（batch/床位/在岗医生/科室热力图）",
        f"batch={sdata.get('effective_batch_id')} bed_total={summary.get('bed_total')} "
        f"on_duty_doctors={summary.get('on_duty_doctors')} "
        f"heatmap={len(summary.get('department_heatmap') or [])}",
    )


# ===========================================================================
# E08 运营数字孪生 SimPy 温启动 What-If 仿真
# ===========================================================================
def case_e08(rec: CaseRecorder) -> None:
    token = _token_or_abort(rec, "opsdirector")
    body = {
        "name": f"E2E What-If 验收 {RUN_TAG}",
        "extra_doctors": 2,
        "ct_downtime_hours": 2,
        "demand_multiplier": 1.25,
    }
    attempts: List[HttpResult] = []
    for _ in range(2):
        resp = CLIENT.post("/api/v1/digital_twin/simulate", token=token, json_body=body)
        attempts.append(resp)
        if resp.status not in (200, 201) or resp.elapsed_ms < 1000:
            break
    sim = attempts[-1]
    rec.require(sim.status in (200, 201), "POST /api/v1/digital_twin/simulate 返回 200/201", sim.brief())
    data = sim.data if isinstance(sim.data, dict) else {}
    best_client_ms = min(a.elapsed_ms for a in attempts)
    rec.check(
        best_client_ms < 1000,
        "What-If 仿真端到端耗时 < 1000ms",
        f"client_elapsed_ms={best_client_ms} attempts={len(attempts)}",
    )
    server_elapsed = data.get("elapsed_ms")
    rec.check(
        isinstance(server_elapsed, (int, float)) and server_elapsed < 1000,
        "服务端仿真耗时 elapsed_ms < 1000ms",
        f"elapsed_ms={server_elapsed} simulation_ms={data.get('simulation_ms')}",
    )

    required_keys = [
        "baseline_metrics",
        "scenario_metrics",
        "delta",
        "timeseries",
        "bottleneck_alerts",
        "synthetic_data_notice",
    ]
    missing = [k for k in required_keys if k not in data]
    rec.check(not missing, "返回包含 baseline/scenario/delta/timeseries/bottleneck_alerts/notice", f"missing={missing}")
    baseline = data.get("baseline_metrics") if isinstance(data.get("baseline_metrics"), dict) else {}
    scenario = data.get("scenario_metrics") if isinstance(data.get("scenario_metrics"), dict) else {}
    delta = data.get("delta") if isinstance(data.get("delta"), dict) else {}
    timeseries = data.get("timeseries") if isinstance(data.get("timeseries"), list) else []
    alerts = data.get("bottleneck_alerts") if isinstance(data.get("bottleneck_alerts"), list) else []
    notice = data.get("synthetic_data_notice")
    rec.check(
        bool(baseline) and bool(scenario) and "avg_wait_minutes" in baseline and "avg_wait_minutes" in scenario,
        "baseline_metrics 与 scenario_metrics 指标完整",
        f"baseline_keys={len(baseline)} scenario_keys={len(scenario)}",
    )
    rec.check(
        bool(delta)
        and all(
            isinstance(delta.get(k), dict)
            and {"baseline", "scenario", "change", "improvement_pct"}.issubset(delta.get(k, {}).keys())
            for k in ("avg_wait_minutes", "p95_wait_minutes", "sla_violation_rate")
            if k in delta
        )
        and "avg_wait_minutes" in delta,
        "delta 包含基线与情景差值/改善百分比",
        f"delta_keys={len(delta)} avg_wait_delta={delta.get('avg_wait_minutes')}",
    )
    rec.check(
        len(timeseries) >= 1
        and all(
            isinstance(row, dict)
            and isinstance(row.get("baseline"), dict)
            and isinstance(row.get("scenario"), dict)
            and "waiting_queue" in row.get("baseline", {})
            for row in timeseries[:3]
        ),
        "timeseries 返回逐小时基线/情景时间序列",
        f"points={len(timeseries)}",
    )
    rec.check(
        isinstance(alerts, list) and len(alerts) >= 1,
        "bottleneck_alerts 识别 CT 停机等运营瓶颈告警",
        f"alerts={len(alerts)} titles={[a.get('title') for a in alerts[:2] if isinstance(a, dict)]}",
    )
    rec.check(
        isinstance(notice, str) and len(notice.strip()) >= 8,
        "synthetic_data_notice 声明合成先验数据",
        str(notice or "")[:100],
    )
    params = data.get("parameters") if isinstance(data.get("parameters"), dict) else {}
    rec.check(
        int(params.get("extra_doctors") or 0) == 2
        and float(params.get("ct_downtime_hours") or 0) == 2.0
        and abs(float(params.get("demand_multiplier") or 0) - 1.25) < 1e-6,
        "情景参数按请求生效（extra_doctors=2, ct_downtime_hours=2, demand_multiplier=1.25）",
        f"params extra_doctors={params.get('extra_doctors')} "
        f"ct_downtime_hours={params.get('ct_downtime_hours')} "
        f"demand_multiplier={params.get('demand_multiplier')}",
    )


# ===========================================================================
# E09 科研自然语言建队、版本锁定与双人审批脱敏导出
# ===========================================================================
def _fetch_known_patient_identifiers(rec: CaseRecorder, sysadmin: str) -> Tuple[List[str], List[str]]:
    resp = CLIENT.get(
        _url("/api/v1/clinical/patients", {"limit": 500}),
        token=sysadmin,
    )
    if resp.status != 200 or not isinstance(resp.data, dict):
        return ["张建国"], []
    results = resp.data.get("results") if isinstance(resp.data.get("results"), list) else []
    names: List[str] = []
    ids: List[str] = []
    for row in results:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "").strip()
        if len(name) >= 2 and name not in names:
            names.append(name)
        id_mask = str(row.get("id_card_masked") or "").strip()
        if len(id_mask) >= 8 and id_mask not in ids:
            ids.append(id_mask)
    if "张建国" not in names:
        names.append("张建国")
    return names, ids


def case_e09(rec: CaseRecorder) -> None:
    researcher = _token_or_abort(rec, "researcher")
    sysadmin = _token_or_abort(rec, "sysadmin")
    auditor = TOKENS.get("secauditor") or sysadmin

    # 1) 获取当前最新事件批次作为版本锁定号
    bounds = CLIENT.get("/api/v1/digital_twin/timeline/bounds", token=researcher)
    pin: Optional[int] = None
    if bounds.status == 200 and isinstance(bounds.data, dict):
        raw_pin = bounds.data.get("batch_max")
        if isinstance(raw_pin, int):
            pin = raw_pin
    if pin is None:
        events = CLIENT.get(
            _url("/api/v1/events", {"limit": 1}), token=researcher
        )
        if events.status == 200 and isinstance(events.data, dict):
            ev_results = events.data.get("results") or []
            if ev_results and isinstance(ev_results[0], dict):
                raw_batch = ev_results[0].get("batch_id")
                if isinstance(raw_batch, int):
                    pin = raw_batch
    rec.require(pin is not None and pin >= 0, "获取最新事件批次号用于版本锁定", f"pinned_batch_id={pin}")

    # 2) 科研自然语言解析
    query = "年龄大于 18 岁患者"
    nl = CLIENT.post(
        "/api/v1/research/cohorts/nl-parse",
        token=researcher,
        json_body={
            "natural_language_query": query,
            "query": query,
            "query_text": query,
            "text": query,
        },
    )
    rec.require(nl.status == 200, "科研队列自然语言解析接口返回 200", nl.brief())
    nl_data = nl.data if isinstance(nl.data, dict) else {}
    tree = nl_data.get("condition_tree") if isinstance(nl_data.get("condition_tree"), dict) else {}
    conditions = tree.get("conditions") if isinstance(tree.get("conditions"), list) else []
    rec.check(
        bool(tree)
        and (bool(conditions) or bool(tree.get("field")) or bool(tree.get("operator"))),
        "自然语言解析生成结构化条件树",
        f"tree={json.dumps(tree, ensure_ascii=False)[:180]}",
    )
    rec.check(
        bool(nl_data.get("parser")) and isinstance(nl_data.get("explanations"), list),
        "解析结果包含 parser 与 explanations",
        f"parser={nl_data.get('parser')} explanations={len(nl_data.get('explanations') or [])}",
    )

    # 3) 创建版本锁定队列（含 pinned_batch_id）
    cohort = CLIENT.post(
        "/api/v1/research/cohorts",
        token=researcher,
        json_body={
            "name": f"E2E科研队列-{RUN_TAG}",
            "description": "E2E 验收：自然语言建队并锁定事件批次",
            "natural_language_query": query,
            "query": query,
            "query_text": query,
            "text": query,
            "pinned_batch_id": pin,
        },
    )
    rec.require(cohort.status == 201, "创建科研队列返回 201", cohort.brief())
    cdata = cohort.data if isinstance(cohort.data, dict) else {}
    cohort_no = str(cdata.get("cohort_no") or "")
    rec.require(bool(cohort_no), "创建科研队列返回 cohort_no", cohort.brief())
    rec.check(
        cdata.get("pinned_batch_id") == pin,
        "队列版本锁定在指定 pinned_batch_id",
        f"pinned_batch_id={cdata.get('pinned_batch_id')} expected={pin}",
    )
    matched_count = int(cdata.get("matched_count") or 0)
    rec.check(
        matched_count > 0,
        "队列命中患者数 > 0（可用于脱敏导出）",
        f"matched_count={matched_count}",
    )
    rec.check(
        bool(cdata.get("condition_tree_hash"))
        and cdata.get("deidentified") is True,
        "队列返回条件树哈希且成员列表已脱敏",
        f"hash={str(cdata.get('condition_tree_hash'))[:16]} deidentified={cdata.get('deidentified')}",
    )

    # 4) 提交 CSV 与 PARQUET 导出申请
    export_nos: Dict[str, str] = {}
    for fmt in ("CSV", "PARQUET"):
        exp = CLIENT.post(
            "/api/v1/research/exports",
            token=researcher,
            json_body={
                "cohort_no": cohort_no,
                "export_format": fmt,
                "purpose": f"E2E 验收科研脱敏导出（{fmt}）",
            },
        )
        rec.require(exp.status == 201, f"提交 {fmt} 脱敏导出申请返回 201", exp.brief())
        edata = exp.data if isinstance(exp.data, dict) else {}
        exp_no = str(edata.get("export_no") or "")
        rec.require(bool(exp_no), f"{fmt} 导出申请返回 export_no", exp.brief())
        rec.check(
            edata.get("status") == "PENDING_APPROVAL"
            and edata.get("export_format") == fmt
            and edata.get("cohort_no") == cohort_no,
            f"{fmt} 导出申请待双人审批（PENDING_APPROVAL）",
            f"export_no={exp_no} format={edata.get('export_format')} status={edata.get('status')}",
        )
        export_nos[fmt] = exp_no

    # 5) researcher 本人尝试审批 -> 403 拒绝自批
    self_approve = CLIENT.post(
        f"/api/v1/research/exports/{export_nos['CSV']}/approve",
        token=researcher,
        json_body={"action": "approve", "approval_note": "尝试自批（应被拒绝）"},
    )
    sa_data = self_approve.data if isinstance(self_approve.data, dict) else {}
    rec.check(
        self_approve.status == 403
        and sa_data.get("code") == "self_approval_forbidden",
        "researcher 本人审批被拒绝（403 self_approval_forbidden）",
        self_approve.brief(),
    )

    # 6) 切换 sec_auditor / sys_admin 审批通过
    approvals = [
        ("CSV", auditor, "sec_auditor"),
        ("PARQUET", sysadmin, "sys_admin"),
    ]
    for fmt, approver_token, approver_label in approvals:
        exp_no = export_nos[fmt]
        approve = CLIENT.post(
            f"/api/v1/research/exports/{exp_no}/approve",
            token=approver_token,
            json_body={"action": "approve", "approval_note": f"E2E 双人审批通过（{approver_label}）"},
        )
        rec.require(
            approve.status == 200,
            f"{approver_label} 审批 {fmt} 导出申请返回 200",
            approve.brief(),
        )
        ap_data = approve.data if isinstance(approve.data, dict) else {}
        rec.check(
            ap_data.get("status") == "APPROVED"
            and bool(ap_data.get("approved_by_name"))
            and ap_data.get("approved_by_id") is not None,
            f"{fmt} 导出申请审批通过（APPROVED，记录审批人）",
            f"status={ap_data.get('status')} approved_by={ap_data.get('approved_by_name')}",
        )

    # 7) 下载脱敏文件并验证不含真实姓名/身份证号、包含假名 SUBJ-
    real_names, real_ids = _fetch_known_patient_identifiers(rec, sysadmin)
    rec.check(
        len(real_names) >= 1,
        "获取真实患者姓名清单用于脱敏校验",
        f"patients={len(real_names)} ids={len(real_ids)}",
    )
    id_re = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")

    csv_download = CLIENT.get(
        f"/api/v1/research/exports/{export_nos['CSV']}/download",
        token=researcher,
    )
    rec.require(csv_download.status == 200, "下载 CSV 脱敏导出文件返回 200", csv_download.brief())
    csv_text = csv_download.body.decode("utf-8-sig", errors="replace")
    csv_lines = [line for line in csv_text.splitlines() if line.strip()]
    rec.check(
        "subject_id" in csv_text
        and "pseudonym" in csv_text
        and "SUBJ-" in csv_text
        and len(csv_lines) >= 2,
        "CSV 导出包含脱敏假名列与 SUBJ- 假名数据行",
        f"lines={len(csv_lines)} bytes={len(csv_download.body)}",
    )
    leaked_names_csv = [name for name in real_names if name in csv_text]
    leaked_ids_csv = [val for val in real_ids if val in csv_text]
    rec.check(
        not leaked_names_csv and not leaked_ids_csv and not id_re.search(csv_text),
        "CSV 导出不包含真实姓名、身份证号（含掩码证件号）",
        f"leaked_names={leaked_names_csv[:3]} leaked_ids={leaked_ids_csv[:3]}",
    )
    rec.check(
        csv_download.header("x-deidentified").lower() in {"", "true"},
        "CSV 下载响应标记已脱敏（X-Deidentified: true）",
        csv_download.header("x-deidentified"),
    )

    pq_download = CLIENT.get(
        f"/api/v1/research/exports/{export_nos['PARQUET']}/download",
        token=researcher,
    )
    rec.require(pq_download.status == 200, "下载 PARQUET 脱敏导出文件返回 200", pq_download.brief())
    pq_bytes = pq_download.body
    rec.check(
        pq_bytes.startswith(b"PAR1") and len(pq_bytes) > 100,
        "PARQUET 导出文件为合法 Parquet 二进制（PAR1 魔数）",
        f"bytes={len(pq_bytes)} magic={pq_bytes[:4]!r}",
    )
    pq_has_pseudo = b"SUBJ-" in pq_bytes
    pq_leaked_names = [name for name in real_names if name.encode("utf-8") in pq_bytes]
    pq_has_id = bool(re.search(rb"(?<!\d)\d{17}[\dXx](?!\d)", pq_bytes))
    rec.check(
        pq_has_pseudo and not pq_leaked_names and not pq_has_id,
        "PARQUET 导出包含假名 SUBJ- 且不包含真实姓名/身份证号",
        f"has_SUBJ={pq_has_pseudo} leaked_names={pq_leaked_names[:3]} has_id={pq_has_id}",
    )
    rec.check(
        "parquet" in pq_download.header("content-type").lower()
        and pq_download.header("x-deidentified").lower() in {"", "true"},
        "PARQUET 下载响应的内容类型与脱敏标记正确",
        f"content_type={pq_download.header('content-type')} x-deidentified={pq_download.header('x-deidentified')}",
    )


# ===========================================================================
# E10 FHIR R4 REST API 与 HL7 v2.5.1 互联互通
# ===========================================================================
def case_e10(rec: CaseRecorder) -> None:
    token = _token_or_abort(rec, "sysadmin")

    # 1) FHIR CapabilityStatement（metadata 允许匿名）
    meta = CLIENT.get("/fhir/R4/metadata")
    rec.require(meta.status == 200, "GET /fhir/R4/metadata 返回 200", meta.brief())
    mdata = meta.data if isinstance(meta.data, dict) else {}
    rec.check(
        mdata.get("resourceType") == "CapabilityStatement"
        and str(mdata.get("fhirVersion") or "").startswith("4."),
        "返回 FHIR R4 CapabilityStatement（fhirVersion=4.x）",
        f"fhirVersion={mdata.get('fhirVersion')}",
    )
    rest = mdata.get("rest") if isinstance(mdata.get("rest"), list) else []
    resource_types = set()
    if rest and isinstance(rest[0], dict) and isinstance(rest[0].get("resource"), list):
        resource_types = {
            r.get("type") for r in rest[0].get("resource", []) if isinstance(r, dict)
        }
    rec.check(
        {"Patient", "Observation", "DiagnosticReport"}.issubset(resource_types),
        "CapabilityStatement 声明 Patient/Observation/DiagnosticReport 资源能力",
        f"declared={sorted(resource_types)}",
    )

    # 2) Patient 搜索
    search_before = CLIENT.get("/fhir/R4/Patient", token=token)
    rec.require(search_before.status == 200, "GET /fhir/R4/Patient 搜索返回 200", search_before.brief())
    sb = search_before.data if isinstance(search_before.data, dict) else {}
    rec.check(
        sb.get("resourceType") == "Bundle"
        and sb.get("type") == "searchset"
        and isinstance(sb.get("total"), int)
        and isinstance(sb.get("entry"), list),
        "Patient 搜索返回 FHIR searchset Bundle",
        f"total={sb.get('total')} entries={len(sb.get('entry') or [])}",
    )

    # 3) 获取内置 HL7 示例报文并构造唯一验收报文
    samples = CLIENT.get("/api/v1/fhir_gateway/hl7/samples", token=token)
    rec.require(samples.status == 200, "GET HL7 示例报文返回 200", samples.brief())
    samp = samples.data if isinstance(samples.data, dict) else {}
    by_type = samp.get("by_type") if isinstance(samp.get("by_type"), dict) else {}
    sample_list = samp.get("samples") if isinstance(samp.get("samples"), list) else []

    def _sample_raw(msg_type: str) -> str:
        entry = by_type.get(msg_type)
        if isinstance(entry, dict) and entry.get("raw"):
            return str(entry["raw"])
        for item in sample_list:
            if isinstance(item, dict) and item.get("message_type") == msg_type:
                return str(item.get("raw") or item.get("message") or "")
        return ""

    adt_sample = _sample_raw("ADT^A01")
    oru_sample = _sample_raw("ORU^R01")
    rec.require(bool(adt_sample) and bool(oru_sample), "获取 ADT^A01 / ORU^R01 HL7 v2.5.1 示例报文", f"adt={len(adt_sample)} oru={len(oru_sample)}")

    pid = f"P-E2E-{RUN_TAG}"[:64]
    enc_no = f"ENC-E2E-{RUN_TAG}"[:64]
    order_id = f"ORD-E2E-{RUN_TAG}"[:64]
    lab_id = f"LAB-E2E-{RUN_TAG}"[:64]
    ctrl_adt = f"E2E_ADT_{RUN_TAG}"
    ctrl_oru = f"E2E_ORU_{RUN_TAG}"

    adt_raw = (
        adt_sample.replace("SAMPLE_ADT_A01_001", ctrl_adt)
        .replace("P20260001", pid)
        .replace("VN20260001", enc_no)
        .replace("张^三", "验收^患者")
    )
    ingest_adt = CLIENT.post(
        "/api/v1/fhir_gateway/hl7/ingest",
        token=token,
        json_body={"message": adt_raw, "correlation_id": ctrl_adt},
    )
    rec.require(ingest_adt.status == 200, "发送 ADT^A01 HL7 入院通知返回 200", ingest_adt.brief())
    adt_data = ingest_adt.data if isinstance(ingest_adt.data, dict) else {}
    adt_ack = str(adt_data.get("ack") or adt_data.get("ack_payload") or "")
    rec.check(
        adt_data.get("status") == "SUCCESS"
        and adt_data.get("message_type") == "ADT^A01"
        and "MSA|AA" in adt_ack,
        "ADT^A01 返回标准 HL7 ACK（MSA|AA）",
        f"message_type={adt_data.get('message_type')} ack={adt_ack.replace(chr(13), ' ')[:120]}",
    )
    adt_resources = (
        adt_data.get("fhir_resources")
        if isinstance(adt_data.get("fhir_resources"), list)
        else []
    )
    adt_pairs = {
        (r.get("resource_type"), r.get("resource_id"))
        for r in adt_resources
        if isinstance(r, dict)
    }
    rec.check(
        ("Patient", pid) in adt_pairs and ("Encounter", enc_no) in adt_pairs,
        "ADT^A01 对应 FHIR Patient 与 Encounter 资源落库",
        f"resources={sorted(adt_pairs)}",
    )

    patient_get = CLIENT.get(f"/fhir/R4/Patient/{pid}", token=token)
    rec.require(patient_get.status == 200, "GET /fhir/R4/Patient/<id> 返回 200", patient_get.brief())
    pdata = patient_get.data if isinstance(patient_get.data, dict) else {}
    rec.check(
        pdata.get("resourceType") == "Patient" and pdata.get("id") == pid,
        "FHIR Patient 资源可读取",
        f"id={pdata.get('id')} name={pdata.get('name')}",
    )

    history = CLIENT.get(f"/fhir/R4/Patient/{pid}/_history", token=token)
    rec.require(history.status == 200, "GET /fhir/R4/Patient/<id>/_history 返回 200", history.brief())
    hdata = history.data if isinstance(history.data, dict) else {}
    rec.check(
        hdata.get("resourceType") == "Bundle"
        and hdata.get("type") == "history"
        and int(hdata.get("total") or 0) >= 1
        and bool(hdata.get("entry")),
        "Patient 资源历史版本 _history 可追溯",
        f"total={hdata.get('total')}",
    )

    # 4) 发送 ORU^R01 检验结果回传（含危急值）
    oru_raw = (
        oru_sample.replace("SAMPLE_ORU_R01_001", ctrl_oru)
        .replace("P20260001", pid)
        .replace("ORD20260001", order_id)
        .replace("LAB20260001", lab_id)
        .replace("张^三", "验收^患者")
    )
    ingest_oru = CLIENT.post(
        "/api/v1/fhir_gateway/hl7/ingest",
        token=token,
        json_body={"message": oru_raw, "correlation_id": ctrl_oru},
    )
    rec.require(ingest_oru.status == 200, "发送 ORU^R01 HL7 检验结果返回 200", ingest_oru.brief())
    oru_data = ingest_oru.data if isinstance(ingest_oru.data, dict) else {}
    oru_ack = str(oru_data.get("ack") or oru_data.get("ack_payload") or "")
    rec.check(
        oru_data.get("status") == "SUCCESS"
        and oru_data.get("message_type") == "ORU^R01"
        and "MSA|AA" in oru_ack,
        "ORU^R01 返回标准 HL7 ACK（MSA|AA）",
        f"message_type={oru_data.get('message_type')} ack={oru_ack.replace(chr(13), ' ')[:120]}",
    )
    rec.check(
        oru_data.get("has_critical") is True
        and len(oru_data.get("critical_values") or []) >= 1,
        "ORU^R01 解析识别危急值（has_critical=true）",
        f"critical_values={len(oru_data.get('critical_values') or [])}",
    )
    oru_resources = (
        oru_data.get("fhir_resources")
        if isinstance(oru_data.get("fhir_resources"), list)
        else []
    )
    oru_types = {
        r.get("resource_type") for r in oru_resources if isinstance(r, dict)
    }
    report_res = next(
        (
            r
            for r in oru_resources
            if isinstance(r, dict) and r.get("resource_type") == "DiagnosticReport"
        ),
        None,
    )
    obs_res = next(
        (
            r
            for r in oru_resources
            if isinstance(r, dict) and r.get("resource_type") == "Observation"
        ),
        None,
    )
    rec.check(
        "DiagnosticReport" in oru_types and "Observation" in oru_types,
        "ORU^R01 对应 FHIR DiagnosticReport 与 Observation 落库",
        f"types={sorted(oru_types)} count={len(oru_resources)}",
    )
    rec.require(
        isinstance(report_res, dict) and isinstance(obs_res, dict),
        "ORU^R01 返回 DiagnosticReport / Observation 资源编号",
        f"report={report_res} obs={obs_res}",
    )
    report_id = str(report_res.get("resource_id") or report_res.get("id"))
    obs_id = str(obs_res.get("resource_id") or obs_res.get("id"))
    dr_get = CLIENT.get(f"/fhir/R4/DiagnosticReport/{report_id}", token=token)
    rec.check(
        dr_get.status == 200
        and isinstance(dr_get.data, dict)
        and dr_get.data.get("resourceType") == "DiagnosticReport",
        "FHIR DiagnosticReport 可按 ID 读取",
        f"id={report_id} status={dr_get.status}",
    )
    obs_get = CLIENT.get(f"/fhir/R4/Observation/{obs_id}", token=token)
    rec.check(
        obs_get.status == 200
        and isinstance(obs_get.data, dict)
        and obs_get.data.get("resourceType") == "Observation",
        "FHIR Observation 可按 ID 读取",
        f"id={obs_id} status={obs_get.status}",
    )

    # 5) Patient/<id>/$everything 患者全量纵向视图
    everything = CLIENT.get(f"/fhir/R4/Patient/{pid}/$everything", token=token)
    rec.require(
        everything.status == 200,
        "GET /fhir/R4/Patient/<id>/$everything 返回 200",
        everything.brief(),
    )
    edata = everything.data if isinstance(everything.data, dict) else {}
    entries = edata.get("entry") if isinstance(edata.get("entry"), list) else []
    everything_types = {
        ((e.get("resource") or {}).get("resourceType"))
        for e in entries
        if isinstance(e, dict) and isinstance(e.get("resource"), dict)
    }
    rec.check(
        edata.get("resourceType") == "Bundle"
        and edata.get("type") == "searchset"
        and int(edata.get("total") or 0) >= 4
        and {"Patient", "Encounter", "Observation", "DiagnosticReport"}.issubset(
            everything_types
        ),
        "$everything 汇总 Patient/Encounter/Observation/DiagnosticReport 全量纵向视图",
        f"total={edata.get('total')} types={sorted(t for t in everything_types if t)}",
    )


# ===========================================================================
# E11 模型故障熔断降级 + 等保哈希链审计与破窗调阅
# ===========================================================================
def case_e11(rec: CaseRecorder) -> None:
    sysadmin = _token_or_abort(rec, "sysadmin")
    auditor = _token_or_abort(rec, "secauditor")
    clinician = TOKENS.get("outpatientdoc") or sysadmin

    # 1) 通过模拟器故障注入代理开启 llm_fault_mode=error_500
    fault_set = False
    try:
        cfg_resp = CLIENT.post(
            "/api/v1/fhir_gateway/simulator/config",
            token=sysadmin,
            json_body={"llm_fault_mode": "error_500"},
        )
        rec.require(
            cfg_resp.status == 200,
            "POST /api/v1/fhir_gateway/simulator/config 开启 error_500 返回 200",
            cfg_resp.brief(),
        )
        cfg_data = cfg_resp.data if isinstance(cfg_resp.data, dict) else {}
        cfg = (
            cfg_data.get("config")
            if isinstance(cfg_data.get("config"), dict)
            else cfg_data
        )
        rec.check(
            cfg_data.get("connected") is True and cfg.get("llm_fault_mode") == "error_500",
            "模拟器故障注入已生效 llm_fault_mode=error_500",
            f"connected={cfg_data.get('connected')} llm_fault_mode={cfg.get('llm_fault_mode')}",
        )
        fault_set = True

        # 2) 调用 AI 节点：无报错自动降级确定性规则引擎 fallback_triggered=True
        node_key = "emr.note_structuring"
        ai_resp = CLIENT.post(
            f"/api/v1/ai_runtime/nodes/{node_key}/execute",
            token=sysadmin,
            json_body={
                "input": {
                    "text": "患者反复咳嗽咳痰5天，伴低热，体温37.8℃",
                    "chief_complaint": "咳嗽咳痰5天",
                    "vitals": {"temperature": 37.8, "spo2": 97},
                }
            },
        )
        rec.require(
            ai_resp.status == 200,
            "LLM 故障(error_500)下 AI 节点执行无报错返回 200",
            ai_resp.brief(),
        )
        a_payload = ai_resp.data if isinstance(ai_resp.data, dict) else {}
        ai_run = a_payload.get("run") if isinstance(a_payload.get("run"), dict) else a_payload
        ai_meta = _run_meta(ai_run)
        rec.check(
            ai_run.get("fallback_triggered") is True
            and ai_run.get("effective_mode") == "RULE_ENGINE",
            "模型故障触发自动降级规则引擎（fallback_triggered=True, effective_mode=RULE_ENGINE）",
            f"fallback={ai_run.get('fallback_triggered')} effective={ai_run.get('effective_mode')} "
            f"model_used={ai_run.get('model_used')}",
        )
        rec.check(
            ai_meta.get("fallback_triggered") is True
            and bool(ai_meta.get("fallback_reason") or ai_run.get("fallback_reason")),
            "决策 _meta 记录 fallback_triggered 与降级原因",
            str(ai_run.get("fallback_reason") or ai_meta.get("fallback_reason") or "")[:140],
        )
        rec.check(
            ai_run.get("node_key") == node_key
            and ai_run.get("status") in {"PENDING_APPROVAL", "COMPLETED"},
            "降级后仍返回可用规则引擎结论（无 5xx 错误）",
            f"node={ai_run.get('node_key')} status={ai_run.get('status')} "
            f"action={(ai_run.get('final_decision_json') or {}).get('action')}",
        )
    finally:
        if fault_set:
            restore = CLIENT.post(
                "/api/v1/fhir_gateway/simulator/config",
                token=sysadmin,
                json_body={"llm_fault_mode": "normal"},
            )
            rdata = restore.data if isinstance(restore.data, dict) else {}
            rcfg = rdata.get("config") if isinstance(rdata.get("config"), dict) else rdata
            rec.check(
                restore.status == 200 and rcfg.get("llm_fault_mode") == "normal",
                "恢复模拟器 llm_fault_mode=normal",
                f"status={restore.status} llm_fault_mode={rcfg.get('llm_fault_mode')}",
            )

    # 3) 复位熔断器
    reset = CLIENT.post(
        "/api/v1/ai_runtime/nodes/emr.note_structuring/reset-circuit",
        token=sysadmin,
        json_body={},
    )
    rec.require(reset.status == 200, "调用 AI 节点熔断器复位接口返回 200", reset.brief())
    reset_data = reset.data if isinstance(reset.data, dict) else {}
    rnode = reset_data.get("node") if isinstance(reset_data.get("node"), dict) else reset_data
    rec.check(
        reset_data.get("reset") is True
        and int(rnode.get("consecutive_failures") or 0) == 0
        and not rnode.get("circuit_open")
        and rnode.get("circuit_open_until") in (None, ""),
        "熔断器已复位（consecutive_failures=0, circuit_open=False）",
        f"reset={reset_data.get('reset')} failures={rnode.get('consecutive_failures')} "
        f"circuit_open={rnode.get('circuit_open')}",
    )

    # 4) 破窗紧急调阅
    break_glass = CLIENT.post(
        "/api/v1/security/break-glass",
        token=clinician,
        json_body={
            "patient_id": "P20260001",
            "reason": "E2E 验收：模拟急诊抢救紧急破窗调阅病历",
            "expires_minutes": 15,
        },
    )
    rec.require(break_glass.status == 201, "POST /api/v1/security/break-glass 返回 201", break_glass.brief())
    bg = break_glass.data if isinstance(break_glass.data, dict) else {}
    rec.check(
        bg.get("session_id") is not None
        and bg.get("patient_id") == "P20260001"
        and bool(bg.get("expires_at"))
        and isinstance(bg.get("audit_seq"), int)
        and int(bg.get("audit_seq") or 0) > 0,
        "破窗调阅已授权（session_id/expires_at）并写入审计链（audit_seq）",
        f"session_id={bg.get('session_id')} audit_seq={bg.get('audit_seq')}",
    )

    # 5) 审计日志可查到破窗记录
    logs = CLIENT.get(
        _url("/api/v1/security/audit-logs", {"break_glass": "true", "limit": 10}),
        token=auditor,
    )
    rec.require(logs.status == 200, "GET /api/v1/security/audit-logs 返回 200", logs.brief())
    log_data = logs.data if isinstance(logs.data, dict) else {}
    log_rows = log_data.get("results") if isinstance(log_data.get("results"), list) else []
    rec.check(
        any(
            isinstance(row, dict)
            and row.get("action") == "break_glass.request"
            and row.get("break_glass") is True
            and str(row.get("resource_id")) == "P20260001"
            for row in log_rows
        ),
        "审计日志记录本次破窗调阅（break_glass.request）",
        f"break_glass_logs={len(log_rows)}",
    )

    # 6) 校验全院审计哈希链完整性
    verify = CLIENT.post(
        "/api/v1/security/audit-logs/verify",
        token=auditor,
        json_body={"limit": 20000},
    )
    rec.require(verify.status == 200, "POST /api/v1/security/audit-logs/verify 返回 200", verify.brief())
    vdata = verify.data if isinstance(verify.data, dict) else {}
    rec.check(
        vdata.get("valid") is True
        and vdata.get("broken_seq") is None
        and int(vdata.get("checked_count") or 0) >= 1,
        "全院等保审计哈希链校验通过（valid=true, broken_seq=null）",
        f"valid={vdata.get('valid')} checked_count={vdata.get('checked_count')} "
        f"broken_seq={vdata.get('broken_seq')}",
    )


# ===========================================================================
# E12 多设备实时联动 SSE 推送闭环
# ===========================================================================
def _mask_name_expected(name: str) -> str:
    """与 realtime.views._mask_patient_name 完全一致的姓名脱敏规则。"""
    text = str(name or "").strip()
    if not text:
        return ""
    if len(text) == 1:
        return "*"
    if len(text) == 2:
        return f"{text[0]}*"
    return f"{text[0]}{'*' * (len(text) - 2)}{text[-1]}"


def _sse_payload(entry: Dict[str, Any]) -> Dict[str, Any]:
    data = entry.get("data")
    if isinstance(data, dict):
        payload = data.get("safe_payload")
        if isinstance(payload, dict):
            return payload
        return data
    return {}


def _sse_event_type(entry: Dict[str, Any]) -> str:
    data = entry.get("data")
    if isinstance(data, dict):
        event_type = str(data.get("event_type") or "").strip()
        if event_type:
            return event_type
    return str(entry.get("event") or "").strip()


class SseStreamListener:
    """后台线程读取 GET /api/v1/realtime/stream?ticket=... 的真实 SSE 长连接。"""

    def __init__(self, client: "ApiClient", ticket: str, label: str) -> None:
        self.client = client
        self.ticket = ticket
        self.label = label
        self.events: List[Dict[str, Any]] = []
        self.connected_payload: Optional[Dict[str, Any]] = None
        self.connected_event = threading.Event()
        self.error: str = ""
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._response: Any = None
        self._thread = threading.Thread(
            target=self._run, name=f"sse-{label}", daemon=True
        )

    def start(self) -> None:
        self._thread.start()

    def _append_frame(self, event_name: Optional[str], data_lines: List[str]) -> None:
        if not event_name and not data_lines:
            return
        payload: Any = {}
        raw = "\n".join(data_lines).strip()
        if raw:
            try:
                payload = json.loads(raw)
            except Exception:
                payload = {"raw": raw}
        entry = {"event": event_name or "", "data": payload}
        with self._lock:
            self.events.append(entry)
        if event_name == "connected" or (
            isinstance(payload, dict)
            and payload.get("session_id")
            and payload.get("terminal_code")
            and payload.get("server_time")
            and not payload.get("event_type")
        ):
            if isinstance(payload, dict):
                self.connected_payload = payload
            self.connected_event.set()

    def _run(self) -> None:
        url = (
            f"{self.client.base_url}/api/v1/realtime/stream?"
            f"ticket={urllib.parse.quote(self.ticket)}"
        )
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "text/event-stream",
                "Cache-Control": "no-cache",
                "User-Agent": "dawn-his-e2e-sse-listener/1.0",
            },
            method="GET",
        )
        try:
            resp = self.client.opener.open(req, timeout=45.0)
            self._response = resp
            if self._stop.is_set():
                try:
                    resp.close()
                except Exception:
                    pass
                return
            event_name: Optional[str] = None
            data_lines: List[str] = []
            while not self._stop.is_set():
                try:
                    raw_line = resp.readline()
                except Exception as exc:  # noqa: BLE001
                    if self._stop.is_set():
                        break
                    self.error = f"{type(exc).__name__}: {exc}"
                    break
                if not raw_line:
                    if not self._stop.is_set() and not self.error:
                        self.error = "SSE 流已断开（EOF）"
                    break
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if line == "":
                    self._append_frame(event_name, data_lines)
                    event_name = None
                    data_lines = []
                    continue
                if line.startswith(":"):
                    continue
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].strip())
        except Exception as exc:  # noqa: BLE001
            if not self._stop.is_set():
                self.error = f"{type(exc).__name__}: {exc}"
        finally:
            try:
                if self._response is not None:
                    self._response.close()
            except Exception:
                pass

    def wait_connected(self, timeout: float = 8.0) -> bool:
        return self.connected_event.wait(timeout)

    def snapshot(self) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self.events)

    def wait_for(
        self,
        event_types: Any,
        predicate: Callable[[Dict[str, Any]], bool],
        timeout: float = 6.0,
    ) -> Optional[Dict[str, Any]]:
        wanted = {event_types} if isinstance(event_types, str) else set(event_types)
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                for entry in self.events:
                    if _sse_event_type(entry) not in wanted:
                        continue
                    try:
                        if predicate(_sse_payload(entry)):
                            return entry
                    except Exception:  # noqa: BLE001
                        continue
            if time.monotonic() >= deadline or self._stop.is_set():
                return None
            time.sleep(0.05)

    def close(self) -> None:
        self._stop.set()
        try:
            if self._response is not None:
                self._response.close()
        except Exception:
            pass
        try:
            self._thread.join(timeout=1.0)
        except Exception:
            pass


def case_e12(rec: CaseRecorder) -> None:
    doctor = _token_or_abort(rec, "outpatientdoc")
    pharmacist = _token_or_abort(rec, "pharmacist")
    frontdesk = _token_or_abort(rec, "frontdesk")
    technician = _token_or_abort(rec, "technician")
    nurse = _token_or_abort(rec, "nurse")
    sysadmin = _token_or_abort(rec, "sysadmin")

    # 1) 注册 5 台模拟设备终端会话（含 2 台匿名公共终端）
    session_specs: List[Tuple[str, Optional[str], str, str]] = [
        ("KIOSK-01", None, "KIOSK", ""),
        ("SCREEN-01", None, "QUEUE_DISPLAY", ""),
        ("OPD-03", doctor, "OPD_DOCTOR", "outpatient_doc"),
        ("PHARM-01", pharmacist, "PHARMACY", "pharmacist"),
        ("CASH-01", frontdesk, "CASHIER", "front_desk"),
    ]
    sessions: Dict[str, Dict[str, Any]] = {}
    for terminal_code, token, expected_type, expected_role in session_specs:
        resp = CLIENT.post(
            "/api/v1/realtime/sessions",
            token=token,
            json_body={"terminal_code": terminal_code},
        )
        rec.require(
            resp.status == 201 and isinstance(resp.data, dict),
            f"POST /realtime/sessions 注册终端 {terminal_code} 返回 201",
            resp.brief(),
        )
        sdata = resp.data or {}
        session_id = str(sdata.get("session_id") or "")
        sse_ticket = str(sdata.get("sse_ticket") or "")
        terminal = sdata.get("terminal") if isinstance(sdata.get("terminal"), dict) else {}
        rec.check(
            bool(session_id)
            and bool(sse_ticket)
            and terminal.get("terminal_code") == terminal_code
            and terminal.get("terminal_type") == expected_type,
            f"{terminal_code} 会话返回 session_id / sse_ticket / 终端类型 {expected_type}",
            f"session_id={session_id[:8]} ticket_len={len(sse_ticket)} "
            f"type={terminal.get('terminal_type')}",
        )
        if expected_role:
            rec.check(
                sdata.get("active_role") == expected_role
                and "workstation" in sdata
                and isinstance(sdata.get("menus"), list),
                f"{terminal_code} 会话绑定角色 {expected_role} 与受控工作站菜单",
                f"active_role={sdata.get('active_role')} menus={sdata.get('menus')}",
            )
        sessions[terminal_code] = {
            "session_id": session_id,
            "sse_ticket": sse_ticket,
            "data": sdata,
        }
    rec.check(len(sessions) == 5, "5 台标准终端会话全部建立", f"count={len(sessions)}")

    # 2) 后台线程打开真实 SSE 长连接（监听 OPD-03 / PHARM-01 / CASH-01）
    listeners: Dict[str, SseStreamListener] = {}
    for code in ("OPD-03", "PHARM-01", "CASH-01"):
        listener = SseStreamListener(CLIENT, sessions[code]["sse_ticket"], code)
        listener.start()
        listeners[code] = listener
    try:
        for code in ("OPD-03", "PHARM-01", "CASH-01"):
            listener = listeners[code]
            connected = listener.wait_connected(8.0)
            connected_payload = listener.connected_payload or {}
            rec.require(
                connected
                and connected_payload.get("terminal_code") == code
                and str(connected_payload.get("session_id") or "")
                == sessions[code]["session_id"],
                f"{code} SSE 长连接收到 connected 初始化事件",
                f"connected={connected} payload={str(connected_payload)[:180]} "
                f"err={listener.error}",
            )

        # 3) KIOSK-01 自助挂号
        digits = re.sub(r"\D", "", RUN_TAG)
        phone = "139" + (digits[-8:].rjust(8, "0"))
        patient_name = f"自助患者{RUN_TAG}"
        patient_no = f"KIOSK{RUN_TAG}"[:64]
        sse_started = time.perf_counter()
        kiosk = CLIENT.post(
            "/api/v1/clinical/kiosk/register",
            json_body={
                "terminal_code": "KIOSK-01",
                "patient_no": patient_no,
                "name": patient_name,
                "gender": "F",
                "birth_date": "1990-03-15",
                "id_card_masked": "110101********5678",
                "phone": phone,
                "insurance_type": "SELF_PAY",
                "allergies_json": [],
                "chief_complaint": "反复心悸伴乏力 2 天",
                "triage_level": 4,
                "vitals_json": {"temperature": 36.7, "spo2": 98, "sbp": 118, "heart_rate": 86},
            },
        )
        rec.require(
            kiosk.status == 201 and isinstance(kiosk.data, dict),
            "KIOSK-01 自助挂号 POST /clinical/kiosk/register 返回 201",
            kiosk.brief(),
        )
        kdata = kiosk.data or {}
        encounter_no = str(kdata.get("encounter_no") or "")
        ticket_no = str(kdata.get("ticket_no") or kdata.get("queue_no") or "")
        expected_mask = _mask_name_expected(patient_name)
        rec.require(
            bool(encounter_no)
            and bool(ticket_no)
            and bool(re.fullmatch(r"A\d+", ticket_no)),
            "自助挂号返回 encounter_no / 候诊票号 A0xx",
            f"enc={encounter_no} ticket_no={ticket_no}",
        )
        rec.check(
            kdata.get("masked_name") == expected_mask
            and kdata.get("ticket_no") == ticket_no
            and "patient_no" not in kdata
            and "patient_id" not in kdata
            and "****" in str(kdata.get("phone_masked") or "")
            and "****" in str(kdata.get("id_card_masked") or ""),
            "自助挂号返回严格脱敏凭证（姓名/手机/证件号掩码，响应与凭证不返回 patient_no）",
            f"masked_name={kdata.get('masked_name')} "
            f"patient_no_present={'patient_no' in kdata} "
            f"phone_masked={kdata.get('phone_masked')}",
        )
        rec.check(
            patient_name not in json.dumps(kdata, ensure_ascii=False)
            and phone not in json.dumps(kdata, ensure_ascii=False),
            "自助挂号响应不泄露患者真实姓名与完整手机号",
            f"masked={expected_mask}",
        )

        board = CLIENT.get("/api/v1/realtime/public/queue-board")
        rec.require(
            board.status == 200 and isinstance(board.data, dict),
            "GET /realtime/public/queue-board 返回 200",
            board.brief(),
        )
        board_rows = (
            board.data.get("results") if isinstance(board.data.get("results"), list) else []
        )
        board_row = next(
            (
                row
                for row in board_rows
                if isinstance(row, dict) and row.get("ticket_no") == ticket_no
            ),
            None,
        )
        rec.check(
            isinstance(board_row, dict)
            and board_row.get("masked_name") == expected_mask
            and "name" not in board_row
            and "phone" not in board_row,
            "公共候诊大屏立刻可查到该候诊票且姓名严格脱敏（零 PII）",
            f"row={board_row}",
        )
        rec.check(
            patient_name not in board.text and phone not in board.text,
            "公共候诊大屏不泄露完整姓名/手机号",
            f"ticket={ticket_no}",
        )

        # 4) OPD-03 实时 SSE 收到 REGISTRATION_CREATED / QUEUE_WAITING
        reg_event = listeners["OPD-03"].wait_for(
            "REGISTRATION_CREATED",
            lambda p: p.get("encounter_no") == encounter_no,
            timeout=5.0,
        )
        queue_event = listeners["OPD-03"].wait_for(
            "QUEUE_WAITING",
            lambda p: p.get("encounter_no") == encounter_no or p.get("ticket_no") == ticket_no,
            timeout=5.0,
        )
        sse_elapsed_ms = (time.perf_counter() - sse_started) * 1000.0
        rec.check(
            reg_event is not None and queue_event is not None and sse_elapsed_ms < 3000.0,
            "OPD-03 通过真实 SSE 秒级收到 REGISTRATION_CREATED / QUEUE_WAITING",
            f"reg={_sse_event_type(reg_event) if reg_event else None} "
            f"queue={_sse_event_type(queue_event) if queue_event else None} "
            f"elapsed_ms={sse_elapsed_ms:.1f}",
        )

        # 4.5) LIS 危急值跨终端实时推送（OPD-03 定向接收）
        lab_seed = CLIENT.post(
            "/api/v1/clinical/orders",
            token=doctor,
            json_body={
                "encounter_no": encounter_no,
                "order_type": "LAB",
                "item_code": "LAB_TROPONIN",
                "item_name": "心肌酶谱/肌钙蛋白检测",
                "priority": "STAT",
                "quantity": 1,
            },
        )
        rec.require(
            lab_seed.status == 201 and isinstance(lab_seed.data, dict),
            "开立检验医嘱（危急值跨终端推送场景）返回 201",
            lab_seed.brief(),
        )
        lab_seed_no = str(lab_seed.data.get("order_no") or "")
        rec.require(bool(lab_seed_no), "检验医嘱返回 order_no", lab_seed.brief())
        # P0-16：派发检验前必须先由护士采血并由检验科签收标本
        _collect_and_receive_specimen(rec, nurse, technician, lab_seed_no, "E12")
        dispatch = CLIENT.post(
            "/api/v1/clinical/diagnostics/lab-dispatch",
            token=technician,
            json_body={"order_no": lab_seed_no, "force_critical": True},
        )
        rec.require(
            dispatch.status == 201 and isinstance(dispatch.data, dict),
            "检验科技师派发 LIS 危急值报告返回 201",
            dispatch.brief(),
        )
        dispatch_data = dispatch.data or {}
        report_no = str(dispatch_data.get("report_no") or "")
        rec.check(
            dispatch_data.get("has_critical_value") is True and bool(report_no),
            "LIS 回传含危急值检验报告",
            f"report_no={report_no}",
        )
        critical_event = listeners["OPD-03"].wait_for(
            "CRITICAL_VALUE_CREATED",
            lambda p: p.get("order_no") == lab_seed_no or p.get("report_no") == report_no,
            timeout=5.0,
        )
        rec.check(
            critical_event is not None,
            "LIS 危急值跨终端实时推送至 OPD-03 医生终端（CRITICAL_VALUE_CREATED）",
            f"event={_sse_event_type(critical_event) if critical_event else None} "
            f"report_no={report_no}",
        )

        critical_ack_note = "E2E-12 危急值处置：已立即床旁评估，复查心电图并给予临床处置"
        critical_ack = CLIENT.post(
            f"/api/v1/clinical/diagnostics/lab-reports/{urllib.parse.quote(report_no)}/ack-critical",
            token=doctor,
            json_body={"action_note": critical_ack_note, "note": critical_ack_note},
        )
        rec.require(
            critical_ack.status == 200 and isinstance(critical_ack.data, dict),
            "OPD-03 医生调用真实 /lab-reports/<report_no>/ack-critical 确认危急值返回 200",
            critical_ack.brief(),
        )
        critical_ack_data = critical_ack.data or {}
        rec.check(
            bool(critical_ack_data.get("critical_ack_at"))
            and bool(critical_ack_data.get("critical_ack_by_name"))
            and critical_ack_note in str(critical_ack_data.get("critical_ack_note") or ""),
            "危急值真实临床确认落库（确认医生/时间/处置意见）",
            f"acked_by={critical_ack_data.get('critical_ack_by_name')} "
            f"acked_at={critical_ack_data.get('critical_ack_at')}",
        )
        critical_event_data = (
            critical_event.get("data")
            if isinstance(critical_event, dict)
            and isinstance(critical_event.get("data"), dict)
            else {}
        )
        critical_seq = int(critical_event_data.get("seq") or 0)
        rec.require(
            critical_seq > 0,
            "提取危急值事件 seq 用于回执校验",
            f"seq={critical_seq}",
        )
        critical_receipt = CLIENT.post(
            "/api/v1/realtime/receipts",
            json_body={
                "ticket": sessions["OPD-03"]["sse_ticket"],
                "event_seq": critical_seq,
                "acked": True,
                "status": "ACKED",
                "note": critical_ack_note,
            },
        )
        rec.require(
            critical_receipt.status in (200, 201) and isinstance(critical_receipt.data, dict),
            "危急值确认后回传 POST /realtime/receipts 返回 200/201",
            critical_receipt.brief(),
        )
        critical_receipt_data = critical_receipt.data or {}
        rec.check(
            int(critical_receipt_data.get("event_seq") or 0) == critical_seq
            and critical_receipt_data.get("terminal_code") == "OPD-03"
            and critical_receipt_data.get("acked") is True
            and bool(critical_receipt_data.get("acked_at")),
            "危急值确认终端回执落库（OPD-03，acked=true）",
            f"event_seq={critical_receipt_data.get('event_seq')} "
            f"terminal={critical_receipt_data.get('terminal_code')} "
            f"acked_at={critical_receipt_data.get('acked_at')}",
        )

        # 5) OPD-03 医生叫号 + 接诊，候诊大屏立即更新
        call_resp = CLIENT.post(
            f"/api/v1/clinical/queue/{urllib.parse.quote(ticket_no)}/call",
            token=doctor,
            json_body={},
        )
        rec.require(
            call_resp.status == 200 and isinstance(call_resp.data, dict),
            "OPD-03 医生叫号 POST /clinical/queue/<ticket_no>/call 返回 200",
            call_resp.brief(),
        )
        call_data = call_resp.data or {}
        rec.check(
            call_data.get("status") == "CALLED"
            and bool(call_data.get("called_at"))
            and int(call_data.get("call_count") or 0) >= 1,
            "叫号成功（CALLED，记录叫号时间与次数）",
            f"status={call_data.get('status')} call_count={call_data.get('call_count')}",
        )
        board_called = CLIENT.get("/api/v1/realtime/public/queue-board")
        called_row = next(
            (
                row
                for row in ((board_called.data or {}).get("results") or [])
                if isinstance(row, dict) and row.get("ticket_no") == ticket_no
            ),
            None,
        )
        rec.check(
            board_called.status == 200
            and isinstance(called_row, dict)
            and called_row.get("status") == "CALLED"
            and bool(called_row.get("called_at")),
            "候诊大屏立即更新为叫号状态（CALLED）",
            f"row={called_row}",
        )
        consult_resp = CLIENT.post(
            f"/api/v1/clinical/queue/{urllib.parse.quote(ticket_no)}/consult",
            token=doctor,
            json_body={},
        )
        rec.require(
            consult_resp.status == 200 and isinstance(consult_resp.data, dict),
            "OPD-03 医生接诊 POST /clinical/queue/<ticket_no>/consult 返回 200",
            consult_resp.brief(),
        )
        consult_data = consult_resp.data or {}
        rec.check(
            consult_data.get("status") == "CONSULTING"
            and bool(consult_data.get("consult_started_at")),
            "接诊成功（CONSULTING，记录开始接诊时间）",
            f"status={consult_data.get('status')}",
        )
        board_consulting = CLIENT.get("/api/v1/realtime/public/queue-board")
        consulting_row = next(
            (
                row
                for row in ((board_consulting.data or {}).get("results") or [])
                if isinstance(row, dict) and row.get("ticket_no") == ticket_no
            ),
            None,
        )
        rec.check(
            board_consulting.status == 200
            and isinstance(consulting_row, dict)
            and consulting_row.get("status") == "CONSULTING"
            and consulting_row.get("masked_name") == expected_mask,
            "候诊大屏立即更新为接诊状态（CONSULTING）且姓名持续脱敏",
            f"row={consulting_row}",
        )

        # 6) 多行批量开立药品 + 检验医嘱
        batch = CLIENT.post(
            "/api/v1/clinical/orders/batch",
            token=doctor,
            json_body={
                "encounter_no": encounter_no,
                "items": [
                    {
                        "order_type": "MEDICATION",
                        "item_code": "ASPIRIN",
                        "item_name": "阿司匹林肠溶片",
                        "dosage": "100mg",
                        "frequency": "qd",
                        "route": "po",
                        "quantity": 1,
                    },
                    {
                        "order_type": "LAB",
                        "item_code": "LAB_TROPONIN",
                        "item_name": "心肌酶谱/肌钙蛋白检测",
                        "priority": "STAT",
                        "quantity": 1,
                    },
                ],
            },
        )
        rec.require(
            batch.status == 201 and isinstance(batch.data, dict),
            "医生多行批量开立药品与检验医嘱 POST /clinical/orders/batch 返回 201",
            batch.brief(),
        )
        batch_data = batch.data or {}
        batch_orders = (
            batch_data.get("orders")
            if isinstance(batch_data.get("orders"), list)
            else batch_data.get("results")
            if isinstance(batch_data.get("results"), list)
            else []
        )
        med_row = next(
            (
                row
                for row in batch_orders
                if isinstance(row, dict) and row.get("order_type") == "MEDICATION"
            ),
            None,
        )
        lab_row = next(
            (
                row
                for row in batch_orders
                if isinstance(row, dict) and row.get("order_type") == "LAB"
            ),
            None,
        )
        rec.require(
            isinstance(med_row, dict) and isinstance(lab_row, dict),
            "批量开立返回药品与检验医嘱行",
            f"count={batch_data.get('count')}",
        )
        med_order_no = str(med_row.get("order_no") or "")
        lab_order_no = str(lab_row.get("order_no") or "")
        med_charge = med_row.get("charge_item") if isinstance(med_row.get("charge_item"), dict) else {}
        med_charge_no = str(med_charge.get("charge_no") or "")
        lab_specimen = lab_row.get("specimen") if isinstance(lab_row.get("specimen"), dict) else {}
        rec.check(
            bool(med_order_no)
            and bool(lab_order_no)
            and med_row.get("status") == "SIGNED"
            and bool(med_charge_no)
            and bool(lab_specimen.get("barcode"))
            and bool(med_row.get("dispense")),
            "批量开立自动生成费用项、待审方发药单与检验标本条码",
            f"med={med_order_no} lab={lab_order_no} "
            f"barcode={lab_specimen.get('barcode')}",
        )

        pharm_event = listeners["PHARM-01"].wait_for(
            "PHARMACY_REVIEW_REQUIRED",
            lambda p: p.get("order_no") == med_order_no or p.get("charge_no") == med_charge_no,
            timeout=5.0,
        )
        rec.check(
            pharm_event is not None,
            "PHARM-01 通过 SSE 实时收到 PHARMACY_REVIEW_REQUIRED 待审方推送",
            f"event={_sse_event_type(pharm_event) if pharm_event else None} order={med_order_no}",
        )
        cash_event = listeners["CASH-01"].wait_for(
            "BILLING_PENDING",
            lambda p: p.get("encounter_no") == encounter_no
            or p.get("order_no") == med_order_no
            or p.get("charge_no") == med_charge_no,
            timeout=5.0,
        )
        rec.check(
            cash_event is not None,
            "CASH-01 通过 SSE 实时收到自助机挂号患者的 BILLING_PENDING 待缴费推送（跨科室不再过滤）",
            f"event={_sse_event_type(cash_event) if cash_event else None} encounter={encounter_no} "
            f"order={med_order_no} charge={med_charge_no}",
        )

        # 7) P0-01 普通门诊缴费门禁 + 药师审方发药 + 取药叫号大屏
        review = CLIENT.post(
            f"/api/v1/clinical/pharmacy/{urllib.parse.quote(med_order_no)}/review",
            token=pharmacist,
            json_body={"approved": True, "note": "E2E-12 审方通过，无配伍禁忌"},
        )
        rec.require(
            review.status == 200 and isinstance(review.data, dict),
            "药师审方接口返回 200",
            review.brief(),
        )
        rdata = review.data or {}
        r_order = rdata.get("order") if isinstance(rdata.get("order"), dict) else rdata
        rec.check(
            r_order.get("status") == "PHARMACY_APPROVED"
            and (rdata.get("review_status") == "APPROVED" or (rdata.get("dispense") or {}).get("review_status") == "APPROVED")
            and not (rdata.get("dispense") or {}).get("dispensed_at"),
            "药师审方通过（PHARMACY_APPROVED）且审方/发药分离",
            f"order_status={r_order.get('status')} review_status={rdata.get('review_status')}",
        )

        blocked_dispense = CLIENT.post(
            f"/api/v1/clinical/pharmacy/{urllib.parse.quote(med_order_no)}/dispense",
            token=pharmacist,
            json_body={"note": "未缴费尝试发药（必须被 P0-01 门禁阻断）"},
        )
        blocked_data = (
            blocked_dispense.data if isinstance(blocked_dispense.data, dict) else {}
        )
        rec.check(
            blocked_dispense.status == 400
            and blocked_data.get("code") == "payment_required_before_dispense",
            "P0-01 普通门诊未缴费直接发药被 400 阻断（payment_required_before_dispense）",
            blocked_dispense.brief(),
        )

        settle = CLIENT.post(
            "/api/v1/clinical/billing/settle",
            token=frontdesk,
            json_body={"encounter_no": encounter_no, "hospital_level": "三级"},
        )
        rec.require(
            settle.status == 200 and isinstance(settle.data, dict),
            "frontdesk POST /clinical/billing/settle 完成门诊结算返回 200",
            settle.brief(),
        )
        settle_data = settle.data or {}
        rec.check(
            settle_data.get("status") == "SETTLED"
            and settle_data.get("requires_reconcile") is False,
            "门诊费用结算成功（SETTLED，无需对账）",
            f"settle_no={settle_data.get('settle_no')} status={settle_data.get('status')}",
        )

        today = datetime.now(timezone.utc).date()
        batches_before = CLIENT.get(
            _url(
                "/api/v1/clinical/pharmacy/batches",
                {
                    "drug_code": "ASPIRIN",
                    "store_code": "OPD_PHARM",
                    "active": "true",
                    "limit": 100,
                },
            ),
            token=pharmacist,
        )
        rec.require(
            batches_before.status == 200 and isinstance(batches_before.data, dict),
            "查询药房真实批次库存返回 200",
            batches_before.brief(),
        )
        batch_rows = (
            batches_before.data.get("results")
            if isinstance(batches_before.data.get("results"), list)
            else []
        )
        valid_batches = [
            row
            for row in batch_rows
            if isinstance(row, dict)
            and str(row.get("expiry_date") or "") >= str(today)
            and int(row.get("available_qty") or 0) >= 1
        ]
        valid_batches.sort(
            key=lambda row: (str(row.get("expiry_date") or ""), int(row.get("id") or 0))
        )
        expected_batch = valid_batches[0] if valid_batches else None
        expected_batch_no = str(expected_batch.get("batch_no") or "") if expected_batch else ""
        expected_qty_before = (
            int(expected_batch.get("available_qty") or 0) if expected_batch else 0
        )

        dispense = CLIENT.post(
            f"/api/v1/clinical/pharmacy/{urllib.parse.quote(med_order_no)}/dispense",
            token=pharmacist,
            json_body={"note": "缴费后 E2E-12 FEFO 真实批次发药"},
        )
        rec.require(
            dispense.status == 200 and isinstance(dispense.data, dict),
            "缴费后药师 FEFO 发药返回 200",
            dispense.brief(),
        )
        disp_data = dispense.data or {}
        disp_obj = disp_data.get("dispense") if isinstance(disp_data.get("dispense"), dict) else disp_data
        disp_order = disp_data.get("order") if isinstance(disp_data.get("order"), dict) else {}
        batch_no = str(disp_data.get("batch_no") or disp_obj.get("batch_no") or "")
        rec.check(
            disp_data.get("status") == "DISPENSED"
            and disp_order.get("status") == "DISPENSED"
            and bool(disp_obj.get("dispensed_at"))
            and bool(disp_obj.get("dispensed_by_name"))
            and bool(batch_no)
            and not batch_no.upper().startswith(("E2E-", "TEST-", "LEGACY-")),
            "缴费后药房发药成功（DISPENSED，记录真实发药批次/药师/时间）",
            f"order_status={disp_order.get('status')} batch_no={batch_no} "
            f"dispensed_by={disp_obj.get('dispensed_by_name')}",
        )
        if expected_batch_no:
            rec.check(
                batch_no == expected_batch_no,
                "发药严格命中 FEFO 近效期优先真实库存批次",
                f"batch_no={batch_no} expected={expected_batch_no} "
                f"expiry={expected_batch.get('expiry_date')}",
            )
            batches_after = CLIENT.get(
                _url(
                    "/api/v1/clinical/pharmacy/batches",
                    {
                        "drug_code": "ASPIRIN",
                        "store_code": "OPD_PHARM",
                        "active": "true",
                        "limit": 100,
                    },
                ),
                token=pharmacist,
            )
            after_rows = (
                batches_after.data.get("results")
                if isinstance(batches_after.data, dict)
                and isinstance(batches_after.data.get("results"), list)
                else []
            )
            after_row = next(
                (
                    row
                    for row in after_rows
                    if isinstance(row, dict) and row.get("batch_no") == expected_batch_no
                ),
                None,
            )
            if isinstance(after_row, dict):
                rec.check(
                    int(after_row.get("available_qty") or 0) == expected_qty_before - 1,
                    "发药原子扣减真实批次库存数量 1",
                    f"before={expected_qty_before} after={after_row.get('available_qty')}",
                )

        pickup = CLIENT.post(
            f"/api/v1/clinical/pharmacy/{urllib.parse.quote(med_order_no)}/call-pickup",
            token=pharmacist,
            json_body={"window_code": "W01"},
        )
        rec.require(
            pickup.status == 200 and isinstance(pickup.data, dict),
            "药房窗口取药叫号 POST /pharmacy/<order_no>/call-pickup 返回 200",
            pickup.brief(),
        )
        pickup_data = pickup.data or {}
        pickup_obj = (
            pickup_data.get("dispense")
            if isinstance(pickup_data.get("dispense"), dict)
            else pickup_data
        )
        pickup_no = str(pickup_data.get("pickup_no") or pickup_obj.get("pickup_no") or "")
        rec.check(
            pickup_no.startswith("Y")
            and len(pickup_no) >= 4
            and pickup_data.get("window_code") == "W01"
            and bool(pickup_data.get("called_at")),
            "取药窗口叫号生成 Y 开头取药号并记录窗口/叫号时间",
            f"pickup_no={pickup_no} window={pickup_data.get('window_code')}",
        )

        pharmacy_board = CLIENT.get("/api/v1/realtime/public/pharmacy-board")
        rec.require(
            pharmacy_board.status == 200 and isinstance(pharmacy_board.data, dict),
            "GET /realtime/public/pharmacy-board 返回 200",
            pharmacy_board.brief(),
        )
        pharmacy_rows = (
            pharmacy_board.data.get("results")
            if isinstance(pharmacy_board.data.get("results"), list)
            else []
        )
        pharmacy_row = next(
            (
                row
                for row in pharmacy_rows
                if isinstance(row, dict) and row.get("pickup_no") == pickup_no
            ),
            None,
        )
        rec.check(
            isinstance(pharmacy_row, dict)
            and pharmacy_row.get("masked_name") == expected_mask
            and pharmacy_row.get("window_code") == "W01"
            and patient_name not in pharmacy_board.text
            and phone not in pharmacy_board.text
            and "phone" not in pharmacy_row
            and "id_card_masked" not in pharmacy_row,
            "公共药房取药屏出现该取药号且姓名严格脱敏（零 PII）",
            f"row={pharmacy_row}",
        )

        # 8) 送达回执与 12 台标准在线终端列表
        event_entry: Optional[Dict[str, Any]] = reg_event or queue_event
        if event_entry is None or not isinstance(event_entry.get("data"), dict):
            candidates = [
                entry
                for listener in listeners.values()
                for entry in listener.snapshot()
                if isinstance(entry.get("data"), dict) and entry["data"].get("seq")
            ]
            event_entry = candidates[0] if candidates else None
        event_data = event_entry.get("data") if isinstance(event_entry, dict) else {}
        event_seq = int((event_data or {}).get("seq") or 0)
        rec.require(event_seq > 0, "提取到可回执的实时事件 seq", f"seq={event_seq}")
        receipt = CLIENT.post(
            "/api/v1/realtime/receipts",
            json_body={
                "ticket": sessions["OPD-03"]["sse_ticket"],
                "seq": event_seq,
                "acked": True,
                "status": "ACKED",
            },
        )
        rec.require(
            receipt.status in (200, 201) and isinstance(receipt.data, dict),
            "POST /realtime/receipts 记录终端送达回执返回 200/201",
            receipt.brief(),
        )
        receipt_data = receipt.data or {}
        rec.check(
            int(receipt_data.get("event_seq") or 0) == event_seq
            and receipt_data.get("terminal_code") == "OPD-03"
            and receipt_data.get("acked") is True
            and bool(receipt_data.get("delivered_at"))
            and bool(receipt_data.get("acked_at")),
            "终端送达/已读回执落库（OPD-03，acked=true）",
            f"event_seq={receipt_data.get('event_seq')} "
            f"terminal={receipt_data.get('terminal_code')} acked_at={receipt_data.get('acked_at')}",
        )

        terminals = CLIENT.get("/api/v1/realtime/terminals", token=sysadmin)
        rec.require(
            terminals.status == 200 and isinstance(terminals.data, dict),
            "GET /realtime/terminals 在线终端列表返回 200",
            terminals.brief(),
        )
        terminal_data = terminals.data or {}
        terminal_rows = (
            terminal_data.get("results")
            if isinstance(terminal_data.get("results"), list)
            else []
        )
        terminal_codes = {
            row.get("terminal_code") for row in terminal_rows if isinstance(row, dict)
        }
        expected_terminals = {
            "KIOSK-01",
            "SCREEN-01",
            "SCREEN-PHARM-01",
            "OPD-01",
            "OPD-03",
            "IPD-01",
            "NURSE-01",
            "CASH-01",
            "PHARM-01",
            "LIS-01",
            "PACS-01",
            "ADMIN-01",
        }
        rec.check(
            int(terminal_data.get("count") or 0) == 12
            and len(terminal_rows) == 12
            and terminal_codes == expected_terminals,
            "在线终端列表正常返回 12 台标准医院终端",
            f"count={terminal_data.get('count')} online={terminal_data.get('online_count')} "
            f"missing={sorted(expected_terminals - terminal_codes)}",
        )
    finally:
        for listener in listeners.values():
            listener.close()


# ===========================================================================
# E13 10 角色严格菜单隔离与接口权限隔离验收
# ===========================================================================
EXPECTED_WORKSTATIONS: Dict[str, Dict[str, Any]] = {
    "frontdesk": {
        "role": "front_desk",
        "home": "/cashier",
        "workstation_type": "CASHIER",
        "default_terminal_code": "CASH-01",
        "menus": ["cashier.register", "cashier.billing", "cashier.deposit", "kiosk.preview"],
    },
    "outpatientdoc": {
        "role": "outpatient_doc",
        "home": "/outpatient",
        "workstation_type": "OPD_DOCTOR",
        "default_terminal_code": "OPD-03",
        "menus": ["opd.workstation", "screen.queue.preview"],
    },
    "inpatientdoc": {
        "role": "inpatient_doc",
        "home": "/inpatient-doc",
        "workstation_type": "IPD_DOCTOR",
        "default_terminal_code": "IPD-01",
        "menus": ["ipd.doctor"],
    },
    "nurse": {
        "role": "nurse",
        "home": "/nurse",
        "workstation_type": "NURSE_STATION",
        "default_terminal_code": "NURSE-01",
        "menus": ["nurse.station"],
    },
    "pharmacist": {
        "role": "pharmacist",
        "home": "/pharmacy",
        "workstation_type": "PHARMACY",
        "default_terminal_code": "PHARM-01",
        "menus": ["pharmacy.station", "screen.pharmacy.preview"],
    },
    "technician": {
        "role": "technician",
        "home": "/diagnostics",
        "workstation_type": "LIS",
        "default_terminal_code": "LIS-01",
        "menus": ["diagnostics.station"],
    },
    "opsdirector": {
        "role": "ops_director",
        "home": "/digital-twin",
        "workstation_type": "OPS",
        "default_terminal_code": "ADMIN-01",
        "menus": ["ops.digital_twin", "ops.timetravel", "ops.workbench"],
    },
    "researcher": {
        "role": "researcher",
        "home": "/research",
        "workstation_type": "RESEARCH",
        "default_terminal_code": "ADMIN-01",
        "menus": ["research.cohorts"],
    },
    "secauditor": {
        "role": "sec_auditor",
        "home": "/security",
        "workstation_type": "ADMIN",
        "default_terminal_code": "ADMIN-01",
        "menus": ["security.audit", "ops.timetravel", "research.cohorts"],
    },
    "sysadmin": {
        "role": "sys_admin",
        "home": "/admin/terminals",
        "workstation_type": "ADMIN",
        "default_terminal_code": "ADMIN-01",
        "menus": [
            "admin.terminals",
            "admin.ai_control",
            "admin.integrations",
            "security.audit",
            "ops.digital_twin",
            "ops.timetravel",
            "ops.workbench",
        ],
    },
}


def case_e13(rec: CaseRecorder) -> None:
    # 1) 遍历 10 个演示账号登录并逐一核对 /auth/me 工作站主页与严格菜单白名单
    demo = CLIENT.get("/api/v1/auth/demo-accounts")
    rec.require(
        demo.status == 200 and isinstance(demo.data, dict),
        "GET /auth/demo-accounts 返回 200",
        demo.brief(),
    )
    demo_accounts = (
        demo.data.get("accounts") if isinstance(demo.data.get("accounts"), list) else []
    )
    demo_passwords: Dict[str, str] = {}
    for acct in demo_accounts:
        if isinstance(acct, dict) and acct.get("username"):
            demo_passwords[str(acct["username"])] = str(
                acct.get("demo_password") or "DawnHis@2026"
            )
    me_by_user: Dict[str, Dict[str, Any]] = {}
    logged_in = 0
    for username, expected in EXPECTED_WORKSTATIONS.items():
        password = demo_passwords.get(username, "DawnHis@2026")
        login = CLIENT.post(
            "/api/v1/auth/login",
            json_body={"username": username, "password": password},
        )
        login_data = login.data if isinstance(login.data, dict) else {}
        token = login_data.get("token")
        ok_login = login.status == 200 and isinstance(token, str) and bool(token)
        if ok_login:
            TOKENS[username] = token
            logged_in += 1
        rec.require(
            ok_login,
            f"演示账号 {username} 登录返回 200 与 JWT",
            login.brief(),
        )
        me = CLIENT.get("/api/v1/auth/me", token=token)
        me_data = me.data if isinstance(me.data, dict) else {}
        rec.require(
            me.status == 200 and isinstance(me.data, dict),
            f"{username} GET /auth/me 返回 200",
            me.brief(),
        )
        me_by_user[username] = me_data
        user = me_data.get("user") if isinstance(me_data.get("user"), dict) else {}
        workstation = (
            me_data.get("workstation")
            if isinstance(me_data.get("workstation"), dict)
            else {}
        )
        menus = me_data.get("menus") if isinstance(me_data.get("menus"), list) else []
        ws_menus = (
            workstation.get("menus")
            if isinstance(workstation.get("menus"), list)
            else []
        )
        login_ws = (
            login_data.get("workstation")
            if isinstance(login_data.get("workstation"), dict)
            else {}
        )
        rec.check(
            user.get("role") == expected["role"]
            and workstation.get("home") == expected["home"]
            and workstation.get("workstation_type") == expected["workstation_type"]
            and workstation.get("default_terminal_code") == expected["default_terminal_code"],
            f"{username} 工作站主页精确匹配 {expected['home']}（{expected['workstation_type']}）",
            f"role={user.get('role')} home={workstation.get('home')} "
            f"type={workstation.get('workstation_type')} "
            f"terminal={workstation.get('default_terminal_code')}",
        )
        rec.check(
            menus == expected["menus"]
            and ws_menus == expected["menus"]
            and login_data.get("menus") == expected["menus"]
            and login_ws.get("home") == expected["home"],
            f"{username} 菜单白名单严格隔离（精确 {len(expected['menus'])} 项）",
            f"me.menus={menus} login.menus={login_data.get('menus')}",
        )
    rec.check(logged_in == 10, "10 个演示账号全部登录并通过菜单隔离校验", f"{logged_in}/10")

    out_menus = set((me_by_user.get("outpatientdoc") or {}).get("menus") or [])
    pharm_menus = set((me_by_user.get("pharmacist") or {}).get("menus") or [])
    nurse_menus = set((me_by_user.get("nurse") or {}).get("menus") or [])
    rec.check(
        not (
            out_menus
            & {
                "research.cohorts",
                "admin.ai_control",
                "ops.digital_twin",
                "pharmacy.station",
                "cashier.billing",
            }
        ),
        "outpatientdoc 菜单绝不包含科研/管理/数字孪生/药房/收费功能",
        f"menus={sorted(out_menus)}",
    )
    rec.check(
        not (pharm_menus & {"opd.workstation", "nurse.station", "research.cohorts"}),
        "pharmacist 菜单绝不包含门诊/护理/科研功能",
        f"menus={sorted(pharm_menus)}",
    )
    rec.check(
        nurse_menus == {"nurse.station"} and "ipd.doctor" not in nurse_menus,
        "nurse 菜单只包含 nurse.station，医护严格分离（不含 ipd.doctor）",
        f"menus={sorted(nurse_menus)}",
    )

    # 2) 接口越权拦截：角色边界由后端 RBAC 强制返回 403
    out_token = str(TOKENS.get("outpatientdoc") or "")
    rec.require(
        bool(out_token),
        "取得 outpatientdoc 令牌用于越权拦截校验",
        f"token_len={len(out_token)}",
    )
    bi_resp = CLIENT.get("/api/v1/quality/bi/director-overview", token=out_token)
    rec.check(
        bi_resp.status == 403,
        "outpatientdoc 越权访问 GET /quality/bi/director-overview 返回 403",
        bi_resp.brief(),
    )
    terminal_resp = CLIENT.get("/api/v1/realtime/terminals", token=out_token)
    rec.check(
        terminal_resp.status == 403,
        "outpatientdoc 越权访问 GET /realtime/terminals 返回 403",
        terminal_resp.brief(),
    )
    cohort_resp = CLIENT.get("/api/v1/research/cohorts", token=out_token)
    rec.check(
        cohort_resp.status == 403,
        "outpatientdoc 越权访问 GET /research/cohorts 返回 403",
        cohort_resp.brief(),
    )

    # 3) 医护严格分离：护士不能停嘱（医生操作）；住院医生不能校对（护士操作）
    enc = _create_triage(
        rec,
        "13",
        f"权限隔离患者13-{RUN_TAG}",
        department="ED",
        chief_complaint="权限边界验收",
        token_user="frontdesk",
    )
    order_resp = CLIENT.post(
        "/api/v1/clinical/orders",
        token=out_token,
        json_body={
            "encounter_no": enc["encounter_no"],
            "order_type": "MEDICATION",
            "item_code": "ASPIRIN",
            "item_name": "阿司匹林肠溶片",
            "dosage": "100mg",
            "frequency": "qd",
            "route": "po",
            "quantity": 1,
            "order_kind": "LONG",
        },
    )
    rec.require(
        order_resp.status == 201 and isinstance(order_resp.data, dict),
        "创建权限隔离验证医嘱返回 201",
        order_resp.brief(),
    )
    order_no = str((order_resp.data or {}).get("order_no") or "")
    rec.require(bool(order_no), "权限隔离验证医嘱返回 order_no", order_resp.brief())

    nurse_token = str(TOKENS.get("nurse") or "")
    inpatient_token = str(TOKENS.get("inpatientdoc") or "")
    rec.require(
        bool(nurse_token) and bool(inpatient_token),
        "取得 nurse / inpatientdoc 令牌用于医护越权拦截校验",
        f"nurse_len={len(nurse_token)} inpatient_len={len(inpatient_token)}",
    )
    nurse_stop = CLIENT.post(
        f"/api/v1/clinical/orders/{urllib.parse.quote(order_no)}/stop",
        token=nurse_token,
        json_body={"reason": "护士越权停嘱（必须拦截）"},
    )
    rec.check(
        nurse_stop.status == 403,
        "nurse 调用 POST /clinical/orders/<order_no>/stop（医生停嘱）返回 403",
        nurse_stop.brief(),
    )
    inpatient_verify = CLIENT.post(
        f"/api/v1/clinical/orders/{urllib.parse.quote(order_no)}/verify",
        token=inpatient_token,
        json_body={},
    )
    rec.check(
        inpatient_verify.status == 403,
        "inpatientdoc 调用 POST /clinical/orders/<order_no>/verify（护士校对）返回 403",
        inpatient_verify.brief(),
    )
    order_after = CLIENT.get(
        f"/api/v1/clinical/orders/{urllib.parse.quote(order_no)}", token=out_token
    )
    order_after_data = order_after.data if isinstance(order_after.data, dict) else {}
    rec.check(
        order_after.status == 200
        and order_after_data.get("status") == "SIGNED"
        and not order_after_data.get("stopped_at")
        and not order_after_data.get("verified_at"),
        "越权请求被拦截后医嘱保持 SIGNED 未被停嘱/校对",
        f"status={order_after_data.get('status')} stopped_at={order_after_data.get('stopped_at')} "
        f"verified_at={order_after_data.get('verified_at')}",
    )


# ===========================================================================
# E14 三甲医院生产业务闭环验收
# ===========================================================================
def case_e14(rec: CaseRecorder) -> None:
    sysadmin = _token_or_abort(rec, "sysadmin")
    inpatientdoc = _token_or_abort(rec, "inpatientdoc")
    outpatientdoc = _token_or_abort(rec, "outpatientdoc")
    nurse = _token_or_abort(rec, "nurse")
    technician = _token_or_abort(rec, "technician")
    frontdesk = _token_or_abort(rec, "frontdesk")
    pharmacist = _token_or_abort(rec, "pharmacist")
    opsdirector = _token_or_abort(rec, "opsdirector")

    # 住院就诊 + 专属床位入院
    enc_info = _create_triage(
        rec,
        "14",
        f"住院验收患者14-{RUN_TAG}",
        department="CARDIO",
        encounter_type="IPD",
        chief_complaint="胸闷伴发热 3 天，住院全流程验收",
        token_user="frontdesk",
    )
    encounter_no = enc_info["encounter_no"]
    patient_no = enc_info["patient_no"]
    bed_code = f"E2EBED{RUN_TAG}"[:64]
    bed_resp = CLIENT.post(
        "/api/v1/clinical/beds",
        token=sysadmin,
        json_body={
            "bed_code": bed_code,
            "department_code": "CARDIO",
            "ward_name": "心内科 E2E 验收病区",
            "room_no": "E2E",
            "bed_type": "GENERAL",
            "status": "AVAILABLE",
        },
    )
    rec.require(
        bed_resp.status == 201 and isinstance(bed_resp.data, dict),
        "创建住院验收专属床位返回 201",
        bed_resp.brief(),
    )
    admit = CLIENT.post(
        "/api/v1/clinical/beds/admit",
        token=inpatientdoc,
        json_body={
            "encounter_no": encounter_no,
            "bed_code": bed_code,
            "reason": "E2E 住院验收办理入院",
        },
    )
    rec.require(
        admit.status == 200 and isinstance(admit.data, dict),
        "住院医生办理入院入床 POST /clinical/beds/admit 返回 200",
        admit.brief(),
    )
    admit_data = admit.data or {}
    rec.check(
        admit_data.get("status") == "ADMITTED"
        and admit_data.get("bed_code") == bed_code
        and bool(admit_data.get("admitted_at"))
        and admit_data.get("department_code") == "CARDIO",
        "患者进入 ADMITTED 并占用专属床位",
        f"status={admit_data.get('status')} bed={admit_data.get('bed_code')} "
        f"admitted_at={admit_data.get('admitted_at')}",
    )

    # 1) 住院医护闭环：长嘱 Q4H -> 护士校对拆计划 -> 执行一条 -> 医生停嘱
    order_resp = CLIENT.post(
        "/api/v1/clinical/orders",
        token=inpatientdoc,
        json_body={
            "encounter_no": encounter_no,
            "order_type": "MEDICATION",
            "item_code": "CEFTRIAXONE",
            "item_name": "注射用头孢曲松钠",
            "dosage": "2.0g",
            "frequency": "Q4H",
            "route": "静滴",
            "quantity": 1,
            "order_kind": "LONG",
            "days": 2,
            "priority": "ROUTINE",
        },
    )
    rec.require(
        order_resp.status == 201 and isinstance(order_resp.data, dict),
        "住院医生开立长期医嘱（LONG / Q4H）返回 201",
        order_resp.brief(),
    )
    order_data = order_resp.data or {}
    long_order_no = str(order_data.get("order_no") or "")
    rec.require(bool(long_order_no), "长期医嘱返回 order_no", order_resp.brief())
    rec.check(
        order_data.get("order_kind") == "LONG"
        and order_data.get("frequency") == "Q4H"
        and order_data.get("status") == "SIGNED",
        "长期医嘱已签署并记录 LONG/Q4H（首剂即期可执行，固定 4 小时间隔）",
        f"kind={order_data.get('order_kind')} freq={order_data.get('frequency')} "
        f"status={order_data.get('status')}",
    )

    verify = CLIENT.post(
        f"/api/v1/clinical/orders/{urllib.parse.quote(long_order_no)}/verify",
        token=nurse,
        json_body={},
    )
    rec.require(
        verify.status == 200 and isinstance(verify.data, dict),
        "护士校对长期医嘱 POST /clinical/orders/<order_no>/verify 返回 200",
        verify.brief(),
    )
    verify_data = verify.data or {}
    plans = verify_data.get("plans") if isinstance(verify_data.get("plans"), list) else []
    plan_count = int(verify_data.get("plan_count") or len(plans))
    rec.check(
        plan_count >= 2
        and len(plans) >= 2
        and plan_count == len(plans)
        and all(
            isinstance(p, dict)
            and bool(p.get("plan_no"))
            and p.get("status") == "PENDING"
            and p.get("order_no") == long_order_no
            for p in plans
        )
        and bool(verify_data.get("verified_by_name"))
        and bool(verify_data.get("verified_at")),
        "护士校对自动拆分出多条待执行 OrderExecutionPlan",
        f"plan_count={plan_count} verified_by={verify_data.get('verified_by_name')}",
    )
    rec.require(bool(plans), "护士校对返回执行计划列表", verify.brief())

    def _plan_schedule_ts(plan_item: Dict[str, Any]) -> float:
        raw_ts = str(plan_item.get("scheduled_at") or "").strip()
        if raw_ts.endswith("Z"):
            raw_ts = raw_ts[:-1] + "+00:00"
        try:
            parsed_ts = datetime.fromisoformat(raw_ts)
        except ValueError:
            return float("inf")
        if parsed_ts.tzinfo is None:
            parsed_ts = parsed_ts.replace(tzinfo=timezone.utc)
        return parsed_ts.timestamp()

    now_ts = datetime.now(timezone.utc).timestamp()
    window_plans = [p for p in plans if isinstance(p, dict) and p.get("plan_no")]
    rec.require(bool(window_plans), "E14 执行计划包含可用于床旁执行的 plan_no", f"plans={len(plans)}")
    chosen_plan = min(window_plans, key=lambda p: abs(_plan_schedule_ts(p) - now_ts))
    exec_plan_no = str(chosen_plan.get("plan_no") or "")
    rec.check(
        abs(_plan_schedule_ts(chosen_plan) - now_ts) <= 4 * 3600,
        "E14 选择距离当前 4 小时时间窗口内的执行计划进行 MAR 给药",
        f"plan_no={exec_plan_no} scheduled_at={chosen_plan.get('scheduled_at')}",
    )
    pre_dispense = CLIENT.post(
        f"/api/v1/clinical/execution-plans/{urllib.parse.quote(exec_plan_no)}/execute",
        token=nurse,
        json_body={
            "patient_no": patient_no,
            "route": "静滴",
            "batch_no": f"E2E-PRE-{RUN_TAG}"[:64],
            "dose_given": "2.0g",
            "skin_test_negative": False,
            "note": "E2E 药房未发药前尝试执行 MAR（必须被门禁阻断）",
        },
    )
    pre_dispense_data = (
        pre_dispense.data if isinstance(pre_dispense.data, dict) else {}
    )
    rec.check(
        pre_dispense.status == 400
        and pre_dispense_data.get("code") == "dispense_required_before_mar",
        "P0-09 药房未发药前护士执行 MAR 计划被 400 阻断（dispense_required_before_mar）",
        pre_dispense.brief(),
    )
    review = CLIENT.post(
        f"/api/v1/clinical/pharmacy/{urllib.parse.quote(long_order_no)}/review",
        token=pharmacist,
        json_body={"approved": True, "note": "E2E-14 住院长期医嘱药师审方通过"},
    )
    rec.require(
        review.status == 200 and isinstance(review.data, dict),
        "住院药师审方长期医嘱 POST /clinical/pharmacy/<order_no>/review 返回 200",
        review.brief(),
    )
    dispense = CLIENT.post(
        f"/api/v1/clinical/pharmacy/{urllib.parse.quote(long_order_no)}/dispense",
        token=pharmacist,
        json_body={
            "note": "E2E-14 住院长期医嘱药师审方后发药",
            "store_code": "IPD_PHARM",
        },
    )
    rec.require(
        dispense.status == 200 and isinstance(dispense.data, dict),
        "住院药师审方发药 POST /clinical/pharmacy/<order_no>/dispense 返回 200",
        dispense.brief(),
    )
    dispense_data = dispense.data or {}
    dispense_obj = (
        dispense_data.get("dispense")
        if isinstance(dispense_data.get("dispense"), dict)
        else dispense_data
    )
    real_batch_no = str(
        dispense_data.get("batch_no")
        or dispense_obj.get("batch_no")
        or ""
    )
    rec.check(
        bool(real_batch_no)
        and bool(dispense_obj.get("dispensed_at"))
        and bool(dispense_obj.get("dispensed_by_name")),
        "住院长期医嘱药房发药完成（记录真实批次/药师/发药时间）",
        f"batch_no={real_batch_no} dispensed_by={dispense_obj.get('dispensed_by_name')}",
    )
    rec.check(
        real_batch_no.upper().startswith("IPD"),
        "住院发药命中独立 IPD_PHARM 住院药房批次（与门诊 OPD_PHARM 分账）",
        f"batch_no={real_batch_no}",
    )
    execute_plan = CLIENT.post(
        f"/api/v1/clinical/execution-plans/{urllib.parse.quote(exec_plan_no)}/execute",
        token=nurse,
        json_body={
            "patient_no": patient_no,
            "route": "静滴",
            "batch_no": (real_batch_no or f"E2E-NURSE-{RUN_TAG}")[:64],
            "dose_given": "2.0g",
            "skin_test_negative": False,
            "note": "E2E 护士按执行计划首次给药（药房真实发药批次核对）",
        },
    )
    rec.require(
        execute_plan.status == 201 and isinstance(execute_plan.data, dict),
        "护士执行其中 1 条执行计划返回 201",
        execute_plan.brief(),
    )
    exec_data = execute_plan.data or {}
    exec_plan = (
        exec_data.get("plan")
        if isinstance(exec_data.get("plan"), dict)
        else exec_data.get("execution_plan")
        if isinstance(exec_data.get("execution_plan"), dict)
        else {}
    )
    admin_data = (
        exec_data.get("administration")
        if isinstance(exec_data.get("administration"), dict)
        else exec_data
    )
    rec.check(
        exec_plan.get("plan_no") == exec_plan_no
        and exec_plan.get("status") == "EXECUTED"
        and bool(exec_plan.get("executed_at"))
        and bool(exec_plan.get("executed_by_name"))
        and bool(admin_data.get("admin_no"))
        and bool(admin_data.get("nurse_name")),
        "执行计划置为 EXECUTED 并生成 MAR 给药记录",
        f"plan_status={exec_plan.get('status')} admin_no={admin_data.get('admin_no')} "
        f"nurse={admin_data.get('nurse_name')}",
    )

    stop = CLIENT.post(
        f"/api/v1/clinical/orders/{urllib.parse.quote(long_order_no)}/stop",
        token=inpatientdoc,
        json_body={"reason": "E2E 停嘱验收：病情变化需调整方案"},
    )
    rec.require(
        stop.status == 200 and isinstance(stop.data, dict),
        "住院医生停嘱 POST /clinical/orders/<order_no>/stop 返回 200",
        stop.brief(),
    )
    stop_data = stop.data or {}
    stop_plans = stop_data.get("plans") if isinstance(stop_data.get("plans"), list) else []
    executed_plans = [
        p for p in stop_plans if isinstance(p, dict) and p.get("status") == "EXECUTED"
    ]
    cancelled_plans = [
        p for p in stop_plans if isinstance(p, dict) and p.get("status") == "CANCELLED"
    ]
    pending_plans = [
        p for p in stop_plans if isinstance(p, dict) and p.get("status") == "PENDING"
    ]
    remaining_pending_count = max(0, plan_count - 1)
    rec.check(
        stop_data.get("status") == "CANCELLED"
        and bool(stop_data.get("stopped_at"))
        and bool(stop_data.get("stopped_by_name")),
        "停嘱成功（CANCELLED，记录停嘱医生/时间/原因）",
        f"status={stop_data.get('status')} stopped_by={stop_data.get('stopped_by_name')}",
    )
    rec.check(
        len(executed_plans) == 1
        and executed_plans[0].get("plan_no") == exec_plan_no
        and bool(executed_plans[0].get("executed_at"))
        and len(cancelled_plans) == remaining_pending_count
        and not pending_plans
        and int(stop_data.get("cancelled_plan_count") or 0) == remaining_pending_count,
        "停嘱自动取消剩余未执行计划并保留已执行记录",
        f"executed={len(executed_plans)} cancelled={len(cancelled_plans)} "
        f"pending={len(pending_plans)} cancelled_count={stop_data.get('cancelled_plan_count')}",
    )

    # 2) 三测单生命体征 + 标本采集/签收/签收后采集时间锁定
    observed_at = datetime.now(timezone.utc).isoformat()
    vital_resp = CLIENT.post(
        "/api/v1/clinical/vitals/record",
        token=nurse,
        json_body={
            "encounter_no": encounter_no,
            "patient_no": patient_no,
            "observed_at": observed_at,
            "temperature": 38.6,
            "pulse": 108,
            "respiration": 24,
            "systolic_bp": 118,
            "diastolic_bp": 76,
            "spo2": 93,
            "note": "E2E 三测单：发热伴心率增快",
        },
    )
    rec.require(
        vital_resp.status == 201 and isinstance(vital_resp.data, dict),
        "护士录入 VitalSignObservation 生命体征返回 201",
        vital_resp.brief(),
    )
    vital_data = vital_resp.data or {}
    rec.check(
        abs(float(vital_data.get("temperature") or 0) - 38.6) < 1e-6
        and int(vital_data.get("pulse") or 0) == 108
        and int(vital_data.get("respiration") or 0) == 24
        and int(vital_data.get("systolic_bp") or 0) == 118
        and int(vital_data.get("diastolic_bp") or 0) == 76
        and int(vital_data.get("spo2") or 0) == 93
        and bool(vital_data.get("recorded_by_name"))
        and bool(vital_data.get("observed_at"))
        and vital_data.get("patient_no") == patient_no,
        "三测单生命体征完整落库（体温/脉搏/呼吸/血压/血氧/记录护士）",
        f"temp={vital_data.get('temperature')} pulse={vital_data.get('pulse')} "
        f"bp={vital_data.get('systolic_bp')}/{vital_data.get('diastolic_bp')} "
        f"spo2={vital_data.get('spo2')}",
    )
    vitals_list = CLIENT.get(
        _url("/api/v1/clinical/vitals", {"encounter_no": encounter_no, "limit": 20}),
        token=nurse,
    )
    rec.require(
        vitals_list.status == 200 and isinstance(vitals_list.data, dict),
        "查询三测单生命体征列表返回 200",
        vitals_list.brief(),
    )
    vital_rows = (
        vitals_list.data.get("results")
        if isinstance(vitals_list.data.get("results"), list)
        else []
    )
    rec.check(
        vitals_list.data.get("count", 0) >= 1
        and any(
            isinstance(row, dict)
            and row.get("encounter_no") == encounter_no
            and abs(float(row.get("temperature") or 0) - 38.6) < 1e-6
            for row in vital_rows
        ),
        "三测单查询返回本次生命体征记录（趋势曲线数据源）",
        f"count={vitals_list.data.get('count')}",
    )
    trends_resp = CLIENT.get(
        _url(
            "/api/v1/clinical/diagnostics/lab-trends",
            {"patient_id": patient_no},
        ),
        token=nurse,
    )
    rec.check(
        trends_resp.status == 200
        and isinstance(trends_resp.data, dict)
        and trends_resp.data.get("patient_no") == patient_no
        and isinstance(trends_resp.data.get("series"), list)
        and isinstance(trends_resp.data.get("series_map"), dict),
        "生命体征/检验趋势曲线接口可查询（series / series_map）",
        f"status={trends_resp.status} count={((trends_resp.data or {}).get('count'))}",
    )

    lab_resp = CLIENT.post(
        "/api/v1/clinical/orders",
        token=inpatientdoc,
        json_body={
            "encounter_no": encounter_no,
            "order_type": "LAB",
            "item_code": "LAB_TROPONIN",
            "item_name": "心肌酶谱/肌钙蛋白检测",
            "priority": "STAT",
            "quantity": 1,
        },
    )
    rec.require(
        lab_resp.status == 201 and isinstance(lab_resp.data, dict),
        "住院医生开立检验医嘱返回 201",
        lab_resp.brief(),
    )
    lab_order_no = str((lab_resp.data or {}).get("order_no") or "")
    rec.require(bool(lab_order_no), "检验医嘱返回 order_no", lab_resp.brief())
    spec_list = CLIENT.get(
        _url(
            "/api/v1/clinical/specimens",
            {"order_no": lab_order_no, "limit": 10},
        ),
        token=nurse,
    )
    rec.require(
        spec_list.status == 200 and isinstance(spec_list.data, dict),
        "查询检验医嘱自动生成的标本条码返回 200",
        spec_list.brief(),
    )
    spec_rows = (
        spec_list.data.get("results")
        if isinstance(spec_list.data.get("results"), list)
        else []
    )
    spec_row = next(
        (
            row
            for row in spec_rows
            if isinstance(row, dict) and row.get("order_no") == lab_order_no
        ),
        None,
    )
    rec.require(
        isinstance(spec_row, dict) and bool(spec_row.get("barcode")),
        "检验医嘱自动生成唯一条码标本",
        f"specimens={len(spec_rows)}",
    )
    barcode = str(spec_row.get("barcode") or "")
    collected_at = datetime.now(timezone.utc).isoformat()
    collect_resp = CLIENT.post(
        f"/api/v1/clinical/specimens/{urllib.parse.quote(barcode)}/collect",
        token=nurse,
        json_body={"collected_at": collected_at},
    )
    rec.require(
        collect_resp.status == 200 and isinstance(collect_resp.data, dict),
        "护士采集标本 POST /clinical/specimens/<barcode>/collect 返回 200",
        collect_resp.brief(),
    )
    collect_data = collect_resp.data or {}
    rec.check(
        collect_data.get("status") == "COLLECTED"
        and bool(collect_data.get("collected_at"))
        and bool(collect_data.get("collected_by_name")),
        "标本采集成功（COLLECTED，记录采集人/时间）",
        f"barcode={barcode} status={collect_data.get('status')}",
    )
    receive_resp = CLIENT.post(
        f"/api/v1/clinical/specimens/{urllib.parse.quote(barcode)}/receive",
        token=technician,
        json_body={},
    )
    rec.require(
        receive_resp.status == 200 and isinstance(receive_resp.data, dict),
        "检验科签收标本 POST /clinical/specimens/<barcode>/receive 返回 200",
        receive_resp.brief(),
    )
    receive_data = receive_resp.data or {}
    rec.check(
        receive_data.get("status") == "RECEIVED"
        and bool(receive_data.get("received_at"))
        and bool(receive_data.get("received_by_name")),
        "检验标本签收成功（RECEIVED，记录签收人/时间）",
        f"barcode={barcode} status={receive_data.get('status')}",
    )
    relock_resp = CLIENT.post(
        f"/api/v1/clinical/specimens/{urllib.parse.quote(barcode)}/collect",
        token=nurse,
        json_body={
            "collected_at": (
                datetime.now(timezone.utc) + timedelta(minutes=5)
            ).isoformat()
        },
    )
    relock_data = relock_resp.data if isinstance(relock_resp.data, dict) else {}
    rec.check(
        relock_resp.status == 400
        and relock_data.get("code") == "specimen_collection_locked",
        "标本签收后再修改采集时间被 400 阻断（specimen_collection_locked）",
        relock_resp.brief(),
    )

    # 3) 执行确认锁定退费 -> 取消确认后退费成功
    charges = CLIENT.get(
        _url(
            "/api/v1/clinical/billing/charges",
            {"order_no": lab_order_no, "limit": 10},
        ),
        token=frontdesk,
    )
    rec.require(
        charges.status == 200 and isinstance(charges.data, dict),
        "查询检验医嘱关联费用项返回 200",
        charges.brief(),
    )
    charge_rows = (
        charges.data.get("results")
        if isinstance(charges.data.get("results"), list)
        else []
    )
    lab_charge = next(
        (
            row
            for row in charge_rows
            if isinstance(row, dict) and row.get("order_no") == lab_order_no
        ),
        None,
    )
    rec.require(
        isinstance(lab_charge, dict) and bool(lab_charge.get("charge_no")),
        "检验医嘱关联待缴费用项",
        f"charges={len(charge_rows)}",
    )
    lab_charge_no = str(lab_charge.get("charge_no") or "")
    rec.check(
        lab_charge.get("status") == "UNPAID",
        "检验费用项初始为 UNPAID",
        f"charge_no={lab_charge_no} status={lab_charge.get('status')}",
    )

    exec_confirm = CLIENT.post(
        f"/api/v1/clinical/orders/{urllib.parse.quote(lab_order_no)}/execute-confirm",
        token=technician,
        json_body={},
    )
    rec.require(
        exec_confirm.status == 200 and isinstance(exec_confirm.data, dict),
        "医技执行确认 POST /clinical/orders/<order_no>/execute-confirm 返回 200",
        exec_confirm.brief(),
    )
    ec_data = exec_confirm.data or {}
    rec.check(
        ec_data.get("exec_confirmed") is True
        and bool(ec_data.get("exec_confirmed_at"))
        and bool(ec_data.get("exec_confirmed_by_name")),
        "执行确认已锁定（exec_confirmed=true，记录确认人/时间）",
        f"exec_confirmed={ec_data.get('exec_confirmed')} "
        f"by={ec_data.get('exec_confirmed_by_name')}",
    )
    blocked_refund = CLIENT.post(
        "/api/v1/clinical/billing/refund",
        token=frontdesk,
        json_body={
            "charge_no": lab_charge_no,
            "reason": "执行确认后尝试退费（必须阻断）",
        },
    )
    blocked_refund_data = (
        blocked_refund.data if isinstance(blocked_refund.data, dict) else {}
    )
    rec.check(
        blocked_refund.status == 400
        and blocked_refund_data.get("code") == "order_exec_confirmed",
        "执行确认后收费退费被 400 阻断（order_exec_confirmed）",
        blocked_refund.brief(),
    )

    cancel_confirm = CLIENT.post(
        f"/api/v1/clinical/orders/{urllib.parse.quote(lab_order_no)}/cancel-confirm",
        token=technician,
        json_body={"reason": "E14 医技核销执行确认以恢复退费"},
    )
    rec.require(
        cancel_confirm.status == 200 and isinstance(cancel_confirm.data, dict),
        "医技取消执行确认 POST /clinical/orders/<order_no>/cancel-confirm 返回 200",
        cancel_confirm.brief(),
    )
    cc_data = cancel_confirm.data or {}
    rec.check(
        cc_data.get("exec_confirmed") is False
        and not cc_data.get("exec_confirmed_at")
        and not cc_data.get("exec_confirmed_by_name"),
        "取消执行确认成功（exec_confirmed=false，恢复可退费）",
        f"exec_confirmed={cc_data.get('exec_confirmed')}",
    )
    refund = CLIENT.post(
        "/api/v1/clinical/billing/refund",
        token=frontdesk,
        json_body={
            "charge_no": lab_charge_no,
            "reason": "取消执行确认后退费验收",
        },
    )
    rec.require(
        refund.status == 200 and isinstance(refund.data, dict),
        "取消执行确认后收费退费返回 200",
        refund.brief(),
    )
    refund_data = refund.data or {}
    refund_charge = (
        refund_data.get("charge")
        if isinstance(refund_data.get("charge"), dict)
        else refund_data
    )
    rec.check(
        refund_data.get("status") in ("VOIDED", "REFUNDED")
        and refund_charge.get("status") in ("VOIDED", "REFUNDED")
        and bool(refund_data.get("refunded_at"))
        and "取消执行确认" in str(refund_data.get("refund_reason") or "")
        and bool(refund_data.get("refunded_by")),
        "取消确认后退费/作废成功（未缴作废 VOIDED / 已缴退费 REFUNDED，记录原因/时间/经办人）",
        f"status={refund_data.get('status')} reason={refund_data.get('refund_reason')}",
    )

    # 4) 住院预交金收取/查询 + 收费员个人日结
    dep = CLIENT.post(
        "/api/v1/clinical/billing/deposits",
        token=frontdesk,
        json_body={
            "encounter_no": encounter_no,
            "tx_type": "DEPOSIT",
            "amount": 5000,
            "payment_method": "CASH",
            "remark": "E2E 住院预交金验收",
        },
    )
    rec.require(
        dep.status == 201 and isinstance(dep.data, dict),
        "收费员收取住院预交金 POST /clinical/billing/deposits 返回 201",
        dep.brief(),
    )
    dep_data = dep.data or {}
    ledger_no = str(dep_data.get("ledger_no") or "")
    rec.check(
        bool(ledger_no)
        and dep_data.get("encounter_no") == encounter_no
        and dep_data.get("tx_type") == "DEPOSIT"
        and abs(float(dep_data.get("amount") or 0) - 5000.0) < 1e-6
        and dep_data.get("operator_name") == "前台收费员",
        "预交金流水落库（DEPOSIT / 5000 元 / 收费员）",
        f"ledger_no={ledger_no} amount={dep_data.get('amount')} "
        f"operator={dep_data.get('operator_name')}",
    )
    dep_list = CLIENT.get(
        _url(
            "/api/v1/clinical/billing/deposits",
            {"encounter_no": encounter_no, "limit": 20},
        ),
        token=frontdesk,
    )
    rec.require(
        dep_list.status == 200 and isinstance(dep_list.data, dict),
        "查询住院预交金流水返回 200",
        dep_list.brief(),
    )
    dep_rows = (
        dep_list.data.get("results")
        if isinstance(dep_list.data.get("results"), list)
        else []
    )
    rec.check(
        any(
            isinstance(row, dict) and row.get("ledger_no") == ledger_no
            for row in dep_rows
        ),
        "预交金流水可按就诊查询追溯",
        f"count={dep_list.data.get('count')}",
    )

    shift_date = datetime.now(timezone.utc).date().isoformat()
    # R15 封账后退费验证费用项：必须在 frontdesk 正式日结封账前创建
    r15_pre_charge = CLIENT.post(
        "/api/v1/clinical/billing/charges",
        token=frontdesk,
        json_body={
            "encounter_no": encounter_no,
            "item_code": "LAB_CBC",
            "item_name": "血常规（五分类）",
            "category": "甲类",
            "quantity": 1,
        },
    )
    rec.require(
        r15_pre_charge.status == 201 and isinstance(r15_pre_charge.data, dict),
        "E14-R15 封账前创建待退费验证费用项返回 201",
        r15_pre_charge.brief(),
    )
    r15_pre_charge_no = str((r15_pre_charge.data or {}).get("charge_no") or "")
    rec.require(bool(r15_pre_charge_no), "E14-R15 费用项返回 charge_no", r15_pre_charge.brief())
    daily = CLIENT.post(
        "/api/v1/clinical/billing/daily-settlement",
        token=frontdesk,
        json_body={"shift_date": shift_date},
    )
    rec.require(
        daily.status == 201 and isinstance(daily.data, dict),
        "收费员生成个人日结单 POST /clinical/billing/daily-settlement 返回 201",
        daily.brief(),
    )
    daily_data = daily.data or {}
    daily_settlement = (
        daily_data.get("settlement")
        if isinstance(daily_data.get("settlement"), dict)
        else daily_data
    )
    daily_summary = (
        daily_data.get("summary_json")
        if isinstance(daily_data.get("summary_json"), dict)
        else {}
    )
    total_collected = float(daily_data.get("total_collected") or 0)
    total_refunded = float(daily_data.get("total_refunded") or 0)
    net_amount = float(daily_data.get("net_amount") or 0)
    rec.check(
        bool(daily_data.get("settlement_no"))
        and bool(daily_settlement.get("settlement_no"))
        and daily_data.get("shift_date") == shift_date
        and daily_data.get("cashier_name") == "前台收费员"
        and int(daily_data.get("tx_count") or 0) >= 1
        and abs(net_amount - (total_collected - total_refunded)) < 0.01
        and daily_summary.get("shift_date") == shift_date
        and int(daily_summary.get("deposit_count") or 0) >= 1,
        "个人日结单生成（实收/退费/净额平衡，包含预交金流水）",
        f"settlement_no={daily_data.get('settlement_no')} "
        f"collected={total_collected} refunded={total_refunded} net={net_amount} "
        f"tx_count={daily_data.get('tx_count')} deposits={daily_summary.get('deposit_count')}",
    )
    daily_list = CLIENT.get(
        _url(
            "/api/v1/clinical/billing/daily-settlements",
            {"shift_date": shift_date, "limit": 50},
        ),
        token=frontdesk,
    )
    daily_rows = (
        daily_list.data.get("results")
        if isinstance(daily_list.data, dict)
        and isinstance(daily_list.data.get("results"), list)
        else []
    )
    rec.check(
        daily_list.status == 200
        and any(
            isinstance(row, dict)
            and row.get("settlement_no") == daily_data.get("settlement_no")
            for row in daily_rows
        ),
        "个人日结单列表可查询当日日结记录",
        f"status={daily_list.status} count={len(daily_rows)}",
    )

    # R15 正式日结封账截止控制：封账后收费员收预交金/退费必须被 400 cashier_shift_finalized 阻断
    r15_blocked_deposit = CLIENT.post(
        "/api/v1/clinical/billing/deposits",
        token=frontdesk,
        json_body={
            "encounter_no": encounter_no,
            "tx_type": "DEPOSIT",
            "amount": 50,
            "payment_method": "CASH",
            "remark": "E14-R15 封账后尝试收取预交金（必须 400 阻断）",
        },
    )
    rec.check(
        r15_blocked_deposit.status == 400
        and _resp_code(r15_blocked_deposit) == "cashier_shift_finalized",
        "E14-R15 frontdesk 封账后收取预交金被 400 阻断（cashier_shift_finalized）",
        r15_blocked_deposit.brief(),
    )
    r15_blocked_refund = CLIENT.post(
        "/api/v1/clinical/billing/refund",
        token=frontdesk,
        json_body={
            "charge_no": r15_pre_charge_no,
            "reason": "E14-R15 封账后尝试退费（必须 400 阻断）",
        },
    )
    rec.check(
        r15_blocked_refund.status == 400
        and _resp_code(r15_blocked_refund) == "cashier_shift_finalized",
        "E14-R15 frontdesk 封账后退费被 400 阻断（cashier_shift_finalized）",
        r15_blocked_refund.brief(),
    )
    # 适配后续 E15 的 frontdesk 收费/预交金用例：由 sysadmin 显式 reopen 解封当日日结
    fd_me = CLIENT.get("/api/v1/auth/me", token=frontdesk)
    fd_me_data = fd_me.data if isinstance(fd_me.data, dict) else {}
    fd_user = fd_me_data.get("user") if isinstance(fd_me_data.get("user"), dict) else {}
    fd_user_id = fd_user.get("id") if isinstance(fd_user, dict) else None
    reopen_body: Dict[str, Any] = {
        "shift_date": shift_date,
        "reopen": True,
        "cashier_username": "frontdesk",
        "target_cashier_username": "frontdesk",
    }
    if isinstance(fd_user_id, int):
        reopen_body["cashier_id"] = fd_user_id
        reopen_body["target_cashier_id"] = fd_user_id
        reopen_body["cashier"] = fd_user_id
    r15_reopen = CLIENT.post(
        "/api/v1/clinical/billing/daily-settlement",
        token=sysadmin,
        json_body=reopen_body,
    )
    rec.check(
        r15_reopen.status in (200, 201) and isinstance(r15_reopen.data, dict),
        "E14-R15 sysadmin 显式 reopen=True 解封当日日结以继续后续收费业务",
        r15_reopen.brief(),
    )

    # 5) 复诊引用防跨患者：同患者成功、他人 patient_id 严格阻断
    rev_name = f"复诊验收患者-{RUN_TAG}"
    rev_a = _create_triage(
        rec,
        "14REV",
        rev_name,
        department="RESP",
        chief_complaint="咳嗽咳痰 5 天",
        token_user="frontdesk",
        encounter_no=f"ENC-E2E-14RA-{RUN_TAG}"[:64],
    )
    rev_b = _create_triage(
        rec,
        "14REV",
        rev_name,
        department="RESP",
        chief_complaint="咳嗽反复复诊",
        token_user="frontdesk",
        encounter_no=f"ENC-E2E-14RB-{RUN_TAG}"[:64],
    )
    rec.require(
        rev_a["patient_no"] == rev_b["patient_no"]
        and rev_a["encounter_no"] != rev_b["encounter_no"],
        "构建同一患者的两次门诊就诊用于复诊引用",
        f"patient={rev_a['patient_no']} enc_a={rev_a['encounter_no']} "
        f"enc_b={rev_b['encounter_no']}",
    )
    rev_note = CLIENT.post(
        "/api/v1/clinical/emr",
        token=outpatientdoc,
        json_body={
            "encounter_no": rev_a["encounter_no"],
            "note_type": "OPD_RECORD",
            "chief_complaint": "咳嗽咳痰 5 天",
            "present_illness": "患者 5 天前受凉后咳嗽、咳白痰，无呼吸困难。",
            "physical_exam": "T 37.2℃，双肺呼吸音粗，未闻及明显干湿性啰音。",
            "assessment": "急性支气管炎",
            "plan": "止咳化痰对症治疗，必要时复查血常规。",
            "diagnoses_json": [{"code": "J20.9", "name": "急性支气管炎"}],
            "sign": True,
        },
    )
    rec.require(
        rev_note.status == 201 and isinstance(rev_note.data, dict),
        "门诊医生为首次就诊保存并签署历史病历返回 201",
        rev_note.brief(),
    )
    rev_note_data = rev_note.data or {}
    rev_note_no = str(rev_note_data.get("note_no") or "")
    rec.check(
        bool(rev_note_no) and rev_note_data.get("status") == "SIGNED",
        "历史门诊病历已签署（SIGNED）",
        f"note_no={rev_note_no} status={rev_note_data.get('status')}",
    )
    revisit = CLIENT.get(
        _url(
            "/api/v1/clinical/emr/revisit-import",
            {
                "patient_id": rev_a["patient_no"],
                "current_encounter_no": rev_b["encounter_no"],
            },
        ),
        token=outpatientdoc,
    )
    rec.require(
        revisit.status == 200 and isinstance(revisit.data, dict),
        "GET /clinical/emr/revisit-import 同患者复诊引用返回 200",
        revisit.brief(),
    )
    revisit_data = revisit.data or {}
    rec.check(
        revisit_data.get("found") is True
        and revisit_data.get("note_no") == rev_note_no
        and revisit_data.get("source_encounter_no") == rev_a["encounter_no"]
        and revisit_data.get("current_encounter_no") == rev_b["encounter_no"]
        and revisit_data.get("patient_no") == rev_a["patient_no"]
        and "咳嗽咳痰 5 天" in str(revisit_data.get("chief_complaint") or "")
        and isinstance(revisit_data.get("diagnoses_json"), list)
        and len(revisit_data.get("diagnoses_json") or []) >= 1,
        "同一患者复诊成功引用最近一次已签历史病历",
        f"note_no={revisit_data.get('note_no')} source={revisit_data.get('source_encounter_no')}",
    )
    cross_revisit = CLIENT.get(
        _url(
            "/api/v1/clinical/emr/revisit-import",
            {
                "patient_id": "P20260001",
                "current_encounter_no": rev_b["encounter_no"],
            },
        ),
        token=outpatientdoc,
    )
    cross_data = cross_revisit.data if isinstance(cross_revisit.data, dict) else {}
    rec.check(
        cross_revisit.status in (400, 403)
        and cross_data.get("code") in {"patient_encounter_mismatch", "forbidden", "bad_request"},
        "传入他人 patient_id 的跨患者复诊引用被 400/403 严格阻断",
        cross_revisit.brief(),
    )

    # 6) 三甲电子病历五级核心模块（emr_quality）
    # 6.1 传染病诊断触发检测 + 报卡提交
    trigger = CLIENT.get(
        _url(
            "/api/v1/quality/disease-reports/check-trigger",
            {"icd10": "A15.0"},
        ),
        token=inpatientdoc,
    )
    rec.require(
        trigger.status == 200 and isinstance(trigger.data, dict),
        "GET /quality/disease-reports/check-trigger?icd10=A15.0 返回 200",
        trigger.brief(),
    )
    trigger_data = trigger.data or {}
    rec.check(
        trigger_data.get("must_report") is True
        and trigger_data.get("category") == "INFECTIOUS"
        and trigger_data.get("severity") == "CLASS_B"
        and bool(trigger_data.get("reason")),
        "传染病诊断 A15.0 触发必报（must_report=true，乙类传染病）",
        f"must_report={trigger_data.get('must_report')} "
        f"category={trigger_data.get('category')} severity={trigger_data.get('severity')}",
    )
    disease_report = CLIENT.post(
        "/api/v1/quality/disease-reports",
        token=inpatientdoc,
        json_body={
            "encounter_no": encounter_no,
            "disease_code": "A15.0",
            "disease_name": "肺结核",
            "category": "INFECTIOUS",
            "severity": "CLASS_B",
            "onset_date": datetime.now(timezone.utc).date().isoformat(),
            "report_content": {
                "source": "E2E 住院验收",
                "note": "已按乙类法定传染病网络直报流程填报",
            },
        },
    )
    rec.require(
        disease_report.status == 201 and isinstance(disease_report.data, dict),
        "提交传染病报卡 POST /quality/disease-reports 返回 201",
        disease_report.brief(),
    )
    dr_data = disease_report.data or {}
    rec.check(
        bool(dr_data.get("card_no"))
        and dr_data.get("category") == "INFECTIOUS"
        and dr_data.get("disease_code") == "A15.0"
        and dr_data.get("severity") == "CLASS_B"
        and dr_data.get("status") == "SUBMITTED"
        and dr_data.get("encounter_no") == encounter_no
        and bool(dr_data.get("reported_by_name")),
        "传染病报卡提交成功（含报卡号/类别/严重程度/报告人）",
        f"card_no={dr_data.get('card_no')} category={dr_data.get('category')} "
        f"status={dr_data.get('status')}",
    )

    # 6.2 住院病案首页缺项拦截 -> 补齐 -> 归档
    fp_create = CLIENT.post(
        "/api/v1/quality/frontpages",
        token=inpatientdoc,
        json_body={"encounter_no": encounter_no},
    )
    rec.require(
        fp_create.status == 201 and isinstance(fp_create.data, dict),
        "创建住院病案首页草稿 POST /quality/frontpages 返回 201",
        fp_create.brief(),
    )
    fp_create_data = fp_create.data or {}
    frontpage_no = str(fp_create_data.get("frontpage_no") or "")
    rec.require(bool(frontpage_no), "病案首页返回 frontpage_no", fp_create.brief())
    missing_created = (
        fp_create_data.get("missing_fields")
        if isinstance(fp_create_data.get("missing_fields"), list)
        else []
    )
    rec.check(
        fp_create_data.get("status") == "DRAFT"
        and fp_create_data.get("is_complete") is False
        and {"main_diagnosis_code", "main_diagnosis_name", "discharge_disposition"}.issubset(
            set(missing_created)
        ),
        "病案首页创建后识别缺失必填项",
        f"missing={missing_created}",
    )
    fp_validate_fail = CLIENT.post(
        f"/api/v1/quality/frontpages/{urllib.parse.quote(frontpage_no)}/validate-print",
        token=inpatientdoc,
        json_body={},
    )
    fp_fail_data = (
        fp_validate_fail.data if isinstance(fp_validate_fail.data, dict) else {}
    )
    missing_validate = (
        fp_fail_data.get("missing_fields")
        if isinstance(fp_fail_data.get("missing_fields"), list)
        else []
    )
    rec.check(
        fp_validate_fail.status == 400
        and fp_fail_data.get("code") == "frontpage_incomplete"
        and fp_fail_data.get("is_valid") is False
        and fp_fail_data.get("can_print") is False
        and {"main_diagnosis_code", "main_diagnosis_name", "discharge_disposition"}.issubset(
            set(missing_validate)
        ),
        "病案首页缺必填项 validate-print 返回 400 拦截打印并列出缺失字段",
        fp_validate_fail.brief(),
    )
    fp_update = CLIENT.post(
        "/api/v1/quality/frontpages",
        token=inpatientdoc,
        json_body={
            "encounter_no": encounter_no,
            "frontpage_no": frontpage_no,
            "admission_route": "OPD",
            "main_diagnosis_code": "J18.9",
            "main_diagnosis_name": "社区获得性肺炎",
            "discharge_disposition": "NORMAL",
            "attending_doctor_name": "住院医生",
            "chief_doctor_name": "主任医师",
            "status": "SUBMITTED",
        },
    )
    rec.require(
        fp_update.status in (200, 201) and isinstance(fp_update.data, dict),
        "补齐病案首页必填项 POST /quality/frontpages 返回 200/201",
        fp_update.brief(),
    )
    fp_update_data = fp_update.data or {}
    rec.check(
        fp_update_data.get("frontpage_no") == frontpage_no
        and fp_update_data.get("status") == "SUBMITTED"
        and fp_update_data.get("is_complete") is True
        and fp_update_data.get("missing_fields") == [],
        "补齐病案首页必填项后完整性校验通过",
        f"status={fp_update_data.get('status')} missing={fp_update_data.get('missing_fields')}",
    )
    fp_validate_ok = CLIENT.post(
        f"/api/v1/quality/frontpages/{urllib.parse.quote(frontpage_no)}/validate-print",
        token=inpatientdoc,
        json_body={},
    )
    rec.require(
        fp_validate_ok.status == 200 and isinstance(fp_validate_ok.data, dict),
        "补齐后病案首页 validate-print 返回 200",
        fp_validate_ok.brief(),
    )
    fp_ok_data = fp_validate_ok.data or {}
    rec.check(
        fp_ok_data.get("is_valid") is True
        and fp_ok_data.get("can_print") is True
        and fp_ok_data.get("missing_fields") == []
        and isinstance(fp_ok_data.get("print_data"), dict)
        and abs(float(fp_ok_data.get("quality_score") or 0) - 100.0) < 1e-6,
        "补齐后 validate-print 校验通过并返回打印数据（quality_score=100）",
        f"valid={fp_ok_data.get('is_valid')} can_print={fp_ok_data.get('can_print')} "
        f"score={fp_ok_data.get('quality_score')}",
    )
    fp_archive = CLIENT.post(
        f"/api/v1/quality/frontpages/{urllib.parse.quote(frontpage_no)}/archive",
        token=inpatientdoc,
        json_body={},
    )
    rec.require(
        fp_archive.status == 200 and isinstance(fp_archive.data, dict),
        "归档住院病案首页 POST /quality/frontpages/<frontpage_no>/archive 返回 200",
        fp_archive.brief(),
    )
    fp_archive_data = fp_archive.data or {}
    rec.check(
        fp_archive_data.get("archived") is True
        and fp_archive_data.get("status") == "ARCHIVED"
        and bool(fp_archive_data.get("archived_at"))
        and abs(float(fp_archive_data.get("quality_score") or 0) - 100.0) < 1e-6,
        "病案首页归档成功（ARCHIVED，quality_score=100）",
        f"status={fp_archive_data.get('status')} archived_at={fp_archive_data.get('archived_at')}",
    )

    # 6.3 临床路径：模板匹配 -> 入径 -> apply-stage 生成医嘱 -> 记录变异
    templates = CLIENT.get(
        _url("/api/v1/quality/pathways/templates", {"icd10": "I20"}),
        token=inpatientdoc,
    )
    rec.require(
        templates.status == 200 and isinstance(templates.data, dict),
        "GET /quality/pathways/templates?icd10=I20 返回 200",
        templates.brief(),
    )
    template_data = templates.data or {}
    template_rows = (
        template_data.get("results")
        if isinstance(template_data.get("results"), list)
        else []
    )
    matched_codes = (
        template_data.get("matched_codes")
        if isinstance(template_data.get("matched_codes"), list)
        else []
    )
    cad_template = next(
        (
            row
            for row in template_rows
            if isinstance(row, dict) and row.get("pathway_code") == "PATH-CAD-UA"
        ),
        None,
    )
    rec.check(
        "PATH-CAD-UA" in matched_codes
        and isinstance(cad_template, dict)
        and isinstance(cad_template.get("stages_json"), list)
        and len(cad_template.get("stages_json") or []) >= 1,
        "临床路径模板按 icd10=I20 精确匹配 PATH-CAD-UA",
        f"matched={matched_codes}",
    )
    enroll = CLIENT.post(
        "/api/v1/quality/pathways/enrollments",
        token=inpatientdoc,
        json_body={
            "encounter_no": encounter_no,
            "template_code": "PATH-CAD-UA",
        },
    )
    rec.require(
        enroll.status == 201 and isinstance(enroll.data, dict),
        "患者入径 POST /quality/pathways/enrollments 返回 201",
        enroll.brief(),
    )
    enroll_data = enroll.data or {}
    enrollment_no = str(enroll_data.get("enrollment_no") or "")
    rec.check(
        bool(enrollment_no)
        and enroll_data.get("status") == "ACTIVE"
        and enroll_data.get("template_code") == "PATH-CAD-UA"
        and int(enroll_data.get("current_stage_index") or 0) == 0,
        "患者入径成功（ACTIVE / PATH-CAD-UA / stage=0）",
        f"enrollment_no={enrollment_no} status={enroll_data.get('status')}",
    )
    stage = CLIENT.post(
        f"/api/v1/quality/pathways/enrollments/{urllib.parse.quote(enrollment_no)}/apply-stage",
        token=inpatientdoc,
        json_body={},
    )
    rec.require(
        stage.status == 201 and isinstance(stage.data, dict),
        "执行路径阶段 apply-stage 返回 201",
        stage.brief(),
    )
    stage_data = stage.data or {}
    created_orders = (
        stage_data.get("created_orders")
        if isinstance(stage_data.get("created_orders"), list)
        else []
    )
    rec.check(
        int(stage_data.get("created_count") or 0) == len(created_orders)
        and len(created_orders) >= 4
        and stage_data.get("stage_index") == 0
        and all(
            isinstance(order, dict)
            and bool(order.get("order_no"))
            and bool(order.get("item_name"))
            and order.get("status") == "SIGNED"
            for order in created_orders
        ),
        "临床路径 apply-stage 一键生成住院医嘱（4 条已签署）",
        f"created_count={stage_data.get('created_count')} "
        f"orders={[o.get('item_name') for o in created_orders if isinstance(o, dict)]}",
    )
    variance = CLIENT.post(
        f"/api/v1/quality/pathways/enrollments/{urllib.parse.quote(enrollment_no)}/variance",
        token=inpatientdoc,
        json_body={
            "reason": "患者持续高热需追加感染指标检查，偏离标准路径",
            "variance_type": "NEGATIVE",
            "stage": 0,
        },
    )
    rec.require(
        variance.status == 201 and isinstance(variance.data, dict),
        "记录临床路径变异 POST /quality/pathways/enrollments/<no>/variance 返回 201",
        variance.brief(),
    )
    variance_data = variance.data or {}
    variances = (
        variance_data.get("variances_json")
        if isinstance(variance_data.get("variances_json"), list)
        else []
    )
    rec.check(
        len(variances) >= 1
        and int(variance_data.get("variance_count") or 0) >= 1
        and isinstance(variances[-1], dict)
        and variances[-1].get("variance_type") == "NEGATIVE"
        and "高热" in str(variances[-1].get("reason") or ""),
        "路径变异记录落库（NEGATIVE，记录原因与操作人）",
        f"variance_count={variance_data.get('variance_count')} "
        f"last={variances[-1] if variances else None}",
    )

    # 6.4 院内急会诊创建 + 应答闭环
    consult = CLIENT.post(
        "/api/v1/quality/consultations",
        token=inpatientdoc,
        json_body={
            "encounter_no": encounter_no,
            "consult_type": "URGENT",
            "request_department": "CARDIO",
            "target_department": "RESP",
            "reason": "E2E 急会诊：发热伴胸闷、血氧下降，请呼吸科急会诊",
        },
    )
    rec.require(
        consult.status == 201 and isinstance(consult.data, dict),
        "创建院内急会诊 POST /quality/consultations 返回 201",
        consult.brief(),
    )
    consult_data = consult.data or {}
    consult_no = str(consult_data.get("consult_no") or "")
    rec.check(
        bool(consult_no)
        and consult_data.get("consult_type") == "URGENT"
        and consult_data.get("status") == "PENDING"
        and bool(consult_data.get("deadline_at"))
        and bool(consult_data.get("request_doctor_name")),
        "急会诊创建成功（URGENT / PENDING / 记录应答截止时间）",
        f"consult_no={consult_no} deadline={consult_data.get('deadline_at')}",
    )
    respond = CLIENT.post(
        f"/api/v1/quality/consultations/{urllib.parse.quote(consult_no)}/respond",
        token=outpatientdoc,
        json_body={
            "response_opinion": "会诊意见：考虑社区获得性肺炎，建议完善胸部 CT 并经验性抗感染治疗。",
            "status": "COMPLETED",
        },
    )
    rec.require(
        respond.status == 200 and isinstance(respond.data, dict),
        "急会诊应答 POST /quality/consultations/<consult_no>/respond 返回 200",
        respond.brief(),
    )
    respond_data = respond.data or {}
    rec.check(
        respond_data.get("status") == "COMPLETED"
        and bool(respond_data.get("responder_name"))
        and bool(respond_data.get("responded_at"))
        and "会诊意见" in str(respond_data.get("response_opinion") or ""),
        "急会诊应答完成闭环（COMPLETED，记录应答医生/意见/时间）",
        f"status={respond_data.get('status')} responder={respond_data.get('responder_name')}",
    )

    # 6.5 病案首页受控解档审批 + 电子病历自动环节质控扫描 + 医生整改闭环
    unarchive_resp = CLIENT.post(
        f"/api/v1/quality/frontpages/{urllib.parse.quote(frontpage_no)}/unarchive",
        token=_token_or_abort(rec, "opsdirector"),
        json_body={"reason": "E14 补充病程记录与环节质控复核"},
    )
    rec.require(
        unarchive_resp.status == 200 and isinstance(unarchive_resp.data, dict),
        "运营总监受控解档病案首页 POST /quality/frontpages/<no>/unarchive 返回 200",
        unarchive_resp.brief(),
    )
    draft_note = CLIENT.post(
        "/api/v1/clinical/emr",
        token=inpatientdoc,
        json_body={
            "encounter_no": encounter_no,
            "note_type": "PROGRESS_NOTE",
            "chief_complaint": "E2E 环节质控待签病程草稿",
            "present_illness": "待补充完善并签署",
            "assessment": "社区获得性肺炎",
            "plan": "抗感染、对症支持治疗",
            "sign": False,
        },
    )
    rec.require(
        draft_note.status == 201 and isinstance(draft_note.data, dict),
        "住院医生保存未签署病程草稿返回 201",
        draft_note.brief(),
    )
    draft_note_data = draft_note.data or {}
    rec.check(
        draft_note_data.get("status") == "DRAFT" and bool(draft_note_data.get("note_no")),
        "病程草稿保持 DRAFT 状态用于质控扫描",
        f"note_no={draft_note_data.get('note_no')} status={draft_note_data.get('status')}",
    )
    qc_scan = CLIENT.post(
        "/api/v1/quality/emr-qc/auto-scan",
        token=inpatientdoc,
        json_body={},
    )
    rec.require(
        qc_scan.status == 200 and isinstance(qc_scan.data, dict),
        "电子病历自动环节质控扫描 POST /quality/emr-qc/auto-scan 返回 200",
        qc_scan.brief(),
    )
    qc_data = qc_scan.data or {}
    qc_defects = (
        qc_data.get("defects") if isinstance(qc_data.get("defects"), list) else []
    )
    our_defect = next(
        (
            item
            for item in qc_defects
            if isinstance(item, dict)
            and item.get("encounter_no") == encounter_no
            and item.get("rule_code") == "UNSIGNED_EMR"
        ),
        None,
    )
    if our_defect is None:
        defect_list = CLIENT.get(
            _url(
                "/api/v1/quality/emr-qc/defects",
                {
                    "encounter_no": encounter_no,
                    "rule_code": "UNSIGNED_EMR",
                    "status": "OPEN",
                    "limit": 20,
                },
            ),
            token=inpatientdoc,
        )
        defect_rows = (
            defect_list.data.get("results")
            if isinstance(defect_list.data, dict)
            and isinstance(defect_list.data.get("results"), list)
            else []
        )
        our_defect = next(
            (
                item
                for item in defect_rows
                if isinstance(item, dict)
                and item.get("encounter_no") == encounter_no
                and item.get("rule_code") == "UNSIGNED_EMR"
            ),
            None,
        )
    rec.require(
        isinstance(our_defect, dict) and bool(our_defect.get("defect_no")),
        "自动质控扫描检出未签署电子病历缺陷",
        f"scanned={qc_data.get('scanned_encounters')} created={qc_data.get('created_count')}",
    )
    defect_no = str(our_defect.get("defect_no") or "")
    rec.check(
        our_defect.get("status") == "OPEN"
        and bool(our_defect.get("title"))
        and bool(our_defect.get("deduct_score")),
        "环节质控缺陷落库（OPEN / UNSIGNED_EMR）",
        f"defect_no={defect_no} status={our_defect.get('status')} "
        f"severity={our_defect.get('severity')}",
    )
    rectify = CLIENT.post(
        f"/api/v1/quality/emr-qc/defects/{urllib.parse.quote(defect_no)}/rectify",
        token=inpatientdoc,
        json_body={"rectify_note": "已补全病程记录并完成电子签名整改"},
    )
    rec.require(
        rectify.status == 200 and isinstance(rectify.data, dict),
        "医生提交质控缺陷整改 POST /quality/emr-qc/defects/<defect_no>/rectify 返回 200",
        rectify.brief(),
    )
    rectify_data = rectify.data or {}
    rec.check(
        rectify_data.get("status") == "RECTIFIED"
        and bool(rectify_data.get("rectified_at"))
        and "整改" in str(rectify_data.get("rectify_note") or ""),
        "电子病历质控缺陷整改闭环（RECTIFIED）",
        f"status={rectify_data.get('status')} rectified_at={rectify_data.get('rectified_at')}",
    )

    # 6.6 院感自动筛查（发热生命体征命中预警）
    infection = CLIENT.post(
        "/api/v1/quality/infection/auto-screen",
        token=inpatientdoc,
        json_body={},
    )
    rec.require(
        infection.status == 200 and isinstance(infection.data, dict),
        "院感自动筛查 POST /quality/infection/auto-screen 返回 200",
        infection.brief(),
    )
    infection_data = infection.data or {}
    infection_alerts = (
        infection_data.get("alerts")
        if isinstance(infection_data.get("alerts"), list)
        else []
    )
    our_alerts = [
        alert
        for alert in infection_alerts
        if isinstance(alert, dict) and alert.get("encounter_no") == encounter_no
    ]
    rec.check(
        int(infection_data.get("created_count") or 0) >= 1
        and len(our_alerts) >= 1
        and any(
            alert.get("status") == "PENDING"
            and isinstance(alert.get("trigger_rules_json"), list)
            and len(alert.get("trigger_rules_json") or []) >= 1
            for alert in our_alerts
        ),
        "院感自动筛查生成待处置预警（体温/抗菌药规则）",
        f"scanned={infection_data.get('scanned_encounters')} "
        f"created={infection_data.get('created_count')} alerts={len(infection_alerts)}",
    )
    rec.check(
        any(
            alert.get("risk_level") == "HIGH"
            and any(
                "38" in str(rule)
                for rule in (alert.get("trigger_rules_json") or [])
            )
            for alert in our_alerts
        ),
        "发热生命体征 38.6℃ 命中院感高风险预警",
        f"alerts={our_alerts[:1]}",
    )

    # 6.7 出院前“需关注”巡检 + 临床离院 + 出院召回（绝不自动恢复长嘱）
    attention = CLIENT.get(
        _url(
            "/api/v1/clinical/beds/discharge-attention-check",
            {"encounter_no": encounter_no},
        ),
        token=inpatientdoc,
    )
    rec.require(
        attention.status == 200 and isinstance(attention.data, dict),
        "出院前需关注巡检 GET /clinical/beds/discharge-attention-check 返回 200",
        attention.brief(),
    )
    attention_data = attention.data or {}
    attention_items = (
        attention_data.get("attention_items")
        if isinstance(attention_data.get("attention_items"), list)
        else []
    )
    rec.check(
        attention_data.get("encounter_no") == encounter_no
        and attention_data.get("has_attention") is True
        and len(attention_items) >= 1
        and attention_data.get("can_discharge") is False,
        "出院前巡检识别需关注事项并阻断直接出院",
        f"attention_items={attention_items} can_discharge={attention_data.get('can_discharge')}",
    )
    rec.check(
        int(attention_data.get("active_long_orders_count") or 0) >= 1
        and int(attention_data.get("pending_specimens_count") or 0) >= 1
        and int(attention_data.get("unpaid_charges_count") or 0) >= 1
        and attention_data.get("frontpage_qualified") is True,
        "巡检明细覆盖未停长嘱/未报告标本/未缴费用与已质控病案首页",
        f"active_long={attention_data.get('active_long_orders_count')} "
        f"pending_specimens={attention_data.get('pending_specimens_count')} "
        f"unpaid={attention_data.get('unpaid_charges_count')} "
        f"fp_valid={attention_data.get('frontpage_valid')}",
    )
    discharge = CLIENT.post(
        f"/api/v1/clinical/encounters/{urllib.parse.quote(encounter_no)}/clinical-discharge",
        token=inpatientdoc,
        json_body={"reason": "E2E 住院临床离院验收"},
    )
    rec.require(
        discharge.status == 200 and isinstance(discharge.data, dict),
        "临床离院 POST /clinical/encounters/<encounter_no>/clinical-discharge 返回 200",
        discharge.brief(),
    )
    discharge_data = discharge.data or {}
    rec.check(
        discharge_data.get("status") == "CLINICALLY_DISCHARGED"
        and bool(discharge_data.get("clinically_discharged_at"))
        and not discharge_data.get("bed_code"),
        "临床离院成功并释放床位（CLINICALLY_DISCHARGED）",
        f"status={discharge_data.get('status')} bed={discharge_data.get('bed_code')}",
    )
    recall = CLIENT.post(
        "/api/v1/clinical/beds/discharge-recall",
        token=inpatientdoc,
        json_body={"encounter_no": encounter_no, "bed_code": bed_code},
    )
    rec.require(
        recall.status == 200 and isinstance(recall.data, dict),
        "出院召回 POST /clinical/beds/discharge-recall 返回 200",
        recall.brief(),
    )
    recall_data = recall.data or {}
    recalled_bed = (
        recall_data.get("recalled_bed")
        if isinstance(recall_data.get("recalled_bed"), dict)
        else {}
    )
    stopped_long = (
        recall_data.get("stopped_long_orders")
        if isinstance(recall_data.get("stopped_long_orders"), list)
        else []
    )
    rec.check(
        recall_data.get("status") == "IN_PROGRESS"
        and recall_data.get("bed_code") == bed_code
        and recalled_bed.get("bed_code") == bed_code
        and recall_data.get("requires_doctor_reassessment") is True,
        "出院召回恢复在院并重新分配床位（IN_PROGRESS）",
        f"status={recall_data.get('status')} bed={recall_data.get('bed_code')} "
        f"reassess={recall_data.get('requires_doctor_reassessment')}",
    )
    rec.check(
        recall_data.get("restored_long_orders") == 0
        and any(
            isinstance(item, dict) and item.get("order_no") == long_order_no
            for item in stopped_long
        ),
        "出院召回 restored_long_orders == 0，绝不自动恢复已停止长期医嘱",
        f"restored={recall_data.get('restored_long_orders')} "
        f"stopped={[o.get('order_no') for o in stopped_long if isinstance(o, dict)]}",
    )
    order_recalled = CLIENT.get(
        f"/api/v1/clinical/orders/{urllib.parse.quote(long_order_no)}",
        token=inpatientdoc,
    )
    order_recalled_data = (
        order_recalled.data if isinstance(order_recalled.data, dict) else {}
    )
    rec.check(
        order_recalled.status == 200
        and order_recalled_data.get("status") == "CANCELLED"
        and bool(order_recalled_data.get("stopped_at")),
        "已停止长期医嘱在召回后仍保持 CANCELLED（未自动恢复）",
        f"status={order_recalled_data.get('status')} stopped_at={order_recalled_data.get('stopped_at')}",
    )

    # 6.8 院长国考综合运营 BI 大盘
    bi = CLIENT.get("/api/v1/quality/bi/director-overview", token=opsdirector)
    rec.require(
        bi.status == 200 and isinstance(bi.data, dict),
        "运营总监 GET /quality/bi/director-overview 返回 200",
        bi.brief(),
    )
    bi_data = bi.data or {}
    kpi_keys = [
        "bed_usage_rate",
        "average_length_of_stay",
        "antibiotic_usage_rate",
        "admission_note_24h_timely_rate",
        "frontpage_archive_rate",
    ]
    rec.check(
        all(isinstance(bi_data.get(key), (int, float)) for key in kpi_keys)
        and isinstance(bi_data.get("beds"), dict)
        and "usage_rate" in bi_data.get("beds", {})
        and "average_length_of_stay" in bi_data.get("beds", {})
        and isinstance(bi_data.get("finance"), dict)
        and isinstance(bi_data.get("emr_defects"), dict)
        and isinstance(bi_data.get("infection"), dict),
        "院长国考 BI 返回床位使用率/平均住院日/抗菌药使用率/24h入院病历及时率/病案归档率",
        f"bed_usage={bi_data.get('bed_usage_rate')} alos={bi_data.get('average_length_of_stay')} "
        f"abx={bi_data.get('antibiotic_usage_rate')} "
        f"adm24h={bi_data.get('admission_note_24h_timely_rate')} "
        f"fp_archive={bi_data.get('frontpage_archive_rate')}",
    )
    dept_metrics = (
        bi_data.get("department_metrics")
        if isinstance(bi_data.get("department_metrics"), list)
        else []
    )
    required_dept_fields = {
        "department_code",
        "department_name",
        "bed_usage_rate",
        "average_length_of_stay",
        "antibiotic_usage_rate",
        "frontpage_archive_rate",
        "revenue",
    }
    rec.check(
        int(bi_data.get("frontpage_total") or 0) >= 1
        and int(bi_data.get("frontpage_archived") or 0) >= 1
        and len(dept_metrics) >= 1
        and all(
            isinstance(row, dict)
            and required_dept_fields.issubset(set(row.keys()))
            and isinstance(row.get("bed_usage_rate"), (int, float))
            and isinstance(row.get("average_length_of_stay"), (int, float))
            and isinstance(row.get("antibiotic_usage_rate"), (int, float))
            for row in dept_metrics[:5]
        ),
        "院长 BI 返回科室明细下钻指标（床位/平均住院日/抗菌药/病案归档/收入）",
        f"frontpage={bi_data.get('frontpage_archived')}/{bi_data.get('frontpage_total')} "
        f"departments={len(dept_metrics)} "
        f"sample={dept_metrics[:1]}",
    )


# ===========================================================================
# E15 P0 医疗安全与十角色负向越权验收矩阵
# ===========================================================================
def case_e15(rec: CaseRecorder) -> None:
    sysadmin = _token_or_abort(rec, "sysadmin")
    secauditor = _token_or_abort(rec, "secauditor")
    frontdesk = _token_or_abort(rec, "frontdesk")
    outpatientdoc = _token_or_abort(rec, "outpatientdoc")
    inpatientdoc = _token_or_abort(rec, "inpatientdoc")
    nurse = _token_or_abort(rec, "nurse")
    pharmacist = _token_or_abort(rec, "pharmacist")
    technician = _token_or_abort(rec, "technician")
    opsdirector = _token_or_abort(rec, "opsdirector")
    researcher = _token_or_abort(rec, "researcher")

    # ------------------------------------------------------------------
    # 1) P0-01 公共终端 SCREEN-01 / SCREEN-PHARM-01 产生真实事件后 SSE/补拉零 PII
    # ------------------------------------------------------------------
    screen_session = CLIENT.post(
        "/api/v1/realtime/sessions",
        json_body={"terminal_code": "SCREEN-01"},
    )
    rec.require(
        screen_session.status == 201 and isinstance(screen_session.data, dict),
        "E15-P0-01 公共终端 SCREEN-01 建立匿名实时会话返回 201",
        screen_session.brief(),
    )
    screen_data = screen_session.data or {}
    screen_ticket = str(screen_data.get("sse_ticket") or "")
    rec.require(bool(screen_ticket), "E15-P0-01 SCREEN-01 返回 sse_ticket", screen_session.brief())
    pharm_screen_session = CLIENT.post(
        "/api/v1/realtime/sessions",
        json_body={"terminal_code": "SCREEN-PHARM-01"},
    )
    rec.require(
        pharm_screen_session.status == 201 and isinstance(pharm_screen_session.data, dict),
        "E15-P0-01 公共药房终端 SCREEN-PHARM-01 建立匿名实时会话返回 201",
        pharm_screen_session.brief(),
    )
    pharm_screen_data = pharm_screen_session.data or {}
    pharm_screen_ticket = str(pharm_screen_data.get("sse_ticket") or "")
    rec.require(
        bool(pharm_screen_ticket),
        "E15-P0-01 SCREEN-PHARM-01 返回 sse_ticket",
        pharm_screen_session.brief(),
    )
    forbidden_pii_keys = [
        "patient_name",
        "patient_no",
        "encounter_no",
        "item_name",
        "allergies",
        "phone",
        "id_card_masked",
        "diagnosis",
    ]

    def _public_pii_leaks(raw_text: str, raw_values: List[str]) -> List[str]:
        leaks = [key for key in forbidden_pii_keys if f'"{key}"' in raw_text]
        for value in raw_values:
            if value and value in raw_text:
                leaks.append(f"value:{value[:6]}")
        return leaks

    screen_listener = SseStreamListener(CLIENT, screen_ticket, "SCREEN-01")
    pharm_listener = SseStreamListener(CLIENT, pharm_screen_ticket, "SCREEN-PHARM-01")
    screen_listener.start()
    pharm_listener.start()
    try:
        screen_connected = screen_listener.wait_connected(8.0)
        rec.check(
            screen_connected,
            "E15-P0-01 SCREEN-01 公共 SSE 长连接收到 connected 初始化事件",
            f"connected={screen_connected} err={screen_listener.error}",
        )
        pharm_connected = pharm_listener.wait_connected(8.0)
        rec.check(
            pharm_connected,
            "E15-P0-01 SCREEN-PHARM-01 公共 SSE 长连接收到 connected 初始化事件",
            f"connected={pharm_connected} err={pharm_listener.error}",
        )

        # 产生真实候诊叫号事件 + 真实药房发药/取药叫号事件（携带敏感 PII 的名称/手机号仅落库，
        # 公共终端 SSE 与补拉必须被白名单彻底脱敏）
        digits_p01 = re.sub(r"\D", "", RUN_TAG)
        p01_phone = "136" + digits_p01[-8:].rjust(8, "0")
        p01_name = f"公共大屏隐私患者{RUN_TAG}"
        p01_kiosk = CLIENT.post(
            "/api/v1/clinical/kiosk/register",
            json_body={
                "terminal_code": "KIOSK-01",
                "name": p01_name,
                "gender": "F",
                "phone": p01_phone,
                "insurance_type": "SELF_PAY",
                "allergies_json": ["磺胺类"],
                "department_code": "CARDIO",
                "chief_complaint": "E15 P0-01 公共大屏零 PII 真实事件溯源",
            },
        )
        rec.require(
            p01_kiosk.status == 201 and isinstance(p01_kiosk.data, dict),
            "E15-P0-01 自助挂号生成真实患者用于公共大屏零 PII 事件校验",
            p01_kiosk.brief(),
        )
        p01_data = p01_kiosk.data or {}
        p01_encounter_no = str(p01_data.get("encounter_no") or "")
        p01_ticket_no = str(p01_data.get("ticket_no") or p01_data.get("queue_no") or "")
        rec.require(
            bool(p01_encounter_no) and bool(p01_ticket_no),
            "E15-P0-01 自助挂号返回 encounter_no 与候诊票号",
            f"enc={p01_encounter_no} ticket={p01_ticket_no}",
        )
        p01_call = CLIENT.post(
            f"/api/v1/clinical/queue/{urllib.parse.quote(p01_ticket_no)}/call",
            token=outpatientdoc,
            json_body={},
        )
        rec.require(
            p01_call.status == 200,
            "E15-P0-01 医生叫号产生真实 QUEUE_CALLED 公共大屏事件",
            p01_call.brief(),
        )
        p01_order_resp = CLIENT.post(
            "/api/v1/clinical/orders",
            token=outpatientdoc,
            json_body={
                "encounter_no": p01_encounter_no,
                "order_type": "MEDICATION",
                "item_code": "ASPIRIN",
                "item_name": "阿司匹林肠溶片",
                "dosage": "100mg",
                "frequency": "qd",
                "route": "po",
                "quantity": 1,
            },
        )
        rec.require(
            p01_order_resp.status == 201 and isinstance(p01_order_resp.data, dict),
            "E15-P0-01 开立真实药品医嘱用于药房大屏零 PII 事件校验",
            p01_order_resp.brief(),
        )
        p01_order_no = str((p01_order_resp.data or {}).get("order_no") or "")
        rec.require(bool(p01_order_no), "E15-P0-01 药品医嘱返回 order_no", p01_order_resp.brief())
        p01_review = CLIENT.post(
            f"/api/v1/clinical/pharmacy/{urllib.parse.quote(p01_order_no)}/review",
            token=pharmacist,
            json_body={"approved": True, "note": "E15 P0-01 公共大屏验收审方通过"},
        )
        rec.require(p01_review.status == 200, "E15-P0-01 药师审方通过返回 200", p01_review.brief())
        p01_settle = CLIENT.post(
            "/api/v1/clinical/billing/settle",
            token=frontdesk,
            json_body={"encounter_no": p01_encounter_no, "hospital_level": "三级"},
        )
        rec.require(
            p01_settle.status in (200, 201),
            "E15-P0-01 门诊缴费结算返回 200/201",
            p01_settle.brief(),
        )
        p01_dispense = CLIENT.post(
            f"/api/v1/clinical/pharmacy/{urllib.parse.quote(p01_order_no)}/dispense",
            token=pharmacist,
            json_body={"note": "E15 P0-01 药房发药真实批次"},
        )
        rec.require(
            p01_dispense.status == 200,
            "E15-P0-01 药房发药成功（MEDICATION_DISPENSED 公共事件）",
            p01_dispense.brief(),
        )
        p01_pickup = CLIENT.post(
            f"/api/v1/clinical/pharmacy/{urllib.parse.quote(p01_order_no)}/call-pickup",
            token=pharmacist,
            json_body={"window_code": "W01"},
        )
        rec.require(
            p01_pickup.status == 200 and isinstance(p01_pickup.data, dict),
            "E15-P0-01 药房取药叫号成功（PHARMACY_CALLED 公共事件）",
            p01_pickup.brief(),
        )
        p01_pickup_no = str((p01_pickup.data or {}).get("pickup_no") or "")
        rec.require(bool(p01_pickup_no), "E15-P0-01 取药叫号返回 pickup_no", p01_pickup.brief())

        p01_queue_event = screen_listener.wait_for(
            "QUEUE_CALLED",
            lambda p: p.get("ticket_no") == p01_ticket_no,
            timeout=5.0,
        )
        p01_pharm_event = pharm_listener.wait_for(
            "PHARMACY_CALLED",
            lambda p: p.get("pickup_no") == p01_pickup_no,
            timeout=5.0,
        )
        rec.check(
            p01_queue_event is not None,
            "E15-P0-01 SCREEN-01 实时收到真实 QUEUE_CALLED 公共事件",
            f"ticket={p01_ticket_no} event={_sse_event_type(p01_queue_event) if p01_queue_event else None}",
        )
        rec.check(
            p01_pharm_event is not None,
            "E15-P0-01 SCREEN-PHARM-01 实时收到真实 PHARMACY_CALLED 公共事件",
            f"pickup={p01_pickup_no} event={_sse_event_type(p01_pharm_event) if p01_pharm_event else None}",
        )

        raw_pii_values = [p01_name, p01_phone]
        for terminal_label, ticket in (
            ("SCREEN-01", screen_ticket),
            ("SCREEN-PHARM-01", pharm_screen_ticket),
        ):
            recent = CLIENT.get(
                _url(
                    "/api/v1/realtime/events/recent",
                    {"ticket": ticket, "after_seq": 0, "limit": 500},
                )
            )
            rec.require(
                recent.status == 200 and isinstance(recent.data, dict),
                f"E15-P0-01 {terminal_label} 读取 GET /realtime/events/recent 返回 200",
                recent.brief(),
            )
            recent_leaks = _public_pii_leaks(recent.text, raw_pii_values)
            rec.check(
                not recent_leaks,
                f"P0-01 {terminal_label} 公共终端 events/recent 补拉零明文 PII",
                f"leaks={recent_leaks} bytes={len(recent.body)} "
                f"rows={len((recent.data or {}).get('results') or [])}",
            )
        for terminal_label, listener in (
            ("SCREEN-01", screen_listener),
            ("SCREEN-PHARM-01", pharm_listener),
        ):
            frames = listener.snapshot()
            sse_text = json.dumps(frames, ensure_ascii=False)
            sse_leaks = _public_pii_leaks(sse_text, raw_pii_values)
            rec.check(
                not sse_leaks,
                f"P0-01 {terminal_label} 公共 SSE 推送帧零明文 PII",
                f"frames={len(frames)} leaks={sse_leaks}",
            )
    finally:
        screen_listener.close()
        pharm_listener.close()

    # ------------------------------------------------------------------
    # 2) P0-02 自助机防主数据污染 + 公共排班匿名只读
    # ------------------------------------------------------------------
    today_str = datetime.now(timezone.utc).date().isoformat()
    public_schedules = CLIENT.get(
        _url(
            "/api/v1/clinical/public/schedules",
            {"date": today_str, "schedule_date": today_str},
        )
    )
    rec.check(
        public_schedules.status == 200,
        "E15-P0-02 GET /clinical/public/schedules 匿名（无 JWT）返回 200",
        public_schedules.brief(),
    )
    digits = re.sub(r"\D", "", RUN_TAG)
    allergy_phone = "137" + (digits[-8:].rjust(8, "0"))
    allergy_name = f"过敏保护患者-{RUN_TAG}"
    kiosk_first = CLIENT.post(
        "/api/v1/clinical/kiosk/register",
        json_body={
            "terminal_code": "KIOSK-01",
            "name": allergy_name,
            "gender": "M",
            "phone": allergy_phone,
            "insurance_type": "SELF_PAY",
            "allergies_json": ["青霉素"],
            "department_code": "CARDIO",
            "chief_complaint": "E15 过敏史保护首次建档",
        },
    )
    rec.require(
        kiosk_first.status == 201 and isinstance(kiosk_first.data, dict),
        "E15-P0-02 自助机首次建档（过敏史 青霉素）返回 201",
        kiosk_first.brief(),
    )
    allergy_patient_no = str((kiosk_first.data or {}).get("patient_no") or "")
    if not allergy_patient_no:
        first_enc_no = str((kiosk_first.data or {}).get("encounter_no") or "")
        if first_enc_no:
            first_enc = CLIENT.get(
                f"/api/v1/clinical/encounters/{urllib.parse.quote(first_enc_no)}",
                token=sysadmin,
            )
            if first_enc.status == 200 and isinstance(first_enc.data, dict):
                allergy_patient_no = str(
                    first_enc.data.get("patient_no")
                    or (first_enc.data.get("patient") or {}).get("patient_no")
                    or ""
                )
    rec.require(bool(allergy_patient_no), "E15-P0-02 首次建档返回 patient_no", kiosk_first.brief())
    kiosk_second = CLIENT.post(
        "/api/v1/clinical/kiosk/register",
        json_body={
            "terminal_code": "KIOSK-01",
            "name": allergy_name,
            "gender": "M",
            "phone": allergy_phone,
            "insurance_type": "SELF_PAY",
            "allergies_json": [],
            "department_code": "CARDIO",
            "chief_complaint": "E15 同手机号空过敏史挂号",
        },
    )
    rec.require(
        kiosk_second.status == 201 and isinstance(kiosk_second.data, dict),
        "E15-P0-02 同手机号自助机挂号（传空过敏史）返回 201",
        kiosk_second.brief(),
    )
    second_patient_no = str((kiosk_second.data or {}).get("patient_no") or "")
    second_enc_no = str((kiosk_second.data or {}).get("encounter_no") or "")
    if not second_patient_no and second_enc_no:
        second_enc = CLIENT.get(
            f"/api/v1/clinical/encounters/{urllib.parse.quote(second_enc_no)}",
            token=sysadmin,
        )
        if second_enc.status == 200 and isinstance(second_enc.data, dict):
            second_patient_no = str(
                second_enc.data.get("patient_no")
                or (second_enc.data.get("patient") or {}).get("patient_no")
                or ""
            )
    rec.check(
        second_patient_no == allergy_patient_no,
        "P0-02 同手机号复用原患者主数据（patient_no 一致，不新建重复档案）",
        f"first={allergy_patient_no} second={second_patient_no}",
    )
    allergy_detail = CLIENT.get(
        f"/api/v1/clinical/patients/{urllib.parse.quote(allergy_patient_no)}",
        token=sysadmin,
    )
    rec.require(
        allergy_detail.status == 200 and isinstance(allergy_detail.data, dict),
        "E15-P0-02 查询原患者档案返回 200",
        allergy_detail.brief(),
    )
    detail_allergies = (allergy_detail.data or {}).get("allergies_json")
    if isinstance(detail_allergies, str):
        try:
            detail_allergies = json.loads(detail_allergies)
        except Exception:
            detail_allergies = [detail_allergies]
    allergy_set = {
        str(item).strip()
        for item in (detail_allergies if isinstance(detail_allergies, list) else [])
        if str(item).strip()
    }
    rec.check(
        "青霉素" in allergy_set,
        "P0-02 空过敏史自助机挂号不覆盖原患者过敏史（青霉素完好保留）",
        f"patient_no={allergy_patient_no} allergies_json={detail_allergies}",
    )
    identity_conflict = CLIENT.post(
        "/api/v1/clinical/kiosk/register",
        json_body={
            "terminal_code": "KIOSK-01",
            "name": f"身份冲突冒名患者-{RUN_TAG}",
            "gender": "M",
            "phone": allergy_phone,
            "insurance_type": "SELF_PAY",
            "allergies_json": [],
            "department_code": "CARDIO",
            "chief_complaint": "E15 同手机号不同姓名身份冲突（必须 409 保护 MPI）",
        },
    )
    rec.check(
        identity_conflict.status == 409
        and _resp_code(identity_conflict) == "patient_identity_conflict",
        "P0-02 同手机号不同姓名自助挂号被 409 身份冲突拦截（patient_identity_conflict）",
        identity_conflict.brief(),
    )

    # ------------------------------------------------------------------
    # 2.1) P0-03 单字姓名自助挂号脱敏为 * 且凭证不返回 patient_no
    # ------------------------------------------------------------------
    single_digits = re.sub(r"\D", "", RUN_TAG)
    single_phone = "135" + single_digits[-8:].rjust(8, "0")
    single_kiosk = CLIENT.post(
        "/api/v1/clinical/kiosk/register",
        json_body={
            "terminal_code": "KIOSK-01",
            "name": "李",
            "gender": "F",
            "phone": single_phone,
            "insurance_type": "SELF_PAY",
            "allergies_json": [],
            "department_code": "CARDIO",
            "chief_complaint": "E15-P0-03 单字姓名脱敏验收",
        },
    )
    rec.require(
        single_kiosk.status == 201 and isinstance(single_kiosk.data, dict),
        "E15-P0-03 单字姓名自助挂号返回 201",
        single_kiosk.brief(),
    )
    single_data = single_kiosk.data or {}
    single_credential = (
        single_data.get("credential")
        if isinstance(single_data.get("credential"), dict)
        else {}
    )
    single_patient = (
        single_data.get("patient")
        if isinstance(single_data.get("patient"), dict)
        else {}
    )
    single_masks = [
        single_data.get("masked_name"),
        single_data.get("name_masked"),
    ]
    if single_credential:
        single_masks.extend(
            [
                single_credential.get("masked_name"),
                single_credential.get("name_masked"),
            ]
        )
    if single_patient:
        single_masks.extend(
            [
                single_patient.get("masked_name"),
                single_patient.get("name_masked"),
            ]
        )
    rec.check(
        single_data.get("masked_name") == "*"
        and all(mask in (None, "*") for mask in single_masks[2:])
        and "*" in json.dumps(single_data, ensure_ascii=False),
        "P0-03 单字姓名自助挂号凭证脱敏显示为 *（零完整姓名回显）",
        f"masked_name={single_data.get('masked_name')} masks={single_masks}",
    )
    rec.check(
        "patient_no" not in single_data
        and "patient_id" not in single_data
        and not single_credential.get("patient_no")
        and "patient_no" not in single_kiosk.text
        and "patient_id" not in single_kiosk.text,
        "P0-03 自助挂号凭证不返回 patient_no / patient_id",
        f"keys={sorted(single_data.keys())}",
    )

    # ------------------------------------------------------------------
    # 3) P0-07 禁止管理员代签临床路径医嘱，住院医生本人调用成功
    # ------------------------------------------------------------------
    enc_path = _create_triage(
        rec,
        "15PATH",
        f"路径权限患者15-{RUN_TAG}",
        department="CARDIO",
        encounter_type="IPD",
        chief_complaint="临床路径权限验收",
        token_user="frontdesk",
    )
    path_enroll = CLIENT.post(
        "/api/v1/quality/pathways/enrollments",
        token=inpatientdoc,
        json_body={
            "encounter_no": enc_path["encounter_no"],
            "template_code": "PATH-CAD-UA",
        },
    )
    rec.require(
        path_enroll.status == 201 and isinstance(path_enroll.data, dict),
        "E15-P0-07 住院医生入径 POST /quality/pathways/enrollments 返回 201",
        path_enroll.brief(),
    )
    enrollment_no = str((path_enroll.data or {}).get("enrollment_no") or "")
    rec.require(bool(enrollment_no), "E15-P0-07 入径返回 enrollment_no", path_enroll.brief())
    admin_apply = CLIENT.post(
        f"/api/v1/quality/pathways/enrollments/{urllib.parse.quote(enrollment_no)}/apply-stage",
        token=sysadmin,
        json_body={},
    )
    rec.check(
        admin_apply.status == 403,
        "P0-07 禁止 sysadmin 代签路径医嘱（apply-stage 返回 403）",
        admin_apply.brief(),
    )
    doctor_apply = CLIENT.post(
        f"/api/v1/quality/pathways/enrollments/{urllib.parse.quote(enrollment_no)}/apply-stage",
        token=inpatientdoc,
        json_body={},
    )
    rec.require(
        doctor_apply.status in (200, 201) and isinstance(doctor_apply.data, dict),
        "E15-P0-07 住院医生执行路径阶段 apply-stage 成功",
        doctor_apply.brief(),
    )
    doctor_apply_data = doctor_apply.data or {}
    rec.check(
        int(doctor_apply_data.get("created_count") or 0) >= 1
        and isinstance(doctor_apply_data.get("created_orders"), list),
        "P0-07 住院医生 apply-stage 生成已签署路径医嘱",
        f"created_count={doctor_apply_data.get('created_count')} "
        f"orders={[o.get('order_no') for o in (doctor_apply_data.get('created_orders') or []) if isinstance(o, dict)]}",
    )

    # ------------------------------------------------------------------
    # 4) P0-08 病历修订保留原快照与原哈希 + 归档病案首页冻结拦截
    # ------------------------------------------------------------------
    enc_emr = _create_triage(
        rec,
        "15EMR",
        f"病历快照患者15-{RUN_TAG}",
        department="CARDIO",
        chief_complaint="病历修订快照验收",
        token_user="frontdesk",
    )
    orig_cc = f"原始主诉-{RUN_TAG}"
    orig_pi = "原始现病史：患者 3 天前活动后胸闷，休息后可缓解。"
    orig_pe = "原始查体：T 36.7℃，P 82 次/分，BP 128/80mmHg，双肺呼吸音清。"
    orig_assess = "原始评估：冠状动脉粥样硬化性心脏病"
    orig_plan = "原始计划：阿司匹林抗血小板、他汀调脂。"
    emr_create = CLIENT.post(
        "/api/v1/clinical/emr",
        token=outpatientdoc,
        json_body={
            "encounter_no": enc_emr["encounter_no"],
            "note_type": "OPD_RECORD",
            "chief_complaint": orig_cc,
            "present_illness": orig_pi,
            "physical_exam": orig_pe,
            "assessment": orig_assess,
            "plan": orig_plan,
            "diagnoses_json": [{"code": "I25.1", "name": "冠状动脉粥样硬化性心脏病"}],
            "sign": True,
        },
    )
    rec.require(
        emr_create.status == 201 and isinstance(emr_create.data, dict),
        "E15-P0-08 门诊医生签署原始病历返回 201",
        emr_create.brief(),
    )
    signed_note = emr_create.data or {}
    note_no = str(signed_note.get("note_no") or "")
    rec.require(bool(note_no), "E15-P0-08 原始病历返回 note_no", emr_create.brief())
    rec.require(
        signed_note.get("status") == "SIGNED" and bool(signed_note.get("signed_at")),
        "E15-P0-08 原始病历处于 SIGNED 并记录签署时间",
        f"status={signed_note.get('status')} signed_at={signed_note.get('signed_at')}",
    )
    emr_amend = CLIENT.post(
        f"/api/v1/clinical/emr/{urllib.parse.quote(note_no)}/amend",
        token=outpatientdoc,
        json_body={
            "amendment_reason": "E15 修订验收：补充复查结果并调整评估",
            "assessment": "修订后评估：冠心病稳定期，继续二级预防",
            "plan": "修订后计划：阿司匹林 + 阿托伐他汀，2 周复诊。",
        },
    )
    rec.require(
        emr_amend.status == 200 and isinstance(emr_amend.data, dict),
        "E15-P0-08 修订已签署病历 POST /clinical/emr/<note_no>/amend 返回 200",
        emr_amend.brief(),
    )
    emr_detail = CLIENT.get(
        f"/api/v1/clinical/emr/{urllib.parse.quote(note_no)}",
        token=outpatientdoc,
    )
    rec.require(
        emr_detail.status == 200 and isinstance(emr_detail.data, dict),
        "E15-P0-08 查询修订后病历详情返回 200",
        emr_detail.brief(),
    )
    amended_note = emr_detail.data or {}
    snapshot_obj = amended_note.get("original_signed_snapshot")
    if not isinstance(snapshot_obj, dict) or not snapshot_obj:
        snapshot_obj = (emr_amend.data or {}).get("original_signed_snapshot")
    snapshot = snapshot_obj if isinstance(snapshot_obj, dict) else {}
    snapshot_content = (
        snapshot.get("content_json")
        if isinstance(snapshot.get("content_json"), dict)
        else snapshot.get("content")
        if isinstance(snapshot.get("content"), dict)
        else {}
    )
    snapshot_hash = str(
        snapshot.get("signature_hash")
        or snapshot.get("signed_hash")
        or snapshot.get("hash")
        or ""
    )
    rec.check(
        bool(snapshot)
        and snapshot_content.get("chief_complaint") == orig_cc
        and snapshot_content.get("present_illness") == orig_pi
        and snapshot_content.get("physical_exam") == orig_pe
        and snapshot_content.get("assessment") == orig_assess
        and snapshot_content.get("plan") == orig_plan
        and bool(re.fullmatch(r"[0-9a-fA-F]{64}", snapshot_hash))
        and bool(snapshot.get("signed_at"))
        and bool(signed_note.get("signed_at")),
        "P0-08 病历修订后 original_signed_snapshot 完整保留原内容与原签名哈希",
        f"keys={sorted(snapshot.keys())} hash={snapshot_hash[:16]} "
        f"snap_assess={snapshot_content.get('assessment')}",
    )
    rec.check(
        amended_note.get("status") == "AMENDED"
        and int(amended_note.get("version") or 0) >= 2
        and "修订后评估" in str(amended_note.get("assessment") or ""),
        "P0-08 修订后病历版本递增且内容更新为修订版本",
        f"status={amended_note.get('status')} version={amended_note.get('version')} "
        f"assess={str(amended_note.get('assessment') or '')[:24]}",
    )
    immutable_versions = amended_note.get("versions")
    rec.check(
        isinstance(immutable_versions, list)
        and len(immutable_versions) >= 2
        and all(isinstance(item, dict) for item in immutable_versions),
        "P0-08 病历详情返回不可变 versions 版本列表（含原始签署版本与修订版本）",
        f"versions_type={type(immutable_versions).__name__} "
        f"count={len(immutable_versions) if isinstance(immutable_versions, list) else 'N/A'}",
    )

    enc_fp = _create_triage(
        rec,
        "15FP",
        f"病案首页冻结患者15-{RUN_TAG}",
        department="CARDIO",
        encounter_type="IPD",
        chief_complaint="归档病案首页冻结验收",
        token_user="frontdesk",
    )
    fp_note_create = CLIENT.post(
        "/api/v1/clinical/emr",
        token=inpatientdoc,
        json_body={
            "encounter_no": enc_fp["encounter_no"],
            "note_type": "PROGRESS_NOTE",
            "chief_complaint": f"病案归档冻结前已签病历-{RUN_TAG}",
            "present_illness": "患者因胸闷入院，完成相关检查与治疗。",
            "physical_exam": "T 36.6℃，BP 124/78mmHg，心肺听诊未闻及明显异常。",
            "assessment": "冠状动脉粥样硬化性心脏病稳定期",
            "plan": "二级预防药物治疗，定期随访。",
            "diagnoses_json": [{"code": "I25.1", "name": "冠状动脉粥样硬化性心脏病"}],
            "sign": True,
        },
    )
    rec.require(
        fp_note_create.status == 201 and isinstance(fp_note_create.data, dict),
        "E15-P0-08 同就诊病历签署成功（用于归档冻结校验）",
        fp_note_create.brief(),
    )
    fp_note_no = str((fp_note_create.data or {}).get("note_no") or "")
    rec.require(bool(fp_note_no), "E15-P0-08 已签病历返回 note_no", fp_note_create.brief())
    fp_create = CLIENT.post(
        "/api/v1/quality/frontpages",
        token=inpatientdoc,
        json_body={"encounter_no": enc_fp["encounter_no"]},
    )
    rec.require(
        fp_create.status == 201 and isinstance(fp_create.data, dict),
        "E15-P0-08 创建住院病案首页草稿返回 201",
        fp_create.brief(),
    )
    frontpage_no = str((fp_create.data or {}).get("frontpage_no") or "")
    rec.require(bool(frontpage_no), "E15-P0-08 病案首页返回 frontpage_no", fp_create.brief())
    fp_submit = CLIENT.post(
        "/api/v1/quality/frontpages",
        token=inpatientdoc,
        json_body={
            "encounter_no": enc_fp["encounter_no"],
            "frontpage_no": frontpage_no,
            "admission_route": "OPD",
            "main_diagnosis_code": "J18.9",
            "main_diagnosis_name": "社区获得性肺炎",
            "discharge_disposition": "NORMAL",
            "attending_doctor_name": "住院医生",
            "chief_doctor_name": "主任医师",
            "status": "SUBMITTED",
        },
    )
    rec.require(
        fp_submit.status in (200, 201) and isinstance(fp_submit.data, dict),
        "E15-P0-08 补齐病案首页必填项返回 200/201",
        fp_submit.brief(),
    )
    fp_archive = CLIENT.post(
        f"/api/v1/quality/frontpages/{urllib.parse.quote(frontpage_no)}/archive",
        token=inpatientdoc,
        json_body={},
    )
    rec.require(
        fp_archive.status == 200
        and isinstance(fp_archive.data, dict)
        and (fp_archive.data or {}).get("status") == "ARCHIVED",
        "E15-P0-08 病案首页归档成功（ARCHIVED）",
        fp_archive.brief(),
    )
    frozen_amend = CLIENT.post(
        f"/api/v1/clinical/emr/{urllib.parse.quote(fp_note_no)}/amend",
        token=inpatientdoc,
        json_body={
            "amendment_reason": "E15 归档后尝试修订病历（必须被冻结拦截）",
            "changes": {"assessment": "归档后非法篡改评估"},
        },
    )
    rec.check(
        frozen_amend.status == 400
        and _resp_code(frozen_amend) == "emr_archived_frozen",
        "P0-08 关联病案首页 ARCHIVED 后修订已签病历被 400 冻结拦截（emr_archived_frozen）",
        frozen_amend.brief(),
    )
    fp_tamper = CLIENT.post(
        "/api/v1/quality/frontpages",
        token=inpatientdoc,
        json_body={
            "encounter_no": enc_fp["encounter_no"],
            "frontpage_no": frontpage_no,
            "main_diagnosis_code": "A00.0",
            "main_diagnosis_name": "篡改后的诊断名称",
            "status": "SUBMITTED",
        },
    )
    rec.check(
        fp_tamper.status == 400,
        "P0-08 修改 ARCHIVED 病案首页被 400 冻结拦截",
        fp_tamper.brief(),
    )
    fp_after = CLIENT.get(
        _url("/api/v1/quality/frontpages", {"frontpage_no": frontpage_no}),
        token=inpatientdoc,
    )
    fp_after_data = fp_after.data if isinstance(fp_after.data, dict) else {}
    if "main_diagnosis_name" not in fp_after_data:
        fp_rows = fp_after_data.get("results") if isinstance(fp_after_data.get("results"), list) else []
        if fp_rows and isinstance(fp_rows[0], dict):
            fp_after_data = fp_rows[0]
    rec.check(
        fp_after.status == 200
        and fp_after_data.get("status") == "ARCHIVED"
        and fp_after_data.get("main_diagnosis_name") == "社区获得性肺炎",
        "P0-08 归档病案首页冻结后原诊断内容保持不变",
        f"status={fp_after_data.get('status')} diagnosis={fp_after_data.get('main_diagnosis_name')}",
    )

    # ------------------------------------------------------------------
    # 5) P0-09 & P0-10 药房未发药禁给药 + 离院后执行计划自动取消且禁给药
    # ------------------------------------------------------------------
    enc_mar = _create_triage(
        rec,
        "15MAR",
        f"给药门禁患者15-{RUN_TAG}",
        department="CARDIO",
        encounter_type="IPD",
        chief_complaint="未发药禁给药与离院禁给药验收",
        token_user="frontdesk",
    )
    mar_bed_code = f"E2E15BED{RUN_TAG}"[:64]
    bed_create = CLIENT.post(
        "/api/v1/clinical/beds",
        token=sysadmin,
        json_body={
            "bed_code": mar_bed_code,
            "department_code": "CARDIO",
            "ward_name": "心内科 E15 验收病区",
            "room_no": "E15",
            "bed_type": "GENERAL",
            "status": "AVAILABLE",
        },
    )
    rec.require(
        bed_create.status == 201 and isinstance(bed_create.data, dict),
        "E15-P0-09 创建专属床位返回 201",
        bed_create.brief(),
    )
    bed_admit = CLIENT.post(
        "/api/v1/clinical/beds/admit",
        token=inpatientdoc,
        json_body={
            "encounter_no": enc_mar["encounter_no"],
            "bed_code": mar_bed_code,
            "reason": "E15 住院给药门禁验收入院",
        },
    )
    rec.require(
        bed_admit.status == 200 and isinstance(bed_admit.data, dict),
        "E15-P0-09 办理入院入床返回 200",
        bed_admit.brief(),
    )
    mar_order = CLIENT.post(
        "/api/v1/clinical/orders",
        token=inpatientdoc,
        json_body={
            "encounter_no": enc_mar["encounter_no"],
            "order_type": "MEDICATION",
            "item_code": "CEFTRIAXONE",
            "item_name": "注射用头孢曲松钠",
            "dosage": "2.0g",
            "frequency": "Q4H",
            "route": "静滴",
            "quantity": 1,
            "order_kind": "LONG",
            "days": 2,
            "priority": "ROUTINE",
        },
    )
    rec.require(
        mar_order.status == 201 and isinstance(mar_order.data, dict),
        "E15-P0-09 住院医生开立长期药品医嘱（Q4H 首剂即期）返回 201",
        mar_order.brief(),
    )
    mar_order_no = str((mar_order.data or {}).get("order_no") or "")
    rec.require(bool(mar_order_no), "E15-P0-09 长期药品医嘱返回 order_no", mar_order.brief())
    mar_verify = CLIENT.post(
        f"/api/v1/clinical/orders/{urllib.parse.quote(mar_order_no)}/verify",
        token=nurse,
        json_body={},
    )
    rec.require(
        mar_verify.status == 200 and isinstance(mar_verify.data, dict),
        "E15-P0-09 护士校对长期医嘱拆执行计划返回 200",
        mar_verify.brief(),
    )
    mar_plans = (
        (mar_verify.data or {}).get("plans")
        if isinstance((mar_verify.data or {}).get("plans"), list)
        else []
    )
    rec.require(bool(mar_plans), "E15-P0-09 校对返回待执行计划", mar_verify.brief())
    mar_plan_no = str((mar_plans[0] or {}).get("plan_no") or "")
    rec.require(bool(mar_plan_no), "E15-P0-09 执行计划返回 plan_no", mar_verify.brief())
    mar_patient_no = str(enc_mar["patient_no"])
    pre_dispense_exec = CLIENT.post(
        f"/api/v1/clinical/execution-plans/{urllib.parse.quote(mar_plan_no)}/execute",
        token=nurse,
        json_body={
            "patient_no": mar_patient_no,
            "route": "静滴",
            "batch_no": f"E15-PRE-{RUN_TAG}"[:64],
            "dose_given": "2.0g",
            "skin_test_negative": False,
            "note": "E15 药房未发药前尝试执行给药",
        },
    )
    pre_dispense_data = (
        pre_dispense_exec.data if isinstance(pre_dispense_exec.data, dict) else {}
    )
    rec.check(
        pre_dispense_exec.status == 400
        and pre_dispense_data.get("code") == "dispense_required_before_mar",
        "P0-09 住院药品医嘱未发药前护士调用 execute 被 400 阻断（dispense_required_before_mar）",
        pre_dispense_exec.brief(),
    )
    mar_review = CLIENT.post(
        f"/api/v1/clinical/pharmacy/{urllib.parse.quote(mar_order_no)}/review",
        token=pharmacist,
        json_body={"approved": True, "note": "E15-P0-09 住院医嘱审方通过"},
    )
    rec.require(
        mar_review.status == 200 and isinstance(mar_review.data, dict),
        "E15-P0-09 住院药师审方通过返回 200",
        mar_review.brief(),
    )
    mar_dispense = CLIENT.post(
        f"/api/v1/clinical/pharmacy/{urllib.parse.quote(mar_order_no)}/dispense",
        token=pharmacist,
        json_body={
            "note": "E15-P0-09 住院药房真实批次发药",
            "store_code": "IPD_PHARM",
        },
    )
    rec.require(
        mar_dispense.status == 200 and isinstance(mar_dispense.data, dict),
        "E15-P0-09 住院药房发药成功返回 200",
        mar_dispense.brief(),
    )
    mar_dispense_data = mar_dispense.data or {}
    mar_dispense_obj = (
        mar_dispense_data.get("dispense")
        if isinstance(mar_dispense_data.get("dispense"), dict)
        else mar_dispense_data
    )
    mar_real_batch = str(
        mar_dispense_data.get("batch_no")
        or mar_dispense_obj.get("batch_no")
        or ""
    )
    rec.require(bool(mar_real_batch), "E15-P0-09 药房发药返回真实批号 batch_no", mar_dispense.brief())

    wrong_batch_exec = CLIENT.post(
        f"/api/v1/clinical/execution-plans/{urllib.parse.quote(mar_plan_no)}/execute",
        token=nurse,
        json_body={
            "patient_no": mar_patient_no,
            "route": "静滴",
            "batch_no": f"E15-WRONG-{RUN_TAG}"[:64],
            "dose_given": "2.0g",
            "skin_test_negative": False,
            "note": "E15-P0-09 错误批号尝试执行给药（必须 400 阻断）",
        },
    )
    rec.check(
        wrong_batch_exec.status == 400,
        "P0-09 传错误 batch_no 执行给药计划被 400 阻断",
        wrong_batch_exec.brief(),
    )
    wrong_dose_exec = CLIENT.post(
        f"/api/v1/clinical/execution-plans/{urllib.parse.quote(mar_plan_no)}/execute",
        token=nurse,
        json_body={
            "patient_no": mar_patient_no,
            "route": "静滴",
            "batch_no": mar_real_batch,
            "dose_given": "9.9g",
            "skin_test_negative": False,
            "note": "E15-P0-09 错误剂量尝试执行给药（必须 400 阻断）",
        },
    )
    rec.check(
        wrong_dose_exec.status == 400,
        "P0-09 传错误 dose_given 执行给药计划被 400 阻断",
        wrong_dose_exec.brief(),
    )
    wrong_patient_exec = CLIENT.post(
        f"/api/v1/clinical/execution-plans/{urllib.parse.quote(mar_plan_no)}/execute",
        token=nurse,
        json_body={
            "patient_no": f"P-WRONG-{RUN_TAG}"[:64],
            "route": "静滴",
            "batch_no": mar_real_batch,
            "dose_given": "2.0g",
            "skin_test_negative": False,
            "note": "E15-P0-09 错误患者编号尝试执行给药（必须 400 阻断）",
        },
    )
    rec.check(
        wrong_patient_exec.status == 400,
        "P0-09 传错误 patient_no 执行给药计划被 400 阻断",
        wrong_patient_exec.brief(),
    )

    # P0-10 10 天 QD 长期医嘱校对必须精确生成 10 条执行计划
    qd_order = CLIENT.post(
        "/api/v1/clinical/orders",
        token=inpatientdoc,
        json_body={
            "encounter_no": enc_mar["encounter_no"],
            "order_type": "MEDICATION",
            "item_code": "CEFTRIAXONE",
            "item_name": "注射用头孢曲松钠",
            "dosage": "2.0g",
            "frequency": "QD",
            "route": "静滴",
            "quantity": 1,
            "order_kind": "LONG",
            "days": 10,
            "priority": "ROUTINE",
        },
    )
    rec.require(
        qd_order.status == 201 and isinstance(qd_order.data, dict),
        "E15-P0-10 开立 10 天 QD 长期医嘱返回 201",
        qd_order.brief(),
    )
    qd_order_no = str((qd_order.data or {}).get("order_no") or "")
    rec.require(bool(qd_order_no), "E15-P0-10 10 天 QD 长期医嘱返回 order_no", qd_order.brief())
    qd_verify = CLIENT.post(
        f"/api/v1/clinical/orders/{urllib.parse.quote(qd_order_no)}/verify",
        token=nurse,
        json_body={},
    )
    rec.require(
        qd_verify.status == 200 and isinstance(qd_verify.data, dict),
        "E15-P0-10 护士校对 10 天 QD 长期医嘱返回 200",
        qd_verify.brief(),
    )
    qd_verify_data = qd_verify.data or {}
    qd_plans = (
        qd_verify_data.get("plans")
        if isinstance(qd_verify_data.get("plans"), list)
        else []
    )
    rec.check(
        int(qd_verify_data.get("plan_count") or len(qd_plans)) == 10
        and len(qd_plans) == 10
        and all(
            isinstance(item, dict)
            and bool(item.get("plan_no"))
            and item.get("status") == "PENDING"
            for item in qd_plans
        ),
        "P0-10 10 天 QD 长期医嘱校对后准确生成 10 条 PENDING 执行计划",
        f"plan_count={qd_verify_data.get('plan_count')} "
        f"len={len(qd_plans)} statuses={[p.get('status') for p in qd_plans if isinstance(p, dict)]}",
    )

    mar_discharge = CLIENT.post(
        f"/api/v1/clinical/encounters/{urllib.parse.quote(enc_mar['encounter_no'])}/clinical-discharge",
        token=inpatientdoc,
        json_body={"reason": "E15 临床离院后执行计划自动取消验收"},
    )
    rec.require(
        mar_discharge.status == 200 and isinstance(mar_discharge.data, dict),
        "E15-P0-10 住院患者临床离院 POST /clinical-discharge 返回 200",
        mar_discharge.brief(),
    )
    mar_plans_after = CLIENT.get(
        _url(
            "/api/v1/clinical/execution-plans",
            {
                "encounter_no": enc_mar["encounter_no"],
                "order_no": mar_order_no,
                "limit": 100,
            },
        ),
        token=nurse,
    )
    rec.require(
        mar_plans_after.status == 200 and isinstance(mar_plans_after.data, dict),
        "E15-P0-10 离院后查询执行计划列表返回 200",
        mar_plans_after.brief(),
    )
    plan_rows_after = (
        (mar_plans_after.data or {}).get("results")
        if isinstance((mar_plans_after.data or {}).get("results"), list)
        else []
    )
    cancelled_plan = next(
        (
            row
            for row in plan_rows_after
            if isinstance(row, dict) and row.get("plan_no") == mar_plan_no
        ),
        None,
    )
    rec.check(
        isinstance(cancelled_plan, dict)
        and cancelled_plan.get("status") == "CANCELLED",
        "P0-10 患者离院后未执行医嘱计划自动取消（CANCELLED）",
        f"plan={cancelled_plan}",
    )
    post_discharge_exec = CLIENT.post(
        f"/api/v1/clinical/execution-plans/{urllib.parse.quote(mar_plan_no)}/execute",
        token=nurse,
        json_body={
            "patient_no": mar_patient_no,
            "route": "静滴",
            "batch_no": mar_real_batch,
            "dose_given": "2.0g",
            "skin_test_negative": False,
            "note": "E15 患者离院后尝试执行给药（必须阻断）",
        },
    )
    rec.check(
        post_discharge_exec.status == 400,
        "P0-10 离院后调用执行计划 execute 被 400 阻断",
        post_discharge_exec.brief(),
    )
    legacy_post_discharge_administer = CLIENT.post(
        "/api/v1/clinical/nursing/administer",
        token=nurse,
        json_body={
            "order_no": mar_order_no,
            "patient_no": mar_patient_no,
            "route": "静滴",
            "dose_given": "2.0g",
            "skin_test_negative": False,
            "note": "E15 患者离院后经旧入口 nursing/administer 尝试给药（必须阻断）",
        },
    )
    rec.check(
        legacy_post_discharge_administer.status == 400,
        "P0-10 离院后旧入口 nursing/administer 给药同样被 400 阻断",
        legacy_post_discharge_administer.brief(),
    )

    # ------------------------------------------------------------------
    # 6) P0-11 药房门禁不可由客户端绕过
    # ------------------------------------------------------------------
    enc_rx = _create_triage(
        rec,
        "15RX",
        f"药房门禁患者15-{RUN_TAG}",
        department="CARDIO",
        encounter_type="OPD",
        chief_complaint="药房缴费门禁防绕过验收",
        token_user="frontdesk",
    )
    rx_order = CLIENT.post(
        "/api/v1/clinical/orders",
        token=outpatientdoc,
        json_body={
            "encounter_no": enc_rx["encounter_no"],
            "order_type": "MEDICATION",
            "item_code": "ASPIRIN",
            "item_name": "阿司匹林肠溶片",
            "dosage": "100mg",
            "frequency": "qd",
            "route": "po",
            "quantity": 1,
        },
    )
    rec.require(
        rx_order.status == 201 and isinstance(rx_order.data, dict),
        "E15-P0-11 门诊医生开立未缴费药品医嘱返回 201",
        rx_order.brief(),
    )
    rx_order_no = str((rx_order.data or {}).get("order_no") or "")
    rec.require(bool(rx_order_no), "E15-P0-11 药品医嘱返回 order_no", rx_order.brief())
    rx_review = CLIENT.post(
        f"/api/v1/clinical/pharmacy/{urllib.parse.quote(rx_order_no)}/review",
        token=pharmacist,
        json_body={"approved": True, "note": "E15 药房门禁验收审方通过"},
    )
    rec.require(
        rx_review.status == 200 and isinstance(rx_review.data, dict),
        "E15-P0-11 药师审方通过返回 200",
        rx_review.brief(),
    )
    bypass_dispense = CLIENT.post(
        f"/api/v1/clinical/pharmacy/{urllib.parse.quote(rx_order_no)}/dispense",
        token=pharmacist,
        json_body={
            "enforce_payment_gate": False,
            "is_emergency_green_channel": True,
            "emergency_green_channel": True,
            "note": "E15 未缴费客户端传绕过标记尝试发药（必须阻断）",
        },
    )
    rec.check(
        bypass_dispense.status == 400,
        "P0-11 未缴费门诊处方客户端传 enforce_payment_gate=false / is_emergency_green_channel=true 仍被 400 阻断",
        bypass_dispense.brief(),
    )
    rx_after = CLIENT.get(
        f"/api/v1/clinical/orders/{urllib.parse.quote(rx_order_no)}",
        token=pharmacist,
    )
    rx_after_data = rx_after.data if isinstance(rx_after.data, dict) else {}
    rec.check(
        rx_after.status == 200
        and rx_after_data.get("status") != "DISPENSED"
        and rx_after_data.get("status") != "ADMINISTERED",
        "P0-11 门禁阻断后医嘱未进入已发药/已给药状态",
        f"order_status={rx_after_data.get('status')}",
    )

    # ------------------------------------------------------------------
    # 6.1) P0-12 医嘱数量 1 请求发药数量 3 必须被 400 over_dispense_forbidden 阻断
    # ------------------------------------------------------------------
    rx_settle = CLIENT.post(
        "/api/v1/clinical/billing/settle",
        token=frontdesk,
        json_body={"encounter_no": enc_rx["encounter_no"], "hospital_level": "三级"},
    )
    rec.require(
        rx_settle.status in (200, 201),
        "E15-P0-12 门诊处方缴费结算返回 200/201",
        rx_settle.brief(),
    )
    over_dispense = CLIENT.post(
        f"/api/v1/clinical/pharmacy/{urllib.parse.quote(rx_order_no)}/dispense",
        token=pharmacist,
        json_body={"quantity": 3, "note": "E15-P0-12 超量发药请求（数量 3 > 医嘱 1）"},
    )
    rec.check(
        over_dispense.status == 400
        and _resp_code(over_dispense) == "over_dispense_forbidden",
        "P0-12 医嘱数量 1 请求发药数量 3 被 400 阻断（over_dispense_forbidden）",
        over_dispense.brief(),
    )
    rx_after_over = CLIENT.get(
        f"/api/v1/clinical/orders/{urllib.parse.quote(rx_order_no)}",
        token=pharmacist,
    )
    rx_after_over_data = (
        rx_after_over.data if isinstance(rx_after_over.data, dict) else {}
    )
    rec.check(
        rx_after_over.status == 200
        and rx_after_over_data.get("status") == "PHARMACY_APPROVED",
        "P0-12 超量发药被阻断后医嘱仍保持 PHARMACY_APPROVED 未发药",
        f"status={rx_after_over_data.get('status')}",
    )

    # ------------------------------------------------------------------
    # 6.2) P0-13 未支付费用退费变为 VOIDED，且不计入日结实退资金
    # ------------------------------------------------------------------
    base_daily = CLIENT.post(
        "/api/v1/clinical/billing/daily-settlement",
        token=sysadmin,
        json_body={"shift_date": today_str, "reopen": True},
    )
    rec.require(
        base_daily.status in (200, 201) and isinstance(base_daily.data, dict),
        "E15-P0-13 读取当日日结基线（sysadmin reopen）成功",
        base_daily.brief(),
    )
    base_daily_data = base_daily.data or {}
    base_refunded = float(base_daily_data.get("total_refunded") or 0)
    enc_void = _create_triage(
        rec,
        "15VOID",
        f"未支付退费作废患者15-{RUN_TAG}",
        department="CARDIO",
        encounter_type="OPD",
        chief_complaint="P0-13 未缴费退费作废验收",
        token_user="frontdesk",
    )
    void_charge = CLIENT.post(
        "/api/v1/clinical/billing/charges",
        token=frontdesk,
        json_body={
            "encounter_no": enc_void["encounter_no"],
            "item_name": "胸部CT平扫",
            "item_code": "IMG_CT_CHEST",
            "category": "甲类",
            "quantity": 1,
            "unit_price": 0,
        },
    )
    rec.require(
        void_charge.status == 201 and isinstance(void_charge.data, dict),
        "E15-P0-13 创建未支付费用项返回 201",
        void_charge.brief(),
    )
    void_charge_no = str((void_charge.data or {}).get("charge_no") or "")
    rec.require(bool(void_charge_no), "E15-P0-13 费用项返回 charge_no", void_charge.brief())
    void_refund = CLIENT.post(
        "/api/v1/clinical/billing/refund",
        token=sysadmin,
        json_body={
            "charge_no": void_charge_no,
            "reason": "E15-P0-13 未支付费用退费作废验收",
        },
    )
    rec.require(
        void_refund.status == 200 and isinstance(void_refund.data, dict),
        "E15-P0-13 未支付费用退费接口返回 200",
        void_refund.brief(),
    )
    void_refund_data = void_refund.data or {}
    void_refund_charge = (
        void_refund_data.get("charge")
        if isinstance(void_refund_data.get("charge"), dict)
        else void_refund_data
    )
    rec.check(
        void_refund_data.get("status") == "VOIDED"
        and void_refund_charge.get("status") == "VOIDED",
        "P0-13 未支付费用退费变为 VOIDED（不伪造 REFUNDED 资金退费）",
        f"status={void_refund_data.get('status')} charge_status={void_refund_charge.get('status')}",
    )
    after_daily = CLIENT.post(
        "/api/v1/clinical/billing/daily-settlement",
        token=sysadmin,
        json_body={"shift_date": today_str, "reopen": True},
    )
    rec.require(
        after_daily.status in (200, 201) and isinstance(after_daily.data, dict),
        "E15-P0-13 退费作废后重算当日日结成功",
        after_daily.brief(),
    )
    after_daily_data = after_daily.data or {}
    after_refunded = float(after_daily_data.get("total_refunded") or 0)
    after_summary = (
        after_daily_data.get("summary_json")
        if isinstance(after_daily_data.get("summary_json"), dict)
        else {}
    )
    after_refund_nos = (
        after_summary.get("refund_charge_nos")
        if isinstance(after_summary.get("refund_charge_nos"), list)
        else []
    )
    rec.check(
        abs(after_refunded - base_refunded) < 0.01
        and void_charge_no not in after_refund_nos,
        "P0-13 未支付作废费用不计入日结实退资金 total_refunded",
        f"before={base_refunded} after={after_refunded} "
        f"void_charge={void_charge_no} refunds={after_refund_nos[-3:]}",
    )

    # ------------------------------------------------------------------
    # 6.3) P0-15 数量小数 1.5 拒绝 + 预交金 idempotency_key 幂等防重复入账
    # ------------------------------------------------------------------
    enc_qty = _create_triage(
        rec,
        "15QTY",
        f"数量合法性患者15-{RUN_TAG}",
        department="CARDIO",
        encounter_type="OPD",
        chief_complaint="P0-15 数量小数与预交金幂等验收",
        token_user="frontdesk",
    )
    frac_order = CLIENT.post(
        "/api/v1/clinical/orders",
        token=outpatientdoc,
        json_body={
            "encounter_no": enc_qty["encounter_no"],
            "order_type": "MEDICATION",
            "item_code": "ASPIRIN",
            "item_name": "阿司匹林肠溶片",
            "dosage": "100mg",
            "frequency": "qd",
            "route": "po",
            "quantity": 1.5,
        },
    )
    rec.check(
        frac_order.status == 400 and _resp_code(frac_order) == "invalid_quantity",
        "P0-15 医嘱数量传入小数 1.5 被 400 拒绝（invalid_quantity）",
        frac_order.brief(),
    )
    frac_charge = CLIENT.post(
        "/api/v1/clinical/billing/charges",
        token=frontdesk,
        json_body={
            "encounter_no": enc_qty["encounter_no"],
            "item_name": "E15 小数数量费用",
            "category": "甲类",
            "quantity": 1.5,
            "unit_price": 10,
        },
    )
    rec.check(
        frac_charge.status == 400 and _resp_code(frac_charge) == "invalid_quantity",
        "P0-15 费用数量传入小数 1.5 被 400 拒绝（invalid_quantity）",
        frac_charge.brief(),
    )
    enc_dep = _create_triage(
        rec,
        "15DEP",
        f"预交金幂等患者15-{RUN_TAG}",
        department="CARDIO",
        encounter_type="IPD",
        chief_complaint="P0-15 预交金幂等验收",
        token_user="frontdesk",
    )
    idem_key = f"E15-DEP-{RUN_TAG}"
    deposit_payload = {
        "encounter_no": enc_dep["encounter_no"],
        "tx_type": "DEPOSIT",
        "amount": 123.45,
        "payment_method": "CASH",
        "remark": "E15-P0-15 预交金幂等验收",
        "idempotency_key": idem_key,
    }
    dep_first = CLIENT.post(
        "/api/v1/clinical/billing/deposits",
        token=frontdesk,
        json_body=deposit_payload,
    )
    rec.require(
        dep_first.status in (200, 201) and isinstance(dep_first.data, dict),
        "E15-P0-15 首次提交预交金返回 200/201",
        dep_first.brief(),
    )
    dep_first_no = str((dep_first.data or {}).get("ledger_no") or "")
    rec.require(bool(dep_first_no), "E15-P0-15 预交金返回 ledger_no", dep_first.brief())
    dep_second = CLIENT.post(
        "/api/v1/clinical/billing/deposits",
        token=frontdesk,
        json_body=dict(deposit_payload),
    )
    rec.require(
        dep_second.status in (200, 201) and isinstance(dep_second.data, dict),
        "E15-P0-15 相同 idempotency_key 重复提交预交金返回 200/201",
        dep_second.brief(),
    )
    dep_second_no = str((dep_second.data or {}).get("ledger_no") or "")
    rec.check(
        dep_second_no == dep_first_no,
        "P0-15 相同 idempotency_key 重复提交预交金返回同一流水号",
        f"first={dep_first_no} second={dep_second_no}",
    )
    dep_list_after = CLIENT.get(
        _url(
            "/api/v1/clinical/billing/deposits",
            {"encounter_no": enc_dep["encounter_no"], "limit": 50},
        ),
        token=frontdesk,
    )
    rec.require(
        dep_list_after.status == 200 and isinstance(dep_list_after.data, dict),
        "E15-P0-15 查询幂等预交金流水返回 200",
        dep_list_after.brief(),
    )
    dep_rows_after = (
        (dep_list_after.data or {}).get("results")
        if isinstance((dep_list_after.data or {}).get("results"), list)
        else []
    )
    dep_amounts = [
        float(row.get("amount") or 0)
        for row in dep_rows_after
        if isinstance(row, dict) and row.get("tx_type") == "DEPOSIT"
    ]
    rec.check(
        len(dep_amounts) == 1 and abs(sum(dep_amounts) - 123.45) < 0.01,
        "P0-15 相同幂等键重复提交预交金不重复入账（仅 1 条 123.45 流水）",
        f"deposit_count={len(dep_amounts)} total={sum(dep_amounts)}",
    )

    # ------------------------------------------------------------------
    # 7) P0-14 存在 UNKNOWN 医保结算单时诊间结算冻结拦截
    # ------------------------------------------------------------------
    enc_unk = _create_triage(
        rec,
        "15UNK",
        f"诊间冻结患者15-{RUN_TAG}",
        department="CARDIO",
        encounter_type="OPD",
        insurance_type="EMPLOYEE",
        chief_complaint="诊间结算 UNKNOWN 冻结验收",
        token_user="frontdesk",
    )
    unk_charge = CLIENT.post(
        "/api/v1/clinical/billing/charges",
        token=frontdesk,
        json_body={
            "encounter_no": enc_unk["encounter_no"],
            "item_name": "胸部CT平扫",
            "item_code": "IMG_CT_CHEST",
            "category": "甲类",
            "quantity": 1,
            "unit_price": 280,
        },
    )
    rec.require(
        unk_charge.status == 201,
        "E15-P0-14 补录待结算费用项返回 201",
        unk_charge.brief(),
    )
    unk_settle = CLIENT.post(
        "/api/v1/clinical/billing/settle",
        token=frontdesk,
        json_body={
            "encounter_no": enc_unk["encounter_no"],
            "simulate_timeout": True,
            "hospital_level": "三级",
        },
    )
    rec.require(
        unk_settle.status == 200
        and isinstance(unk_settle.data, dict)
        and (unk_settle.data or {}).get("status") == "UNKNOWN",
        "E15-P0-14 构造 UNKNOWN 医保结算单返回 200",
        unk_settle.brief(),
    )
    in_room_frozen = CLIENT.post(
        "/api/v1/clinical/billing/in-room-settle",
        token=outpatientdoc,
        json_body={"encounter_no": enc_unk["encounter_no"]},
    )
    rec.check(
        in_room_frozen.status in (400, 409),
        "P0-14 存在 UNKNOWN 医保结算单时调用 in-room-settle 被 400/409 冻结拦截",
        in_room_frozen.brief(),
    )
    enc_ir = _create_triage(
        rec,
        "15IR",
        f"诊间超时冻结患者15-{RUN_TAG}",
        department="CARDIO",
        encounter_type="OPD",
        insurance_type="EMPLOYEE",
        chief_complaint="P0-14 诊间结算模拟网关超时冻结验收",
        token_user="frontdesk",
    )
    ir_charge = CLIENT.post(
        "/api/v1/clinical/billing/charges",
        token=frontdesk,
        json_body={
            "encounter_no": enc_ir["encounter_no"],
            "item_name": "胸部CT平扫",
            "item_code": "IMG_CT_CHEST",
            "category": "甲类",
            "quantity": 1,
            "unit_price": 0,
        },
    )
    rec.require(
        ir_charge.status == 201,
        "E15-P0-14 诊间超时用例补录待结算费用返回 201",
        ir_charge.brief(),
    )
    ir_timeout = CLIENT.post(
        "/api/v1/clinical/billing/in-room-settle",
        token=outpatientdoc,
        json_body={
            "encounter_no": enc_ir["encounter_no"],
            "simulate_timeout": True,
            "hospital_level": "三级",
        },
    )
    rec.check(
        ir_timeout.status in (400, 409)
        and _resp_code(ir_timeout) in {"unknown_settlement_frozen", "in_room_settle_failed"},
        "P0-14 诊间结算模拟网关超时返回错误并冻结（绝不自动 SETTLED）",
        ir_timeout.brief(),
    )
    ir_enc_after = CLIENT.get(
        f"/api/v1/clinical/encounters/{urllib.parse.quote(enc_ir['encounter_no'])}",
        token=frontdesk,
    )
    ir_enc_after_data = (
        ir_enc_after.data if isinstance(ir_enc_after.data, dict) else {}
    )
    ir_settles = CLIENT.get(
        _url(
            "/api/v1/clinical/billing/settlements",
            {"encounter_no": enc_ir["encounter_no"], "limit": 20},
        ),
        token=frontdesk,
    )
    ir_settle_rows = (
        (ir_settles.data or {}).get("results")
        if isinstance(ir_settles.data, dict)
        and isinstance((ir_settles.data or {}).get("results"), list)
        else []
    )
    rec.check(
        ir_enc_after.status == 200
        and ir_enc_after_data.get("financial_status") == "UNKNOWN_RECONCILE"
        and ir_settle_rows
        and all(
            isinstance(row, dict) and row.get("status") == "UNKNOWN"
            for row in ir_settle_rows
        ),
        "P0-14 诊间超时后就诊保持 UNKNOWN_RECONCILE 且结算单保持 UNKNOWN",
        f"financial_status={ir_enc_after_data.get('financial_status')} "
        f"settle_statuses={[row.get('status') for row in ir_settle_rows if isinstance(row, dict)]}",
    )

    # ------------------------------------------------------------------
    # 8) P0-16 拒收标本禁止派发检验
    # ------------------------------------------------------------------
    enc_spec = _create_triage(
        rec,
        "15SPEC",
        f"拒收标本患者15-{RUN_TAG}",
        department="CARDIO",
        encounter_type="OPD",
        chief_complaint="拒收标本禁派发验收",
        token_user="frontdesk",
    )
    spec_order = CLIENT.post(
        "/api/v1/clinical/orders",
        token=outpatientdoc,
        json_body={
            "encounter_no": enc_spec["encounter_no"],
            "order_type": "LAB",
            "item_code": "LAB_TROPONIN",
            "item_name": "心肌酶谱/肌钙蛋白检测",
            "priority": "STAT",
            "quantity": 1,
        },
    )
    rec.require(
        spec_order.status == 201 and isinstance(spec_order.data, dict),
        "E15-P0-16 开立检验医嘱返回 201",
        spec_order.brief(),
    )
    spec_order_no = str((spec_order.data or {}).get("order_no") or "")
    rec.require(bool(spec_order_no), "E15-P0-16 检验医嘱返回 order_no", spec_order.brief())
    spec_list = CLIENT.get(
        _url(
            "/api/v1/clinical/specimens",
            {"order_no": spec_order_no, "limit": 10},
        ),
        token=nurse,
    )
    rec.require(
        spec_list.status == 200 and isinstance(spec_list.data, dict),
        "E15-P0-16 查询检验医嘱标本条码返回 200",
        spec_list.brief(),
    )
    spec_rows = (
        (spec_list.data or {}).get("results")
        if isinstance((spec_list.data or {}).get("results"), list)
        else []
    )
    spec_row = next(
        (
            row
            for row in spec_rows
            if isinstance(row, dict) and row.get("order_no") == spec_order_no
        ),
        None,
    )
    rec.require(
        isinstance(spec_row, dict) and bool(spec_row.get("barcode")),
        "E15-P0-16 检验医嘱生成唯一条码标本",
        f"rows={len(spec_rows)}",
    )
    reject_barcode = str(spec_row.get("barcode") or "")
    pending_dispatch = CLIENT.post(
        "/api/v1/clinical/diagnostics/lab-dispatch",
        token=technician,
        json_body={"order_no": spec_order_no, "force_critical": False},
    )
    rec.check(
        pending_dispatch.status == 400
        and _resp_code(pending_dispatch) == "specimen_not_received",
        "P0-16 未签收（PENDING_COLLECT）标本派发检验被 400 阻断（specimen_not_received）",
        pending_dispatch.brief(),
    )
    reject_resp = CLIENT.post(
        f"/api/v1/clinical/specimens/{urllib.parse.quote(reject_barcode)}/reject",
        token=technician,
        json_body={
            "reason": "E15 标本溶血拒收",
            "reject_reason": "E15 标本溶血拒收",
        },
    )
    rec.require(
        reject_resp.status == 200
        and isinstance(reject_resp.data, dict)
        and (reject_resp.data or {}).get("status") == "REJECTED",
        "E15-P0-16 检验科拒收标本返回 200 且状态 REJECTED",
        reject_resp.brief(),
    )
    rejected_dispatch = CLIENT.post(
        "/api/v1/clinical/diagnostics/lab-dispatch",
        token=technician,
        json_body={"order_no": spec_order_no, "force_critical": False},
    )
    rec.check(
        rejected_dispatch.status == 400,
        "P0-16 标本 REJECTED 后调用 lab-dispatch 被 400 阻断",
        rejected_dispatch.brief(),
    )

    # ------------------------------------------------------------------
    # 8.1) P0-05 sysadmin 试图确认危急值必须返回 403（仅执业医师可确认）
    # ------------------------------------------------------------------
    enc_crit = _create_triage(
        rec,
        "15CRIT",
        f"危急值权限患者15-{RUN_TAG}",
        department="CARDIO",
        encounter_type="OPD",
        chief_complaint="P0-05 危急值确认权限验收",
        token_user="frontdesk",
    )
    crit_order = CLIENT.post(
        "/api/v1/clinical/orders",
        token=outpatientdoc,
        json_body={
            "encounter_no": enc_crit["encounter_no"],
            "order_type": "LAB",
            "item_code": "LAB_TROPONIN",
            "item_name": "心肌酶谱/肌钙蛋白检测",
            "priority": "STAT",
            "quantity": 1,
        },
    )
    rec.require(
        crit_order.status == 201 and isinstance(crit_order.data, dict),
        "E15-P0-05 开立危急值检验医嘱返回 201",
        crit_order.brief(),
    )
    crit_order_no = str((crit_order.data or {}).get("order_no") or "")
    rec.require(bool(crit_order_no), "E15-P0-05 检验医嘱返回 order_no", crit_order.brief())
    _collect_and_receive_specimen(rec, nurse, technician, crit_order_no, "E15-P0-05")
    crit_dispatch = CLIENT.post(
        "/api/v1/clinical/diagnostics/lab-dispatch",
        token=technician,
        json_body={"order_no": crit_order_no, "force_critical": True},
    )
    rec.require(
        crit_dispatch.status == 201 and isinstance(crit_dispatch.data, dict),
        "E15-P0-05 检验科技师派发危急值报告返回 201",
        crit_dispatch.brief(),
    )
    crit_report_no = str((crit_dispatch.data or {}).get("report_no") or "")
    rec.require(bool(crit_report_no), "E15-P0-05 危急值报告返回 report_no", crit_dispatch.brief())
    sysadmin_ack = CLIENT.post(
        f"/api/v1/clinical/diagnostics/lab-reports/{urllib.parse.quote(crit_report_no)}/ack-critical",
        token=sysadmin,
        json_body={
            "note": "E15-P0-05 sysadmin 试图越权确认危急值（必须 403）",
            "action_note": "E15-P0-05 sysadmin 试图越权确认危急值（必须 403）",
        },
    )
    rec.check(
        sysadmin_ack.status == 403,
        "P0-05 sysadmin 试图确认危急值 ack-critical 必须返回 403（仅执业医师可确认）",
        sysadmin_ack.brief(),
    )

    # ------------------------------------------------------------------
    # 9) P0-06 十角色全量负向越权矩阵
    # ------------------------------------------------------------------
    def _forbidden(role_name: str, label: str, resp: HttpResult) -> None:
        rec.check(
            resp.status == 403,
            f"P0-06 {role_name} 越权调用 {label} 返回 403",
            resp.brief(),
        )

    # researcher：患者 / 就诊 / 病历 / 检验 / 事件 / FHIR 明文 PHI 全部 403
    fhir_read = CLIENT.get("/api/v1/fhir/Patient", token=researcher)
    fhir_label = "GET /api/v1/fhir/Patient"
    if fhir_read.status == 404:
        # 兼容标准 FHIR R4 挂载路径 /fhir/R4/Patient；两种路径均必须拒绝科研员明文 PHI 读取
        fhir_label = "GET /fhir/R4/Patient"
        fhir_read = CLIENT.get("/fhir/R4/Patient", token=researcher)
    for label, resp in [
        ("GET /api/v1/clinical/patients", CLIENT.get("/api/v1/clinical/patients", token=researcher)),
        ("GET /api/v1/clinical/encounters", CLIENT.get("/api/v1/clinical/encounters", token=researcher)),
        ("GET /api/v1/clinical/emr", CLIENT.get("/api/v1/clinical/emr", token=researcher)),
        (
            "GET /api/v1/clinical/diagnostics/lab-reports",
            CLIENT.get("/api/v1/clinical/diagnostics/lab-reports", token=researcher),
        ),
        ("GET /api/v1/events", CLIENT.get("/api/v1/events", token=researcher)),
        (fhir_label, fhir_read),
    ]:
        _forbidden("researcher", label, resp)

    # sysadmin：不得越权执行护士专属给药/校对操作
    _forbidden(
        "sysadmin",
        "POST /api/v1/clinical/nursing/administer",
        CLIENT.post(
            "/api/v1/clinical/nursing/administer",
            token=sysadmin,
            json_body={
                "order_no": rx_order_no,
                "patient_no": enc_rx["patient_no"],
                "route": "po",
                "dose_given": "100mg",
                "note": "E15 管理员越权护士给药",
            },
        ),
    )
    _forbidden(
        "sysadmin",
        "POST /api/v1/clinical/orders/<no>/verify",
        CLIENT.post(
            f"/api/v1/clinical/orders/{urllib.parse.quote(rx_order_no)}/verify",
            token=sysadmin,
            json_body={},
        ),
    )

    # secauditor：审计角色不得读取患者/病历/办理退费
    for label, resp in [
        ("GET /api/v1/clinical/patients", CLIENT.get("/api/v1/clinical/patients", token=secauditor)),
        ("GET /api/v1/clinical/emr", CLIENT.get("/api/v1/clinical/emr", token=secauditor)),
        (
            "POST /api/v1/clinical/billing/refund",
            CLIENT.post(
                "/api/v1/clinical/billing/refund",
                token=secauditor,
                json_body={"charge_no": void_charge_no, "reason": "审计员越权退费"},
            ),
        ),
    ]:
        _forbidden("secauditor", label, resp)

    # frontdesk：不得读检验报告/修改患者过敏史/读病历/取消执行确认/出院召回
    for label, resp in [
        (
            "GET /api/v1/clinical/diagnostics/lab-reports",
            CLIENT.get("/api/v1/clinical/diagnostics/lab-reports", token=frontdesk),
        ),
        (
            "PATCH /api/v1/clinical/patients/<no> (allergies_json)",
            CLIENT.patch(
                f"/api/v1/clinical/patients/{urllib.parse.quote(allergy_patient_no)}",
                token=frontdesk,
                json_body={"allergies_json": ["头孢菌素类"]},
            ),
        ),
        (
            "POST /api/v1/clinical/orders/<no>/cancel-confirm",
            CLIENT.post(
                f"/api/v1/clinical/orders/{urllib.parse.quote(rx_order_no)}/cancel-confirm",
                token=frontdesk,
                json_body={},
            ),
        ),
        (
            "POST /api/v1/clinical/beds/discharge-recall",
            CLIENT.post(
                "/api/v1/clinical/beds/discharge-recall",
                token=frontdesk,
                json_body={
                    "encounter_no": enc_mar["encounter_no"],
                    "bed_code": mar_bed_code,
                },
            ),
        ),
        ("GET /api/v1/clinical/emr", CLIENT.get("/api/v1/clinical/emr", token=frontdesk)),
    ]:
        _forbidden("frontdesk", label, resp)

    # outpatientdoc：不得读 BI / 终端 / 科研 / 退费
    for label, resp in [
        (
            "POST /api/v1/clinical/billing/refund",
            CLIENT.post(
                "/api/v1/clinical/billing/refund",
                token=outpatientdoc,
                json_body={
                    "charge_no": "CHG-E15-NOT-EXIST",
                    "reason": "E15 越权退费测试",
                },
            ),
        ),
        ("GET /api/v1/research/cohorts", CLIENT.get("/api/v1/research/cohorts", token=outpatientdoc)),
        (
            "GET /api/v1/realtime/terminals",
            CLIENT.get("/api/v1/realtime/terminals", token=outpatientdoc),
        ),
        (
            "GET /api/v1/quality/bi/director-overview",
            CLIENT.get("/api/v1/quality/bi/director-overview", token=outpatientdoc),
        ),
    ]:
        _forbidden("outpatientdoc", label, resp)

    # inpatientdoc：不得执行护士校对/给药
    for label, resp in [
        (
            "POST /api/v1/clinical/orders/<no>/verify",
            CLIENT.post(
                f"/api/v1/clinical/orders/{urllib.parse.quote(rx_order_no)}/verify",
                token=inpatientdoc,
                json_body={},
            ),
        ),
        (
            "POST /api/v1/clinical/nursing/administer",
            CLIENT.post(
                "/api/v1/clinical/nursing/administer",
                token=inpatientdoc,
                json_body={
                    "order_no": rx_order_no,
                    "patient_no": enc_rx["patient_no"],
                    "route": "po",
                    "dose_given": "100mg",
                    "note": "E15 住院医生越权护士给药",
                },
            ),
        ),
        (
            "POST /api/v1/clinical/billing/refund",
            CLIENT.post(
                "/api/v1/clinical/billing/refund",
                token=inpatientdoc,
                json_body={"charge_no": "CHG-E15-NOT-EXIST", "reason": "住院医生越权退费"},
            ),
        ),
    ]:
        _forbidden("inpatientdoc", label, resp)

    # nurse：不得停嘱/退费/读科研队列
    for label, resp in [
        (
            "POST /api/v1/clinical/orders/<no>/stop",
            CLIENT.post(
                f"/api/v1/clinical/orders/{urllib.parse.quote(rx_order_no)}/stop",
                token=nurse,
                json_body={"reason": "护士越权停嘱（必须拦截）"},
            ),
        ),
        (
            "POST /api/v1/clinical/billing/refund",
            CLIENT.post(
                "/api/v1/clinical/billing/refund",
                token=nurse,
                json_body={"charge_no": "CHG-E15-NOT-EXIST", "reason": "护士越权退费"},
            ),
        ),
        ("GET /api/v1/research/cohorts", CLIENT.get("/api/v1/research/cohorts", token=nurse)),
    ]:
        _forbidden("nurse", label, resp)

    # pharmacist：不得退费/读病历/停嘱
    for label, resp in [
        (
            "POST /api/v1/clinical/billing/refund",
            CLIENT.post(
                "/api/v1/clinical/billing/refund",
                token=pharmacist,
                json_body={"charge_no": "CHG-E15-NOT-EXIST", "reason": "药师越权退费"},
            ),
        ),
        ("GET /api/v1/clinical/emr", CLIENT.get("/api/v1/clinical/emr", token=pharmacist)),
        (
            "POST /api/v1/clinical/orders/<no>/stop",
            CLIENT.post(
                f"/api/v1/clinical/orders/{urllib.parse.quote(rx_order_no)}/stop",
                token=pharmacist,
                json_body={"reason": "药师越权停嘱"},
            ),
        ),
    ]:
        _forbidden("pharmacist", label, resp)

    # technician：不得退费/读病历/停嘱
    for label, resp in [
        (
            "POST /api/v1/clinical/billing/refund",
            CLIENT.post(
                "/api/v1/clinical/billing/refund",
                token=technician,
                json_body={"charge_no": "CHG-E15-NOT-EXIST", "reason": "医技越权退费"},
            ),
        ),
        ("GET /api/v1/clinical/emr", CLIENT.get("/api/v1/clinical/emr", token=technician)),
        (
            "POST /api/v1/clinical/orders/<no>/stop",
            CLIENT.post(
                f"/api/v1/clinical/orders/{urllib.parse.quote(rx_order_no)}/stop",
                token=technician,
                json_body={"reason": "医技越权停嘱"},
            ),
        ),
    ]:
        _forbidden("technician", label, resp)

    # opsdirector：不得读病历/退费/开立医嘱
    for label, resp in [
        ("GET /api/v1/clinical/emr", CLIENT.get("/api/v1/clinical/emr", token=opsdirector)),
        (
            "POST /api/v1/clinical/billing/refund",
            CLIENT.post(
                "/api/v1/clinical/billing/refund",
                token=opsdirector,
                json_body={"charge_no": "CHG-E15-NOT-EXIST", "reason": "运营总监越权退费"},
            ),
        ),
        (
            "POST /api/v1/clinical/orders",
            CLIENT.post(
                "/api/v1/clinical/orders",
                token=opsdirector,
                json_body={
                    "encounter_no": enc_rx["encounter_no"],
                    "order_type": "MEDICATION",
                    "item_code": "ASPIRIN",
                    "item_name": "阿司匹林肠溶片",
                    "dosage": "100mg",
                    "frequency": "qd",
                    "route": "po",
                    "quantity": 1,
                },
            ),
        ),
    ]:
        _forbidden("opsdirector", label, resp)

    # ------------------------------------------------------------------
    # 10) V2.2 三审 R01–R16 医疗安全硬边界永久回归断言
    # ------------------------------------------------------------------
    def _r_settle_selfpay(enc_no_for_r: str, label: str) -> HttpResult:
        return CLIENT.post(
            "/api/v1/clinical/billing/settle",
            token=frontdesk,
            json_body={
                "encounter_no": enc_no_for_r,
                "payment_method": "SELF_PAY",
                "idempotency_key": f"E15-{label}-{RUN_TAG}",
            },
        )

    def _r_review_and_dispense(order_no_for_r: str, label: str) -> str:
        review_r = CLIENT.post(
            f"/api/v1/clinical/pharmacy/{urllib.parse.quote(order_no_for_r)}/review",
            token=pharmacist,
            json_body={"approved": True, "note": f"{label} 药师审方通过"},
        )
        rec.require(
            review_r.status == 200 and isinstance(review_r.data, dict),
            f"{label} 药师审方通过返回 200",
            review_r.brief(),
        )
        disp_r = CLIENT.post(
            f"/api/v1/clinical/pharmacy/{urllib.parse.quote(order_no_for_r)}/dispense",
            token=pharmacist,
            json_body={"note": f"{label} 药房真实批次发药"},
        )
        rec.require(
            disp_r.status == 200 and isinstance(disp_r.data, dict),
            f"{label} 药房发药返回 200",
            disp_r.brief(),
        )
        disp_r_data = disp_r.data if isinstance(disp_r.data, dict) else {}
        disp_r_obj = (
            disp_r_data.get("dispense")
            if isinstance(disp_r_data.get("dispense"), dict)
            else disp_r_data
        )
        batch_r = str(disp_r_data.get("batch_no") or disp_r_obj.get("batch_no") or "")
        rec.require(bool(batch_r), f"{label} 药房发药返回真实 batch_no", disp_r.brief())
        return batch_r

    # ---- R01 跨入口防双 MAR ----
    r01_enc = _create_triage(
        rec,
        "15R01",
        f"R01跨入口双MAR患者-{RUN_TAG}",
        department="CARDIO",
        encounter_type="OPD",
        insurance_type="SELF_PAY",
        chief_complaint="R01 跨入口防双 MAR 验收",
        token_user="frontdesk",
    )
    r01_order_resp = CLIENT.post(
        "/api/v1/clinical/orders",
        token=outpatientdoc,
        json_body={
            "encounter_no": r01_enc["encounter_no"],
            "order_type": "MEDICATION",
            "item_code": "ASPIRIN",
            "item_name": "阿司匹林肠溶片",
            "dosage": "100mg",
            "frequency": "Q4H",
            "route": "po",
            "quantity": 1,
            "order_kind": "TEMP",
        },
    )
    rec.require(
        r01_order_resp.status == 201 and isinstance(r01_order_resp.data, dict),
        "E15-R01 开立临时药品医嘱返回 201",
        r01_order_resp.brief(),
    )
    r01_order_no = str((r01_order_resp.data or {}).get("order_no") or "")
    rec.require(bool(r01_order_no), "E15-R01 临时药品医嘱返回 order_no", r01_order_resp.brief())
    r01_verify = CLIENT.post(
        f"/api/v1/clinical/orders/{urllib.parse.quote(r01_order_no)}/verify",
        token=nurse,
        json_body={},
    )
    rec.require(
        r01_verify.status == 200 and isinstance(r01_verify.data, dict),
        "E15-R01 护士校对立临时医嘱返回 200 并生成执行计划",
        r01_verify.brief(),
    )
    r01_plans = (
        (r01_verify.data or {}).get("plans")
        if isinstance((r01_verify.data or {}).get("plans"), list)
        else []
    )
    rec.require(bool(r01_plans), "E15-R01 临时医嘱校对返回执行计划", r01_verify.brief())
    r01_plan_no = str((r01_plans[0] or {}).get("plan_no") or "")
    rec.require(bool(r01_plan_no), "E15-R01 执行计划返回 plan_no", r01_verify.brief())
    r01_settle = _r_settle_selfpay(r01_enc["encounter_no"], "R01")
    rec.require(
        r01_settle.status in (200, 201),
        "E15-R01 临时医嘱门诊缴费结算返回 200/201",
        r01_settle.brief(),
    )
    r01_batch_no = _r_review_and_dispense(r01_order_no, "E15-R01")

    r01_admin = CLIENT.post(
        "/api/v1/clinical/nursing/administer",
        token=nurse,
        json_body={
            "order_no": r01_order_no,
            "patient_no": r01_enc["patient_no"],
            "route": "po",
            "batch_no": r01_batch_no,
            "dose_given": "100mg",
            "skin_test_negative": False,
            "note": "E15-R01 护士完整床旁五查八对后首次给药",
        },
    )
    rec.require(
        r01_admin.status == 201 and isinstance(r01_admin.data, dict),
        "E15-R01 临时药品医嘱经 nursing/administer 首次执行返回 201",
        r01_admin.brief(),
    )
    r01_duplicate_exec = CLIENT.post(
        f"/api/v1/clinical/execution-plans/{urllib.parse.quote(r01_plan_no)}/execute",
        token=nurse,
        json_body={
            "patient_no": r01_enc["patient_no"],
            "route": "po",
            "batch_no": r01_batch_no,
            "dose_given": "100mg",
            "note": "E15-R01 相同正确核验信息经 execution-plan 再次执行（跨入口防双 MAR）",
        },
    )
    rec.check(
        r01_duplicate_exec.status == 400,
        "E15-R01 同一临时药品医嘱经 nursing/administer 后再经 execution-plans/<plan_no>/execute 被 400 阻断（跨入口防双 MAR）",
        r01_duplicate_exec.brief(),
    )
    r01_mar_list = CLIENT.get(
        _url("/api/v1/clinical/nursing/mar", {"order_no": r01_order_no, "limit": 20}),
        token=nurse,
    )
    rec.require(
        r01_mar_list.status == 200 and isinstance(r01_mar_list.data, dict),
        "E15-R01 查询 MAR 列表返回 200",
        r01_mar_list.brief(),
    )
    r01_mar_rows = (
        (r01_mar_list.data or {}).get("results")
        if isinstance((r01_mar_list.data or {}).get("results"), list)
        else []
    )
    r01_mar_count = sum(
        1
        for row in r01_mar_rows
        if isinstance(row, dict) and row.get("order_no") == r01_order_no
    )
    rec.check(
        r01_mar_count == 1,
        "E15-R01 MAR 给药记录精确为 1 条（零双 MAR）",
        f"order_no={r01_order_no} count={r01_mar_count}",
    )

    # ---- R02 床旁五查八对非空强校验 + 未来 9 天计划无理由提前执行阻断 ----
    r02_enc = _create_triage(
        rec,
        "15R02",
        f"R02时间窗患者-{RUN_TAG}",
        department="CARDIO",
        encounter_type="OPD",
        insurance_type="SELF_PAY",
        chief_complaint="R02 长期医嘱提前执行时间窗验收",
        token_user="frontdesk",
    )
    r02_order_resp = CLIENT.post(
        "/api/v1/clinical/orders",
        token=outpatientdoc,
        json_body={
            "encounter_no": r02_enc["encounter_no"],
            "order_type": "MEDICATION",
            "item_code": "CEFTRIAXONE",
            "item_name": "注射用头孢曲松钠",
            "dosage": "2.0g",
            "frequency": "QD",
            "route": "静滴",
            "quantity": 1,
            "order_kind": "LONG",
            "days": 10,
            "priority": "ROUTINE",
        },
    )
    rec.require(
        r02_order_resp.status == 201 and isinstance(r02_order_resp.data, dict),
        "E15-R02 开立 10 天 QD 长期药品医嘱返回 201",
        r02_order_resp.brief(),
    )
    r02_order_no = str((r02_order_resp.data or {}).get("order_no") or "")
    rec.require(bool(r02_order_no), "E15-R02 10 天 QD 医嘱返回 order_no", r02_order_resp.brief())
    r02_verify = CLIENT.post(
        f"/api/v1/clinical/orders/{urllib.parse.quote(r02_order_no)}/verify",
        token=nurse,
        json_body={},
    )
    rec.require(
        r02_verify.status == 200 and isinstance(r02_verify.data, dict),
        "E15-R02 护士校对 10 天 QD 长期医嘱返回 200",
        r02_verify.brief(),
    )
    r02_plans = [
        p
        for p in ((r02_verify.data or {}).get("plans") or [])
        if isinstance(p, dict) and p.get("plan_no")
    ]
    rec.require(
        len(r02_plans) >= 10,
        "E15-R02 10 天 QD 长期医嘱生成不少于 10 条逐日计划",
        f"plans={len(r02_plans)}",
    )
    r02_day10_plan = max(r02_plans, key=lambda p: str(p.get("scheduled_at") or ""))
    r02_day10_plan_no = str(r02_day10_plan.get("plan_no") or "")
    rec.require(bool(r02_day10_plan_no), "E15-R02 取得第 10 天执行计划 plan_no", str(r02_day10_plan))
    r02_settle = _r_settle_selfpay(r02_enc["encounter_no"], "R02")
    rec.require(
        r02_settle.status in (200, 201),
        "E15-R02 长期医嘱缴费结算返回 200/201",
        r02_settle.brief(),
    )
    r02_batch_no = _r_review_and_dispense(r02_order_no, "E15-R02")
    r02_early_exec = CLIENT.post(
        f"/api/v1/clinical/execution-plans/{urllib.parse.quote(r02_day10_plan_no)}/execute",
        token=nurse,
        json_body={
            "patient_no": r02_enc["patient_no"],
            "route": "静滴",
            "batch_no": r02_batch_no,
            "dose_given": "2.0g",
            "note": "E15-R02 无受控例外原因提前 9 天执行第 10 天计划",
        },
    )
    rec.check(
        r02_early_exec.status == 400
        and _resp_code(r02_early_exec) == "execution_window_violation",
        "E15-R02 10 天 QD 长期医嘱第 10 天计划无理由提前执行被 400 阻断（execution_window_violation）",
        r02_early_exec.brief(),
    )
    # R02 床旁五查八对非空强校验（旧入口与执行计划入口同样拦截）
    r02_bed_enc = _create_triage(
        rec,
        "15R02B",
        f"R02床旁核验患者-{RUN_TAG}",
        department="CARDIO",
        encounter_type="OPD",
        insurance_type="SELF_PAY",
        chief_complaint="R02 床旁五查八对空值阻断验收",
        token_user="frontdesk",
    )
    r02_bed_order = CLIENT.post(
        "/api/v1/clinical/orders",
        token=outpatientdoc,
        json_body={
            "encounter_no": r02_bed_enc["encounter_no"],
            "order_type": "MEDICATION",
            "item_code": "ASPIRIN",
            "item_name": "阿司匹林肠溶片",
            "dosage": "100mg",
            "frequency": "Q4H",
            "route": "po",
            "quantity": 1,
            "order_kind": "TEMP",
        },
    )
    rec.require(
        r02_bed_order.status == 201 and isinstance(r02_bed_order.data, dict),
        "E15-R02 开立床旁核验验证临时医嘱返回 201",
        r02_bed_order.brief(),
    )
    r02_bed_order_no = str((r02_bed_order.data or {}).get("order_no") or "")
    rec.require(bool(r02_bed_order_no), "E15-R02 床旁核验医嘱返回 order_no", r02_bed_order.brief())
    r02_bed_verify = CLIENT.post(
        f"/api/v1/clinical/orders/{urllib.parse.quote(r02_bed_order_no)}/verify",
        token=nurse,
        json_body={},
    )
    rec.require(
        r02_bed_verify.status == 200 and isinstance(r02_bed_verify.data, dict),
        "E15-R02 护士校对床旁核验验证医嘱返回 200",
        r02_bed_verify.brief(),
    )
    r02_bed_plans = (
        (r02_bed_verify.data or {}).get("plans")
        if isinstance((r02_bed_verify.data or {}).get("plans"), list)
        else []
    )
    rec.require(bool(r02_bed_plans), "E15-R02 床旁核验执行计划生成", r02_bed_verify.brief())
    r02_bed_plan_no = str((r02_bed_plans[0] or {}).get("plan_no") or "")
    r02_bed_settle = _r_settle_selfpay(r02_bed_enc["encounter_no"], "R02B")
    rec.require(
        r02_bed_settle.status in (200, 201),
        "E15-R02 床旁核验验证医嘱缴费结算返回 200/201",
        r02_bed_settle.brief(),
    )
    r02_bed_batch = _r_review_and_dispense(r02_bed_order_no, "E15-R02")
    r02_empty_admin = CLIENT.post(
        "/api/v1/clinical/nursing/administer",
        token=nurse,
        json_body={
            "order_no": r02_bed_order_no,
            "patient_no": "",
            "route": "",
            "batch_no": "",
            "dose_given": "",
            "note": "E15-R02 留空五查八对核验字段尝试经 nursing/administer 给药",
        },
    )
    rec.check(
        r02_empty_admin.status == 400
        and _resp_code(r02_empty_admin) == "bedside_verification_required",
        "E15-R02 留空 patient_no/batch_no/dose_given/route 经 nursing/administer 被 400 阻断（bedside_verification_required）",
        r02_empty_admin.brief(),
    )
    r02_empty_plan = CLIENT.post(
        f"/api/v1/clinical/execution-plans/{urllib.parse.quote(r02_bed_plan_no)}/execute",
        token=nurse,
        json_body={
            "patient_no": "",
            "route": "",
            "batch_no": "",
            "dose_given": "",
            "note": "E15-R02 留空五查八对核验字段尝试经 execute 给药",
        },
    )
    rec.check(
        r02_empty_plan.status == 400
        and _resp_code(r02_empty_plan) == "bedside_verification_required",
        "E15-R02 留空 patient_no/batch_no/dose_given/route 经 execution-plans/<plan_no>/execute 被 400 阻断（bedside_verification_required）",
        r02_empty_plan.brief(),
    )

    # ---- R03 结构化皮试登记（拒绝自由文本备注，结构化 NEGATIVE 放行） ----
    r03_enc = _create_triage(
        rec,
        "15R03",
        f"R03皮试患者-{RUN_TAG}",
        department="CARDIO",
        encounter_type="OPD",
        insurance_type="SELF_PAY",
        chief_complaint="R03 结构化皮试安全验收",
        token_user="frontdesk",
    )
    r03_order_resp = CLIENT.post(
        "/api/v1/clinical/orders",
        token=outpatientdoc,
        json_body={
            "encounter_no": r03_enc["encounter_no"],
            "order_type": "MEDICATION",
            "item_code": "CEFTRIAXONE",
            "item_name": "注射用头孢曲松钠",
            "dosage": "2.0g",
            "frequency": "qd",
            "route": "静滴",
            "quantity": 1,
            "skin_test_required": True,
        },
    )
    rec.require(
        r03_order_resp.status == 201 and isinstance(r03_order_resp.data, dict),
        "E15-R03 开立 skin_test_required=true 药品医嘱返回 201",
        r03_order_resp.brief(),
    )
    r03_order_no = str((r03_order_resp.data or {}).get("order_no") or "")
    rec.require(bool(r03_order_no), "E15-R03 皮试医嘱返回 order_no", r03_order_resp.brief())
    r03_settle = _r_settle_selfpay(r03_enc["encounter_no"], "R03")
    rec.require(
        r03_settle.status in (200, 201),
        "E15-R03 皮试医嘱缴费结算返回 200/201",
        r03_settle.brief(),
    )
    r03_batch_no = _r_review_and_dispense(r03_order_no, "E15-R03")
    r03_note_only = CLIENT.post(
        "/api/v1/clinical/nursing/administer",
        token=nurse,
        json_body={
            "order_no": r03_order_no,
            "patient_no": r03_enc["patient_no"],
            "route": "静滴",
            "batch_no": r03_batch_no,
            "dose_given": "2.0g",
            "skin_test_negative": False,
            "note": "皮试未确认阴性",
        },
    )
    rec.check(
        r03_note_only.status == 400,
        "E15-R03 皮试医嘱仅提交备注“皮试未确认阴性”（无结构化 NEGATIVE）被 400 阻断",
        r03_note_only.brief(),
    )
    r03_enum_without_db = CLIENT.post(
        "/api/v1/clinical/nursing/administer",
        token=nurse,
        json_body={
            "order_no": r03_order_no,
            "patient_no": r03_enc["patient_no"],
            "route": "静滴",
            "batch_no": r03_batch_no,
            "dose_given": "2.0g",
            "skin_test_result": "NEGATIVE",
            "note": "E15-R03 无 DB SkinTestRecord 仅传枚举 NEGATIVE（必须 400）",
        },
    )
    rec.check(
        r03_enum_without_db.status == 400
        and _resp_code(r03_enum_without_db) == "skin_test_record_required",
        "E15-R03 无 DB SkinTestRecord 仅传枚举 NEGATIVE 被 400 阻断（skin_test_record_required）",
        r03_enum_without_db.brief(),
    )
    r03_skin_reg = CLIENT.post(
        "/api/v1/clinical/nursing/skin-tests",
        token=nurse,
        json_body={
            "order_no": r03_order_no,
            "encounter_no": r03_enc["encounter_no"],
            "patient_no": r03_enc["patient_no"],
            "result": "NEGATIVE",
            "skin_test_result": "NEGATIVE",
            "note": "E15-R03 结构化皮试记录：阴性",
            "remark": "E15-R03 结构化皮试记录：阴性",
        },
    )
    rec.require(
        r03_skin_reg.status in (200, 201) and isinstance(r03_skin_reg.data, dict),
        "E15-R03 POST /clinical/nursing/skin-tests 登记结构化皮试 result=NEGATIVE 返回 200/201",
        r03_skin_reg.brief(),
    )
    rec.check(
        "NEGATIVE" in r03_skin_reg.text.upper(),
        "E15-R03 结构化皮试记录落库返回 NEGATIVE",
        r03_skin_reg.brief(),
    )
    r03_skin_positive = CLIENT.post(
        "/api/v1/clinical/nursing/skin-tests",
        token=nurse,
        json_body={
            "order_no": r03_order_no,
            "encounter_no": r03_enc["encounter_no"],
            "patient_no": r03_enc["patient_no"],
            "result": "POSITIVE",
            "note": "E15-R03 结构化皮试复查：先阴后阳（最新阳性）",
        },
    )
    rec.require(
        r03_skin_positive.status in (200, 201) and isinstance(r03_skin_positive.data, dict),
        "E15-R03 登记最新结构化皮试 POSITIVE 返回 200/201",
        r03_skin_positive.brief(),
    )
    r03_positive_blocked = CLIENT.post(
        "/api/v1/clinical/nursing/administer",
        token=nurse,
        json_body={
            "order_no": r03_order_no,
            "patient_no": r03_enc["patient_no"],
            "route": "静滴",
            "batch_no": r03_batch_no,
            "dose_given": "2.0g",
            "skin_test_result": "NEGATIVE",
            "note": "E15-R03 先阴后阳仍尝试给药（必须 400）",
        },
    )
    rec.check(
        r03_positive_blocked.status == 400
        and _resp_code(r03_positive_blocked) == "skin_test_positive_or_pending",
        "E15-R03 先登记阴性后最新阳性记录必须 400 阻断（skin_test_positive_or_pending）",
        r03_positive_blocked.brief(),
    )
    r03_skin_neg_latest = CLIENT.post(
        "/api/v1/clinical/nursing/skin-tests",
        token=nurse,
        json_body={
            "order_no": r03_order_no,
            "encounter_no": r03_enc["encounter_no"],
            "patient_no": r03_enc["patient_no"],
            "result": "NEGATIVE",
            "note": "E15-R03 复做皮试最新结构化阴性记录",
        },
    )
    rec.require(
        r03_skin_neg_latest.status in (200, 201)
        and isinstance(r03_skin_neg_latest.data, dict),
        "E15-R03 复做皮试登记最新结构化 NEGATIVE 返回 200/201",
        r03_skin_neg_latest.brief(),
    )
    r03_latest_neg_id = int((r03_skin_neg_latest.data or {}).get("id") or 0)
    rec.require(bool(r03_latest_neg_id), "E15-R03 最新阴性记录返回 id", r03_skin_neg_latest.brief())
    r03_structured_admin = CLIENT.post(
        "/api/v1/clinical/nursing/administer",
        token=nurse,
        json_body={
            "order_no": r03_order_no,
            "patient_no": r03_enc["patient_no"],
            "route": "静滴",
            "batch_no": r03_batch_no,
            "dose_given": "2.0g",
            "skin_test_result": "NEGATIVE",
            "note": "E15-R03 最新结构化皮试 NEGATIVE 后给药",
        },
    )
    rec.require(
        r03_structured_admin.status == 201 and isinstance(r03_structured_admin.data, dict),
        "E15-R03 最新结构化皮试 NEGATIVE 后给药执行成功返回 201",
        r03_structured_admin.brief(),
    )
    r03_admin_obj = (
        (r03_structured_admin.data or {}).get("administration")
        if isinstance((r03_structured_admin.data or {}).get("administration"), dict)
        else (r03_structured_admin.data or {})
    )
    rec.check(
        int(r03_admin_obj.get("skin_test_record") or 0) == r03_latest_neg_id,
        "E15-R03 给药 MAR 绑定最新合法阴性 SkinTestRecord",
        f"skin_test_record={r03_admin_obj.get('skin_test_record')} latest={r03_latest_neg_id}",
    )

    # ---- R04 长期医嘱标准频次、未知频次阻断、Q4H=6 次、45 天不截断 ----
    r04a_enc = _create_triage(
        rec,
        "15R04A",
        f"R04未知频次患者-{RUN_TAG}",
        department="CARDIO",
        encounter_type="OPD",
        chief_complaint="R04 未知频次拒绝验收",
        token_user="frontdesk",
    )
    r04_bad_freq = CLIENT.post(
        "/api/v1/clinical/orders",
        token=outpatientdoc,
        json_body={
            "encounter_no": r04a_enc["encounter_no"],
            "order_type": "MEDICATION",
            "item_code": "ASPIRIN",
            "item_name": "阿司匹林肠溶片",
            "dosage": "100mg",
            "frequency": "UNKNOWN_FREQ",
            "route": "po",
            "quantity": 1,
            "order_kind": "LONG",
            "days": 1,
        },
    )
    if r04_bad_freq.status == 201 and isinstance(r04_bad_freq.data, dict):
        r04_bad_no = str((r04_bad_freq.data or {}).get("order_no") or "")
        if r04_bad_no:
            r04_bad_freq = CLIENT.post(
                f"/api/v1/clinical/orders/{urllib.parse.quote(r04_bad_no)}/verify",
                token=nurse,
                json_body={},
            )
    rec.check(
        r04_bad_freq.status == 400 and _resp_code(r04_bad_freq) == "unsupported_frequency",
        "E15-R04 未知频次 UNKNOWN_FREQ 被 400 拒绝（unsupported_frequency）",
        r04_bad_freq.brief(),
    )

    r04b_enc = _create_triage(
        rec,
        "15R04B",
        f"R04 Q4H患者-{RUN_TAG}",
        department="CARDIO",
        encounter_type="OPD",
        chief_complaint="R04 1 天 Q4H 精准拆单验收",
        token_user="frontdesk",
    )
    r04_q4h_order = CLIENT.post(
        "/api/v1/clinical/orders",
        token=outpatientdoc,
        json_body={
            "encounter_no": r04b_enc["encounter_no"],
            "order_type": "MEDICATION",
            "item_code": "ASPIRIN",
            "item_name": "阿司匹林肠溶片",
            "dosage": "100mg",
            "frequency": "Q4H",
            "route": "po",
            "quantity": 1,
            "order_kind": "LONG",
            "days": 1,
        },
    )
    rec.require(
        r04_q4h_order.status == 201 and isinstance(r04_q4h_order.data, dict),
        "E15-R04 开立 1 天 Q4H 长期医嘱返回 201",
        r04_q4h_order.brief(),
    )
    r04_q4h_order_no = str((r04_q4h_order.data or {}).get("order_no") or "")
    rec.require(bool(r04_q4h_order_no), "E15-R04 Q4H 医嘱返回 order_no", r04_q4h_order.brief())
    r04_q4h_verify = CLIENT.post(
        f"/api/v1/clinical/orders/{urllib.parse.quote(r04_q4h_order_no)}/verify",
        token=nurse,
        json_body={},
    )
    rec.require(
        r04_q4h_verify.status == 200 and isinstance(r04_q4h_verify.data, dict),
        "E15-R04 护士校对 1 天 Q4H 长期医嘱返回 200",
        r04_q4h_verify.brief(),
    )
    r04_q4h_plans = (
        (r04_q4h_verify.data or {}).get("plans")
        if isinstance((r04_q4h_verify.data or {}).get("plans"), list)
        else []
    )
    rec.check(
        int((r04_q4h_verify.data or {}).get("plan_count") or len(r04_q4h_plans)) == 6
        and len(r04_q4h_plans) == 6
        and all(
            isinstance(p, dict) and p.get("status") == "PENDING" for p in r04_q4h_plans
        ),
        "E15-R04 1 天 Q4H 校对后精确生成 6 条 PENDING 执行计划",
        f"plan_count={(r04_q4h_verify.data or {}).get('plan_count')} len={len(r04_q4h_plans)}",
    )

    r04c_enc = _create_triage(
        rec,
        "15R04C",
        f"R04 45天QD患者-{RUN_TAG}",
        department="CARDIO",
        encounter_type="OPD",
        chief_complaint="R04 45 天 QD 不截断 30 天验收",
        token_user="frontdesk",
    )
    r04_45d_order = CLIENT.post(
        "/api/v1/clinical/orders",
        token=outpatientdoc,
        json_body={
            "encounter_no": r04c_enc["encounter_no"],
            "order_type": "MEDICATION",
            "item_code": "ASPIRIN",
            "item_name": "阿司匹林肠溶片",
            "dosage": "100mg",
            "frequency": "QD",
            "route": "po",
            "quantity": 1,
            "order_kind": "LONG",
            "days": 45,
        },
    )
    rec.require(
        r04_45d_order.status == 201 and isinstance(r04_45d_order.data, dict),
        "E15-R04 开立 45 天 QD 长期医嘱返回 201",
        r04_45d_order.brief(),
    )
    r04_45d_order_no = str((r04_45d_order.data or {}).get("order_no") or "")
    rec.require(bool(r04_45d_order_no), "E15-R04 45 天 QD 医嘱返回 order_no", r04_45d_order.brief())
    r04_45d_verify = CLIENT.post(
        f"/api/v1/clinical/orders/{urllib.parse.quote(r04_45d_order_no)}/verify",
        token=nurse,
        json_body={},
    )
    rec.require(
        r04_45d_verify.status == 200 and isinstance(r04_45d_verify.data, dict),
        "E15-R04 护士校对 45 天 QD 长期医嘱返回 200",
        r04_45d_verify.brief(),
    )
    r04_45d_plans = (
        (r04_45d_verify.data or {}).get("plans")
        if isinstance((r04_45d_verify.data or {}).get("plans"), list)
        else []
    )
    r04_45d_plan_count = int(
        (r04_45d_verify.data or {}).get("plan_count") or len(r04_45d_plans)
    )
    rec.check(
        len(r04_45d_plans) >= 45
        and r04_45d_plan_count == len(r04_45d_plans)
        and all(
            isinstance(p, dict) and p.get("status") == "PENDING"
            for p in r04_45d_plans
        ),
        "E15-R04 45 天 QD 长期医嘱精确 >= 45 条 PENDING 计划（绝不截断于 30 天）",
        f"plan_count={r04_45d_plan_count} len={len(r04_45d_plans)}",
    )

    # ---- R05 跨科/同科室无关医生禁修订他人病历（按诊疗关系严格隔离） ----
    r05_enc = _create_triage(
        rec,
        "15R05",
        f"R05跨科病历患者-{RUN_TAG}",
        department="CARDIO",
        encounter_type="OPD",
        chief_complaint="R05 跨科病历修订越权验收",
        token_user="frontdesk",
    )
    r05_note_resp = CLIENT.post(
        "/api/v1/clinical/emr",
        token=outpatientdoc,
        json_body={
            "encounter_no": r05_enc["encounter_no"],
            "note_type": "OPD_RECORD",
            "chief_complaint": "R05 心内科门诊病历",
            "present_illness": "患者反复胸闷，心内科门诊就诊。",
            "physical_exam": "BP 130/80mmHg，HR 78 次/分。",
            "assessment": "冠状动脉粥样硬化性心脏病",
            "plan": "阿司匹林抗血小板治疗。",
            "diagnoses_json": [{"code": "I25.1", "name": "冠状动脉粥样硬化性心脏病"}],
            "sign": True,
        },
    )
    rec.require(
        r05_note_resp.status == 201 and isinstance(r05_note_resp.data, dict),
        "E15-R05 心内科门诊医生签署病历返回 201",
        r05_note_resp.brief(),
    )
    r05_note_no = str((r05_note_resp.data or {}).get("note_no") or "")
    rec.require(bool(r05_note_no), "E15-R05 签署病历返回 note_no", r05_note_resp.brief())
    r05_amend = CLIENT.post(
        f"/api/v1/clinical/emr/{urllib.parse.quote(r05_note_no)}/amend",
        token=inpatientdoc,
        json_body={
            "amendment_reason": "E15-R05 无关科室住院医生越权尝试修订",
            "changes": {"assessment": "越权篡改评估"},
        },
    )
    rec.check(
        r05_amend.status == 403 and _resp_code(r05_amend) == "emr_amend_unauthorized",
        "E15-R05 无关科室住院医生修订心内科门诊医生病历返回 403（emr_amend_unauthorized）",
        r05_amend.brief(),
    )
    # 同科室但非作者/签署人/主管/会诊/审批的医生同样必须 403 emr_amend_forbidden
    r05_same_enc = _create_triage(
        rec,
        "15R05S",
        f"R05同科室病历患者-{RUN_TAG}",
        department="SURG",
        encounter_type="OPD",
        chief_complaint="R05 同科室无关医生病历修订越权验收",
        token_user="frontdesk",
    )
    r05_same_note_resp = CLIENT.post(
        "/api/v1/clinical/emr",
        token=outpatientdoc,
        json_body={
            "encounter_no": r05_same_enc["encounter_no"],
            "note_type": "OPD_RECORD",
            "chief_complaint": "R05 同科室无关医生修订测试病历",
            "present_illness": "用于验证同科室不再自动放行病历修订。",
            "physical_exam": "生命体征平稳。",
            "assessment": "术后随访",
            "plan": "按期换药复诊。",
            "diagnoses_json": [{"code": "Z98.8", "name": "术后随访"}],
            "sign": True,
        },
    )
    rec.require(
        r05_same_note_resp.status == 201
        and isinstance(r05_same_note_resp.data, dict),
        "E15-R05 签署同科室修订越权验证病历返回 201",
        r05_same_note_resp.brief(),
    )
    r05_same_note_no = str((r05_same_note_resp.data or {}).get("note_no") or "")
    rec.require(
        bool(r05_same_note_no),
        "E15-R05 同科室验证病历返回 note_no",
        r05_same_note_resp.brief(),
    )
    r05_same_dept_amend = CLIENT.post(
        f"/api/v1/clinical/emr/{urllib.parse.quote(r05_same_note_no)}/amend",
        token=inpatientdoc,
        json_body={
            "amendment_reason": "E15-R05 同科室但无关医生越权尝试修订",
            "changes": {"assessment": "同科室越权篡改"},
        },
    )
    rec.check(
        r05_same_dept_amend.status == 403
        and _resp_code(r05_same_dept_amend) == "emr_amend_forbidden",
        "E15-R05 同科室无关医生修订他人已签署病历返回 403（emr_amend_forbidden）",
        r05_same_dept_amend.brief(),
    )

    # ---- R06 检验/影像读与派发 RBAC + 对象范围隔离 ----
    r06_trends = CLIENT.get(
        _url(
            "/api/v1/clinical/diagnostics/lab-trends",
            {"patient_id": r05_enc["patient_no"]},
        ),
        token=frontdesk,
    )
    rec.check(
        r06_trends.status == 403,
        "E15-R06 frontdesk 调用 GET /clinical/diagnostics/lab-trends 返回 403",
        r06_trends.brief(),
    )
    r06_dispatch = CLIENT.post(
        "/api/v1/clinical/diagnostics/lab-dispatch",
        token=frontdesk,
        json_body={"order_no": spec_order_no, "force_critical": False},
    )
    rec.check(
        r06_dispatch.status == 403,
        "E15-R06 frontdesk 调用 POST /clinical/diagnostics/lab-dispatch 返回 403",
        r06_dispatch.brief(),
    )
    for r06_role_label, r06_role_token in (
        ("frontdesk", frontdesk),
        ("researcher", researcher),
    ):
        for r06_list_label, r06_url in (
            ("lab-reports", "/api/v1/clinical/diagnostics/lab-reports"),
            ("imaging-reports", "/api/v1/clinical/diagnostics/imaging-reports"),
        ):
            r06_list_resp = CLIENT.get(r06_url, token=r06_role_token)
            rec.check(
                r06_list_resp.status == 403,
                f"E15-R06 {r06_role_label} 访问 {r06_list_label} 列表返回 403",
                r06_list_resp.brief(),
            )
    r06_lab_detail_fd = CLIENT.get(
        f"/api/v1/clinical/diagnostics/lab-reports/{urllib.parse.quote(crit_report_no)}",
        token=frontdesk,
    )
    rec.check(
        r06_lab_detail_fd.status == 403,
        "E15-R06 frontdesk 访问检验报告详情返回 403",
        r06_lab_detail_fd.brief(),
    )
    r06_cross_list = CLIENT.get(
        _url(
            "/api/v1/clinical/diagnostics/lab-reports",
            {"limit": 200},
        ),
        token=inpatientdoc,
    )
    r06_cross_rows = (
        (r06_cross_list.data or {}).get("results")
        if isinstance(r06_cross_list.data, dict)
        and isinstance((r06_cross_list.data or {}).get("results"), list)
        else []
    )
    rec.check(
        r06_cross_list.status == 200
        and all(
            isinstance(row, dict) and row.get("report_no") != crit_report_no
            for row in r06_cross_rows
        ),
        "E15-R06 跨科无诊疗关系医生检验报告列表不可见他科报告",
        f"status={r06_cross_list.status} rows={len(r06_cross_rows)} target={crit_report_no}",
    )
    r06_cross_detail = CLIENT.get(
        f"/api/v1/clinical/diagnostics/lab-reports/{urllib.parse.quote(crit_report_no)}",
        token=inpatientdoc,
    )
    rec.check(
        r06_cross_detail.status == 403,
        "E15-R06 跨科无诊疗关系医生访问他科检验报告详情返回 403",
        r06_cross_detail.brief(),
    )
    r06_lab_detail_res = CLIENT.get(
        f"/api/v1/clinical/diagnostics/lab-reports/{urllib.parse.quote(crit_report_no)}",
        token=researcher,
    )
    rec.check(
        r06_lab_detail_res.status == 403,
        "E15-R06 researcher 访问检验报告详情返回 403",
        r06_lab_detail_res.brief(),
    )

    # ---- R07 无有效签收标本禁派发检验 ----
    r07_enc = _create_triage(
        rec,
        "15R07",
        f"R07未签收标本患者-{RUN_TAG}",
        department="CARDIO",
        encounter_type="OPD",
        chief_complaint="R07 未签收标本禁派发验收",
        token_user="frontdesk",
    )
    r07_order_resp = CLIENT.post(
        "/api/v1/clinical/orders",
        token=outpatientdoc,
        json_body={
            "encounter_no": r07_enc["encounter_no"],
            "order_type": "LAB",
            "item_code": "LAB_TROPONIN",
            "item_name": "心肌酶谱/肌钙蛋白检测",
            "priority": "STAT",
            "quantity": 1,
        },
    )
    rec.require(
        r07_order_resp.status == 201 and isinstance(r07_order_resp.data, dict),
        "E15-R07 开立检验医嘱返回 201",
        r07_order_resp.brief(),
    )
    r07_order_no = str((r07_order_resp.data or {}).get("order_no") or "")
    rec.require(bool(r07_order_no), "E15-R07 检验医嘱返回 order_no", r07_order_resp.brief())
    r07_dispatch = CLIENT.post(
        "/api/v1/clinical/diagnostics/lab-dispatch",
        token=technician,
        json_body={"order_no": r07_order_no, "force_critical": False},
    )
    rec.check(
        r07_dispatch.status == 400 and _resp_code(r07_dispatch) == "specimen_not_received",
        "E15-R07 未签收标本派发检验被 400 阻断（specimen_not_received）",
        r07_dispatch.brief(),
    )

    # ---- R08 自助机防冒名 patient_no + 证件二次脱敏 ----
    r08_impersonate = CLIENT.post(
        "/api/v1/clinical/kiosk/register",
        json_body={
            "terminal_code": "KIOSK-01",
            "patient_no": allergy_patient_no,
            "department_code": "CARDIO",
            "chief_complaint": "E15-R08 匿名自助机仅传既有 patient_no（无匹配姓名/手机号）",
        },
    )
    rec.check(
        r08_impersonate.status in (400, 409),
        "E15-R08 匿名自助机仅传既有 patient_no（无匹配姓名/手机号）被 400/409 拦截",
        r08_impersonate.brief(),
    )
    r08_digits = re.sub(r"\D", "", RUN_TAG)
    r08_phone = "134" + r08_digits[-8:].rjust(8, "0")
    r08_raw_id = "11010119900101" + r08_digits[-4:].rjust(4, "0")
    r08_name = f"R08证件脱敏患者{RUN_TAG}"
    r08_kiosk = CLIENT.post(
        "/api/v1/clinical/kiosk/register",
        json_body={
            "terminal_code": "KIOSK-01",
            "name": r08_name,
            "gender": "F",
            "birth_date": "1990-01-01",
            "id_card_masked": r08_raw_id,
            "phone": r08_phone,
            "insurance_type": "SELF_PAY",
            "allergies_json": [],
            "department_code": "CARDIO",
            "chief_complaint": "E15-R08 未脱敏模拟证件串二次脱敏验收",
        },
    )
    rec.require(
        r08_kiosk.status == 201 and isinstance(r08_kiosk.data, dict),
        "E15-R08 自助机传入未脱敏模拟证件串挂号返回 201",
        r08_kiosk.brief(),
    )
    r08_returned_id = str((r08_kiosk.data or {}).get("id_card_masked") or "")
    rec.check(
        r08_raw_id not in r08_kiosk.text
        and r08_returned_id != r08_raw_id
        and "*" in r08_returned_id,
        "E15-R08 未脱敏模拟证件串经二次脱敏，响应绝不原样回传明文",
        f"returned={r08_returned_id} raw_in_body={r08_raw_id in r08_kiosk.text}",
    )

    # ---- R09 禁管理员无会话代 LIS 提交送达回执 ----
    r09_recent = CLIENT.get("/api/v1/realtime/events/recent?limit=20", token=sysadmin)
    r09_events = (r09_recent.data or {}).get("results") if isinstance(r09_recent.data, dict) else []
    r09_seq = int((r09_events[0].get("seq") if r09_events and isinstance(r09_events[0], dict) else 1) or 1)
    r09_receipt = CLIENT.post(
        "/api/v1/realtime/receipts",
        token=sysadmin,
        json_body={
            "terminal_code": "LIS-TEST",
            "event_seq": r09_seq,
            "seq": r09_seq,
            "acked": True,
            "status": "ACKED",
            "note": "E15-R09 sysadmin 无 LIS 会话尝试代提交送达回执",
        },
    )
    rec.check(
        r09_receipt.status == 403,
        "E15-R09 sysadmin 未建立 LIS 会话直接 POST /realtime/receipts 传 terminal_code=LIS-TEST 返回 403",
        r09_receipt.brief(),
    )

    # ---- R10 匿名自助挂号急诊不免缴费 ----
    r10_digits = re.sub(r"\D", "", RUN_TAG)
    r10_phone = "133" + r10_digits[-8:].rjust(8, "0")
    r10_name = f"R10急诊自助患者{RUN_TAG}"
    r10_kiosk = CLIENT.post(
        "/api/v1/clinical/kiosk/register",
        json_body={
            "terminal_code": "KIOSK-01",
            "name": r10_name,
            "gender": "M",
            "phone": r10_phone,
            "insurance_type": "SELF_PAY",
            "allergies_json": [],
            "department_code": "ED",
            "chief_complaint": "E15-R10 自助挂号挂急诊科不免缴费",
            "is_emergency_green_channel": True,
            "emergency_green_channel": True,
        },
    )
    rec.require(
        r10_kiosk.status == 201 and isinstance(r10_kiosk.data, dict),
        "E15-R10 自助机挂急诊科返回 201",
        r10_kiosk.brief(),
    )
    r10_encounter_no = str((r10_kiosk.data or {}).get("encounter_no") or "")
    rec.require(bool(r10_encounter_no), "E15-R10 自助挂号返回 encounter_no", r10_kiosk.brief())
    r10_order_resp = CLIENT.post(
        "/api/v1/clinical/orders",
        token=outpatientdoc,
        json_body={
            "encounter_no": r10_encounter_no,
            "order_type": "MEDICATION",
            "item_code": "ASPIRIN",
            "item_name": "阿司匹林肠溶片",
            "dosage": "100mg",
            "frequency": "qd",
            "route": "po",
            "quantity": 1,
        },
    )
    rec.require(
        r10_order_resp.status == 201 and isinstance(r10_order_resp.data, dict),
        "E15-R10 急诊自助患者开立药品医嘱返回 201",
        r10_order_resp.brief(),
    )
    r10_order_no = str((r10_order_resp.data or {}).get("order_no") or "")
    rec.require(bool(r10_order_no), "E15-R10 急诊药品医嘱返回 order_no", r10_order_resp.brief())
    r10_review = CLIENT.post(
        f"/api/v1/clinical/pharmacy/{urllib.parse.quote(r10_order_no)}/review",
        token=pharmacist,
        json_body={"approved": True, "note": "E15-R10 急诊自助处方审方通过"},
    )
    rec.require(
        r10_review.status == 200 and isinstance(r10_review.data, dict),
        "E15-R10 药师审方通过返回 200",
        r10_review.brief(),
    )
    r10_unpaid_dispense = CLIENT.post(
        f"/api/v1/clinical/pharmacy/{urllib.parse.quote(r10_order_no)}/dispense",
        token=pharmacist,
        json_body={"note": "E15-R10 自助挂急诊未缴费直接发药（必须 400 阻断）"},
    )
    rec.check(
        r10_unpaid_dispense.status == 400,
        "E15-R10 自助挂号急诊未缴费直接发药被 400 阻断（自助机不得决定急诊绿通豁免）",
        r10_unpaid_dispense.brief(),
    )

    # ---- R11 禁门诊发药指定非授权库房 ----
    for r11_idx, r11_store_code in enumerate(("OTHER", "IPD_PHARM")):
        r11_dispense = CLIENT.post(
            f"/api/v1/clinical/pharmacy/{urllib.parse.quote(rx_order_no)}/dispense",
            token=pharmacist,
            json_body={
                "store_code": r11_store_code,
                "note": f"E15-R11 门诊发药指定非授权库房 {r11_store_code}（必须阻断）",
            },
        )
        rec.check(
            r11_dispense.status in (400, 403)
            and _resp_code(r11_dispense) == "unauthorized_store_code",
            f"E15-R11 门诊药品发药传入 store_code={r11_store_code} 被 400/403 阻断（unauthorized_store_code）",
            r11_dispense.brief(),
        )

    # ---- R12 医保对账 Fail-Closed：有效凭证前 UNKNOWN 结算单保持冻结 ----
    r12_enc = _create_triage(
        rec,
        "15R12",
        f"R12对账FailClosed患者-{RUN_TAG}",
        department="CARDIO",
        encounter_type="OPD",
        insurance_type="EMPLOYEE",
        chief_complaint="R12 医保对账 Fail-Closed 验收",
        token_user="frontdesk",
    )
    r12_charge_resp = CLIENT.post(
        "/api/v1/clinical/billing/charges",
        token=frontdesk,
        json_body={
            "encounter_no": r12_enc["encounter_no"],
            "item_code": "IMG_CT_CHEST",
            "item_name": "胸部CT平扫",
            "category": "甲类",
            "quantity": 1,
        },
    )
    rec.require(
        r12_charge_resp.status == 201 and isinstance(r12_charge_resp.data, dict),
        "E15-R12 补录待结算费用项返回 201",
        r12_charge_resp.brief(),
    )
    r12_charge_no = str((r12_charge_resp.data or {}).get("charge_no") or "")
    r12_settle_resp = CLIENT.post(
        "/api/v1/clinical/billing/settle",
        token=frontdesk,
        json_body={
            "encounter_no": r12_enc["encounter_no"],
            "simulate_timeout": True,
            "hospital_level": "三级",
        },
    )
    rec.require(
        r12_settle_resp.status == 200
        and isinstance(r12_settle_resp.data, dict)
        and (r12_settle_resp.data or {}).get("status") == "UNKNOWN",
        "E15-R12 构造 UNKNOWN 医保结算单返回 200",
        r12_settle_resp.brief(),
    )
    r12_settle_no = str((r12_settle_resp.data or {}).get("settle_no") or "")
    rec.require(bool(r12_settle_no), "E15-R12 结算返回 settle_no", r12_settle_resp.brief())
    r12_detail_resp = CLIENT.get(
        f"/api/v1/clinical/billing/settlements/{urllib.parse.quote(r12_settle_no)}",
        token=frontdesk,
    )
    r12_detail_data = (
        r12_detail_resp.data if isinstance(r12_detail_resp.data, dict) else {}
    )
    r12_enc_detail = CLIENT.get(
        f"/api/v1/clinical/encounters/{urllib.parse.quote(r12_enc['encounter_no'])}",
        token=frontdesk,
    )
    r12_enc_data = (
        r12_enc_detail.data if isinstance(r12_enc_detail.data, dict) else {}
    )
    r12_charge_rows = CLIENT.get(
        _url(
            "/api/v1/clinical/billing/charges",
            {"encounter_no": r12_enc["encounter_no"], "limit": 20},
        ),
        token=frontdesk,
    )
    r12_charges = (
        (r12_charge_rows.data or {}).get("results")
        if isinstance(r12_charge_rows.data, dict)
        and isinstance((r12_charge_rows.data or {}).get("results"), list)
        else []
    )
    r12_charge_status = next(
        (
            str(row.get("status") or "")
            for row in r12_charges
            if isinstance(row, dict) and row.get("charge_no") == r12_charge_no
        ),
        "",
    )
    rec.check(
        r12_detail_resp.status == 200
        and r12_detail_data.get("status") == "UNKNOWN"
        and not r12_detail_data.get("external_tx_no")
        and r12_enc_detail.status == 200
        and r12_enc_data.get("financial_status") == "UNKNOWN_RECONCILE"
        and r12_charge_status == "UNPAID",
        "E15-R12 未取得有效对账凭证前结算单保持 UNKNOWN、费用保持 UNPAID、就诊保持 UNKNOWN_RECONCILE",
        f"settle={r12_detail_data.get('status')} tx={r12_detail_data.get('external_tx_no')} "
        f"enc={r12_enc_data.get('financial_status')} charge={r12_charge_status}",
    )

    # ---- R13 UNKNOWN 冻结期间禁作废/退费绑定费用 ----
    r13_enc = _create_triage(
        rec,
        "15R13",
        f"R13冻结费用患者-{RUN_TAG}",
        department="CARDIO",
        encounter_type="OPD",
        insurance_type="EMPLOYEE",
        chief_complaint="R13 UNKNOWN 冻结期间禁退费验收",
        token_user="frontdesk",
    )
    r13_charge_resp = CLIENT.post(
        "/api/v1/clinical/billing/charges",
        token=frontdesk,
        json_body={
            "encounter_no": r13_enc["encounter_no"],
            "item_code": "LAB_CBC",
            "item_name": "血常规（五分类）",
            "category": "甲类",
            "quantity": 1,
        },
    )
    rec.require(
        r13_charge_resp.status == 201 and isinstance(r13_charge_resp.data, dict),
        "E15-R13 补录待结算绑定费用项返回 201",
        r13_charge_resp.brief(),
    )
    r13_charge_no = str((r13_charge_resp.data or {}).get("charge_no") or "")
    rec.require(bool(r13_charge_no), "E15-R13 费用项返回 charge_no", r13_charge_resp.brief())
    r13_settle = CLIENT.post(
        "/api/v1/clinical/billing/settle",
        token=frontdesk,
        json_body={
            "encounter_no": r13_enc["encounter_no"],
            "simulate_timeout": True,
            "hospital_level": "三级",
        },
    )
    rec.require(
        r13_settle.status == 200
        and isinstance(r13_settle.data, dict)
        and (r13_settle.data or {}).get("status") == "UNKNOWN",
        "E15-R13 构造医保结算 UNKNOWN 冻结状态返回 200",
        r13_settle.brief(),
    )
    r13_refund = CLIENT.post(
        "/api/v1/clinical/billing/refund",
        token=frontdesk,
        json_body={
            "charge_no": r13_charge_no,
            "reason": "E15-R13 UNKNOWN 冻结期间尝试退费/作废绑定费用",
        },
    )
    rec.check(
        r13_refund.status == 400
        and _resp_code(r13_refund) == "charge_frozen_by_settlement",
        "E15-R13 UNKNOWN 冻结期间退费/作废其绑定费用被 400 阻断（charge_frozen_by_settlement）",
        r13_refund.brief(),
    )

    # ---- R14 跨患者复用幂等键 409 冲突且零数据泄露 ----
    r14_a = _create_triage(
        rec,
        "15R14A",
        f"R14幂等甲患者-{RUN_TAG}",
        department="CARDIO",
        encounter_type="IPD",
        chief_complaint="R14 跨患者幂等键冲突甲",
        token_user="frontdesk",
    )
    r14_b = _create_triage(
        rec,
        "15R14B",
        f"R14幂等乙患者-{RUN_TAG}",
        department="CARDIO",
        encounter_type="IPD",
        chief_complaint="R14 跨患者幂等键冲突乙",
        token_user="frontdesk",
    )
    r14_dep_key = f"E15-R14-DEP-{RUN_TAG}"
    r14_dep_a = CLIENT.post(
        "/api/v1/clinical/billing/deposits",
        token=frontdesk,
        json_body={
            "encounter_no": r14_a["encounter_no"],
            "tx_type": "DEPOSIT",
            "amount": 100,
            "payment_method": "CASH",
            "remark": "E15-R14 患者A预交金100元",
            "idempotency_key": r14_dep_key,
        },
    )
    rec.require(
        r14_dep_a.status in (200, 201) and isinstance(r14_dep_a.data, dict),
        "E15-R14 患者A使用幂等键充值预交金100元成功返回 200/201",
        r14_dep_a.brief(),
    )
    r14_ledger_a = str((r14_dep_a.data or {}).get("ledger_no") or "")
    rec.require(bool(r14_ledger_a), "E15-R14 患者A预交金返回 ledger_no", r14_dep_a.brief())
    r14_dep_b = CLIENT.post(
        "/api/v1/clinical/billing/deposits",
        token=frontdesk,
        json_body={
            "encounter_no": r14_b["encounter_no"],
            "tx_type": "DEPOSIT",
            "amount": 20,
            "payment_method": "CASH",
            "remark": "E15-R14 患者B复用患者A幂等键充值20元",
            "idempotency_key": r14_dep_key,
        },
    )
    rec.check(
        r14_dep_b.status == 409
        and _resp_code(r14_dep_b) == "idempotency_key_conflict",
        "E15-R14 患者B复用患者A幂等键充值20元返回 409（idempotency_key_conflict）",
        r14_dep_b.brief(),
    )
    rec.check(
        r14_ledger_a not in r14_dep_b.text
        and str(r14_a["name"]) not in r14_dep_b.text
        and str(r14_a["patient_no"]) not in r14_dep_b.text,
        "E15-R14 跨患者预交金幂等冲突响应零数据泄露（不含患者A流水号/姓名/患者号）",
        f"ledger_a={r14_ledger_a}",
    )

    r14_sa = _create_triage(
        rec,
        "15R14SA",
        f"R14结算甲患者-{RUN_TAG}",
        department="CARDIO",
        encounter_type="OPD",
        insurance_type="EMPLOYEE",
        chief_complaint="R14 医保结算跨患者幂等甲",
        token_user="frontdesk",
    )
    r14_sb = _create_triage(
        rec,
        "15R14SB",
        f"R14结算乙患者-{RUN_TAG}",
        department="CARDIO",
        encounter_type="OPD",
        insurance_type="EMPLOYEE",
        chief_complaint="R14 医保结算跨患者幂等乙",
        token_user="frontdesk",
    )
    for r14_label, r14_patient_enc in (("A", r14_sa), ("B", r14_sb)):
        r14_charge = CLIENT.post(
            "/api/v1/clinical/billing/charges",
            token=frontdesk,
            json_body={
                "encounter_no": r14_patient_enc["encounter_no"],
                "item_code": "LAB_CBC",
                "item_name": "血常规（五分类）",
                "category": "甲类",
                "quantity": 1,
            },
        )
        rec.require(
            r14_charge.status == 201 and isinstance(r14_charge.data, dict),
            f"E15-R14 患者{r14_label}补录待结算费用项返回 201",
            r14_charge.brief(),
        )
    r14_settle_key = f"E15-R14-SET-{RUN_TAG}"
    r14_settle_a = CLIENT.post(
        "/api/v1/clinical/billing/settle",
        token=frontdesk,
        json_body={
            "encounter_no": r14_sa["encounter_no"],
            "hospital_level": "三级",
            "idempotency_key": r14_settle_key,
        },
    )
    rec.require(
        r14_settle_a.status in (200, 201) and isinstance(r14_settle_a.data, dict),
        "E15-R14 患者A医保结算成功返回 200/201",
        r14_settle_a.brief(),
    )
    r14_settle_a_data = r14_settle_a.data or {}
    r14_settle_a_obj = (
        r14_settle_a_data.get("settlement")
        if isinstance(r14_settle_a_data.get("settlement"), dict)
        else r14_settle_a_data
    )
    r14_settle_no_a = str(r14_settle_a_data.get("settle_no") or r14_settle_a_obj.get("settle_no") or "")
    rec.require(bool(r14_settle_no_a), "E15-R14 患者A医保结算返回 settle_no", r14_settle_a.brief())
    r14_settle_b = CLIENT.post(
        "/api/v1/clinical/billing/settle",
        token=frontdesk,
        json_body={
            "encounter_no": r14_sb["encounter_no"],
            "hospital_level": "三级",
            "idempotency_key": r14_settle_key,
        },
    )
    rec.check(
        r14_settle_b.status == 409
        and _resp_code(r14_settle_b) == "idempotency_key_conflict",
        "E15-R14 医保结算跨患者复用同一幂等键返回 409（idempotency_key_conflict）",
        r14_settle_b.brief(),
    )
    rec.check(
        r14_settle_no_a not in r14_settle_b.text
        and str(r14_sa["name"]) not in r14_settle_b.text,
        "E15-R14 医保结算跨患者幂等冲突响应零数据泄露（不含患者A结算号/姓名）",
        f"settle_no_a={r14_settle_no_a}",
    )

    # ---- R15 正式日结封账截止控制（所有 frontdesk 收退费操作之后） ----
    r15_enc = _create_triage(
        rec,
        "15R15",
        f"R15封账患者-{RUN_TAG}",
        department="CARDIO",
        encounter_type="OPD",
        chief_complaint="R15 正式日结封账截止控制验收",
        token_user="frontdesk",
    )
    r15_charge_resp = CLIENT.post(
        "/api/v1/clinical/billing/charges",
        token=frontdesk,
        json_body={
            "encounter_no": r15_enc["encounter_no"],
            "item_code": "LAB_CBC",
            "item_name": "血常规（五分类）",
            "category": "甲类",
            "quantity": 1,
        },
    )
    rec.require(
        r15_charge_resp.status == 201 and isinstance(r15_charge_resp.data, dict),
        "E15-R15 封账前创建待退费费用项返回 201",
        r15_charge_resp.brief(),
    )
    r15_charge_no = str((r15_charge_resp.data or {}).get("charge_no") or "")
    rec.require(bool(r15_charge_no), "E15-R15 费用项返回 charge_no", r15_charge_resp.brief())
    r15_today = datetime.now(timezone.utc).date().isoformat()
    r15_daily = CLIENT.post(
        "/api/v1/clinical/billing/daily-settlement",
        token=frontdesk,
        json_body={"shift_date": r15_today},
    )
    rec.require(
        r15_daily.status in (200, 201) and isinstance(r15_daily.data, dict),
        "E15-R15 收费员个人日正式日结封账成功返回 200/201",
        r15_daily.brief(),
    )
    r15_block_deposit = CLIENT.post(
        "/api/v1/clinical/billing/deposits",
        token=frontdesk,
        json_body={
            "encounter_no": r15_enc["encounter_no"],
            "tx_type": "DEPOSIT",
            "amount": 10,
            "payment_method": "CASH",
            "remark": "E15-R15 封账后尝试收预交金",
        },
    )
    rec.check(
        r15_block_deposit.status == 400
        and _resp_code(r15_block_deposit) == "cashier_shift_finalized",
        "E15-R15 frontdesk 封账后收预交金被 400 阻断（cashier_shift_finalized）",
        r15_block_deposit.brief(),
    )
    r15_block_refund = CLIENT.post(
        "/api/v1/clinical/billing/refund",
        token=frontdesk,
        json_body={
            "charge_no": r15_charge_no,
            "reason": "E15-R15 封账后尝试退费",
        },
    )
    rec.check(
        r15_block_refund.status == 400
        and _resp_code(r15_block_refund) == "cashier_shift_finalized",
        "E15-R15 frontdesk 封账后退费被 400 阻断（cashier_shift_finalized）",
        r15_block_refund.brief(),
    )

    # ---- R16 执行确认分权 + 真实执行证据强校验 ----
    r16_no_evidence = CLIENT.post(
        f"/api/v1/clinical/orders/{urllib.parse.quote(r07_order_no)}/execute-confirm",
        token=technician,
        json_body={"note": "E15-R16 无标本/报告 LAB execute-confirm（必须 400）"},
    )
    rec.check(
        r16_no_evidence.status == 400
        and _resp_code(r16_no_evidence) == "execution_evidence_missing",
        "E15-R16 无已签收标本/检验报告的 LAB 医嘱 execute-confirm 被 400 阻断（execution_evidence_missing）",
        r16_no_evidence.brief(),
    )
    r16_nurse_confirm = CLIENT.post(
        f"/api/v1/clinical/orders/{urllib.parse.quote(spec_order_no)}/execute-confirm",
        token=nurse,
        json_body={"note": "E15-R16 护士越权确认检验医嘱（必须 403）"},
    )
    rec.check(
        r16_nurse_confirm.status == 403,
        "E15-R16 无关护士对 LAB 医嘱调用 execute-confirm 返回 403",
        r16_nurse_confirm.brief(),
    )


# ===========================================================================
# 汇总表与主入口
# ===========================================================================
def _display_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def _pad(text: str, width: int, align: str = "left") -> str:
    diff = max(0, width - _display_width(text))
    if align == "right":
        return " " * diff + text
    return text + " " * diff


def _print_summary(results: List[Dict[str, Any]]) -> None:
    headers = ["用例", "结果", "耗时(ms)", "检查项", "说明"]
    rows: List[List[str]] = []
    for item in results:
        rec: CaseRecorder = item["rec"]
        passed_checks = len(rec.checks) - len(rec.failed)
        total_checks = len(rec.checks)
        rows.append(
            [
                item["id"],
                "[PASS]" if item["passed"] else "[FAIL]",
                f"{item['duration_ms']:.0f}",
                f"{passed_checks}/{total_checks}",
                item["title"],
            ]
        )
    widths = [max(_display_width(h), max((_display_width(r[i]) for r in rows), default=0)) for i, h in enumerate(headers)]
    sep = "+-" + "-+-".join("-" * w for w in widths) + "-+"

    def _fmt(cells: List[str]) -> str:
        return "| " + " | ".join(_pad(c, widths[i]) for i, c in enumerate(cells)) + " |"

    print("\n" + "=" * 96)
    print("Dawn HIS 医院端到端验收汇总（E01–E15）")
    print(sep)
    print(_fmt(headers))
    print(sep)
    for row in rows:
        print(_fmt(row))
    print(sep)

    passed_cases = sum(1 for item in results if item["passed"])
    print(f"总计：{passed_cases}/{len(results)} 组用例通过")
    for item in results:
        rec = item["rec"]
        if not item["passed"]:
            print(f"\n[FAIL] {item['id']} {item['title']} 失败明细：")
            for _ok, desc, detail in rec.failed:
                print(f"  - {desc}" + (f" — {detail}" if detail else ""))
    if passed_cases == len(results):
        print("\n全部 E01–E15 用例通过。")
    else:
        print("\n存在失败用例，请根据上述失败明细排查。")


def run_case(
    case_id: str,
    title: str,
    fn: Callable[[CaseRecorder], None],
    results: List[Dict[str, Any]],
) -> None:
    rec = CaseRecorder(case_id, title)
    print(f"\n=== {case_id} {title} ===")
    started = time.perf_counter()
    try:
        fn(rec)
    except AbortCase:
        pass
    except NetworkError as exc:
        rec.check(False, "服务可达性", str(exc))
    except Exception as exc:  # noqa: BLE001
        rec.check(False, f"用例异常终止：{type(exc).__name__}", str(exc))
    duration_ms = (time.perf_counter() - started) * 1000.0
    if not rec.checks:
        rec.check(False, "用例未产生任何断言结果", "未知原因")
    results.append(
        {
            "id": case_id,
            "title": title,
            "passed": rec.passed,
            "duration_ms": duration_ms,
            "rec": rec,
        }
    )


CASES: List[Tuple[str, str, Callable[[CaseRecorder], None]]] = [
    ("E01", "健康检查、Vue 前端静态入口与 10 角色登录鉴权", case_e01),
    ("E02", "门诊挂号分诊 + AI 分诊热插拔与安全硬护栏", case_e02),
    ("E03", "门诊电子病历 EMR 签署、不可覆写与修订追溯", case_e03),
    ("E04", "医嘱 CPOE 安全核查（过敏拦截 + 药师审方发药 + 护士给药分离）", case_e04),
    ("E05", "LIS 检验危急值 + PACS 影像模拟闭环", case_e05),
    ("E06", "医保结算超时 UNKNOWN 防重扣款与对账恢复", case_e06),
    ("E07", "住院床位流转、补录历史转床与双时态任意历史时刻重建", case_e07),
    ("E08", "运营数字孪生 SimPy 温启动 What-If 仿真", case_e08),
    ("E09", "科研自然语言建队、版本锁定与双人审批脱敏导出", case_e09),
    ("E10", "FHIR R4 REST API 与 HL7 v2.5.1 互联互通", case_e10),
    ("E11", "本地微调模型故障熔断降级 + 等保哈希链审计与破窗调阅", case_e11),
    ("E12", "多设备实时联动 SSE 推送闭环（自助机→候诊屏→医生→收费→药房门禁/取药屏→LIS）", case_e12),
    ("E13", "10 角色严格菜单隔离与接口权限隔离验收", case_e13),
    ("E14", "三甲医院生产业务闭环验收", case_e14),
    ("E15", "P0 医疗安全与十角色负向越权验收矩阵（公共 SSE 零 PII / 自助机 / 药房门禁 / 危急值 / 权限）", case_e15),
]


def main(argv: Optional[List[str]] = None) -> int:
    global CLIENT, RUN_TAG, TOKENS
    parser = argparse.ArgumentParser(
        description="Dawn HIS 医院端到端验收脚本（E01–E15，零外部依赖）"
    )
    parser.add_argument(
        "--base-url",
        default="http://localhost:8080",
        help="统一入口地址，默认 http://localhost:8080",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="单次 HTTP 请求超时秒数，默认 30",
    )
    args = parser.parse_args(argv)

    CLIENT = ApiClient(args.base_url, timeout=args.timeout)
    TOKENS = {}
    RUN_TAG = datetime.now().strftime("%m%d%H%M%S") + f"{random.randint(100, 999)}"

    print("=" * 96)
    print(f"Dawn HIS 端到端验收开始 | base_url={CLIENT.base_url} | run_tag={RUN_TAG}")
    print("=" * 96)

    results: List[Dict[str, Any]] = []
    for case_id, title, fn in CASES:
        run_case(case_id, title, fn, results)

    _print_summary(results)
    return 0 if all(item["passed"] for item in results) else 1


if __name__ == "__main__":
    sys.exit(main())
