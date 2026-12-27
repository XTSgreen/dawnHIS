#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Dawn HIS v2.3 医院级高并发与跨资源交叉竞态压力测试套件 (C01–C14)。

设计约束：
  - 纯 Python 标准库实现（concurrent.futures / urllib.request / threading / time /
    statistics / json / argparse），零第三方依赖；
  - 只通过真实 HTTP API 构造数据与发起并发，不直接访问数据库；
  - 控制并发线程在 10–30 之间，单轮请求规模约 500–650 次，兼顾 PostgreSQL 17
    行锁竞争强度与笔记本静音/散热友好；
  - 每个用例逐项打印 [PASS] / [FAIL]，末尾输出 Markdown 汇总表；
  - 支持 --report <path> 输出结构化 Markdown 压测报告（自动记录 Git commit、
    执行时间与测试命令形成可追溯构建指纹）；
  - 覆盖 C01–C08 单资源并发防超卖/防双发/防双给药/防双占床/幂等结算/审计链/SSE，
    C09–C11 跨资源交叉竞争（发药 vs 退费、停嘱 vs 执行计划、同一患者抢占双床），
    以及 C12–C14 住院发药 vs 退费、并发转床、Q4H 相邻计划并发过密执行竞争；
  - 全部 14 项通过退出码 0，任一 5xx / 竞态破坏 / 断言失败退出码 1。

用法：
    python3 scripts/stress-test.py --base-url http://localhost:8080 \
        --report /tmp/stress_report.md
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import shlex
import socket
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple


# ===========================================================================
# 全局运行上下文
# ===========================================================================
class CaseAbort(Exception):
    """当前用例前置条件失败，提前终止本用例。"""


class HttpResult:
    """轻量 HTTP 响应封装（含网络层错误状态 0）。"""

    def __init__(
        self,
        status: int,
        headers: Dict[str, str],
        body: bytes,
        elapsed_ms: float,
        url: str,
        method: str,
        error: str = "",
    ) -> None:
        self.status = int(status or 0)
        self.headers = headers or {}
        self.body = body or b""
        self.elapsed_ms = round(float(elapsed_ms or 0.0), 2)
        self.url = url
        self.method = method
        self.error = error or ""
        self.text = self.body.decode("utf-8", errors="replace") if self.body else ""
        self.data: Any = None
        if self.text.strip():
            try:
                self.data = json.loads(self.text)
            except Exception:
                self.data = None

    def header(self, name: str, default: str = "") -> str:
        return str(self.headers.get(str(name).lower(), default))

    def brief(self, limit: int = 220) -> str:
        if self.error and not self.status:
            return f"NETWORK_ERROR {self.error}"
        text = re.sub(r"\s+", " ", self.text or "").strip()
        if len(text) > int(limit):
            text = text[: int(limit)] + "…"
        return f"HTTP {self.status} {text}".strip()


class ApiClient:
    """绕过系统代理的 urllib JSON 客户端（线程安全：每次请求独立连接）。"""

    def __init__(self, base_url: str, timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(
        self,
        method: str,
        path: str,
        *,
        token: Optional[str] = None,
        json_body: Any = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> HttpResult:
        if path.startswith("http://") or path.startswith("https://"):
            url = path
        else:
            if not path.startswith("/"):
                path = "/" + path
            url = self.base_url + path

        hdrs: Dict[str, str] = {
            "Accept": "application/json, text/event-stream, */*",
            "User-Agent": "dawn-his-stress-suite/2.2",
        }
        if headers:
            hdrs.update(headers)
        if token:
            hdrs["Authorization"] = f"Bearer {token}"

        data: Optional[bytes] = None
        if json_body is not None:
            data = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
            hdrs["Content-Type"] = "application/json; charset=utf-8"

        method_upper = str(method or "GET").upper()
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method_upper)
        started = time.perf_counter()
        try:
            with self.opener.open(req, timeout=timeout or self.timeout) as resp:
                status = int(resp.getcode() or 0)
                raw = resp.read()
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
        except urllib.error.HTTPError as exc:
            status = int(exc.code or 0)
            try:
                raw = exc.read()
            except Exception:
                raw = b""
            try:
                resp_headers = {k.lower(): v for k, v in (exc.headers or {}).items()}
            except Exception:
                resp_headers = {}
        except Exception as exc:  # noqa: BLE001
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            return HttpResult(
                0,
                {},
                b"",
                elapsed_ms,
                url,
                method_upper,
                error=f"{type(exc).__name__}: {exc}",
            )
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return HttpResult(status, resp_headers, raw, elapsed_ms, url, method_upper)

    def get(self, path: str, **kwargs: Any) -> HttpResult:
        return self.request("GET", path, **kwargs)

    def post(self, path: str, **kwargs: Any) -> HttpResult:
        return self.request("POST", path, **kwargs)


# ===========================================================================
# 通用工具
# ===========================================================================
def url_with(path: str, params: Optional[Dict[str, Any]] = None) -> str:
    if not params:
        return path
    query = urllib.parse.urlencode(
        {k: v for k, v in params.items() if v is not None}
    )
    return f"{path}?{query}" if query else path


def as_dict(resp: HttpResult) -> Dict[str, Any]:
    return resp.data if isinstance(resp.data, dict) else {}


def as_list(value: Any) -> List[Any]:
    return value if isinstance(value, list) else []


def to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def percentile(values: Sequence[float], pct: float) -> float:
    vals = sorted(float(v) for v in values if v is not None)
    if not vals:
        return 0.0
    if len(vals) == 1:
        return round(vals[0], 2)
    k = (len(vals) - 1) * (float(pct) / 100.0)
    lo = int(math.floor(k))
    hi = int(math.ceil(k))
    if lo == hi:
        return round(vals[lo], 2)
    return round(vals[lo] * (hi - k) + vals[hi] * (k - lo), 2)


def latency_stats(values: Sequence[float]) -> Dict[str, float]:
    vals = [float(v) for v in values if v is not None]
    if not vals:
        return {"count": 0, "p50": 0.0, "p95": 0.0, "p99": 0.0, "max": 0.0, "avg": 0.0}
    return {
        "count": len(vals),
        "p50": percentile(vals, 50),
        "p95": percentile(vals, 95),
        "p99": percentile(vals, 99),
        "max": round(max(vals), 2),
        "avg": round(statistics.fmean(vals), 2),
    }


def status_distribution(results: Sequence[HttpResult]) -> Dict[str, int]:
    dist: Dict[str, int] = {}
    for resp in results:
        key = str(resp.status) if resp.status > 0 else "ERR"
        dist[key] = dist.get(key, 0) + 1
    return dict(
        sorted(
            dist.items(),
            key=lambda kv: (kv[0] == "ERR", int(kv[0]) if kv[0].isdigit() else 0),
        )
    )


def dist_text(dist: Dict[str, Any]) -> str:
    if not dist:
        return "-"
    return ", ".join(f"{k}×{v}" for k, v in dist.items() if v)


def count_5xx(results: Sequence[HttpResult]) -> int:
    return sum(1 for r in results if r.status >= 500)


def count_network_errors(results: Sequence[HttpResult]) -> int:
    return sum(1 for r in results if r.status == 0)


def run_burst(
    n: int, fn: Callable[[int], HttpResult]
) -> Tuple[List[HttpResult], float]:
    """Barrier 同步起跑 n 个并发请求，按索引返回结果与总耗时 ms。"""
    barrier = threading.Barrier(n)
    results: List[Optional[HttpResult]] = [None] * n

    def worker(idx: int) -> None:
        try:
            barrier.wait(timeout=20.0)
        except Exception as exc:  # noqa: BLE001
            results[idx] = HttpResult(
                0, {}, b"", 0.0, "", "", error=f"BarrierError: {exc}"
            )
            return
        started = time.perf_counter()
        try:
            resp = fn(idx)
        except Exception as exc:  # noqa: BLE001
            resp = HttpResult(
                0,
                {},
                b"",
                (time.perf_counter() - started) * 1000.0,
                "",
                "",
                error=f"{type(exc).__name__}: {exc}",
            )
        results[idx] = resp

    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=n) as executor:
        futures = [executor.submit(worker, i) for i in range(n)]
        for fut in futures:
            fut.result()
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return [r for r in results if r is not None], round(elapsed_ms, 2)


class PhoneGenerator:
    """生成唯一 11 位手机号，避免自助机/分诊命中既有患者身份。"""

    def __init__(self, run_tag: str) -> None:
        digits = re.sub(r"\D", "", run_tag)
        seed = int(digits[-6:]) if digits else random.randint(0, 999999)
        self._base = seed % 1000000
        self._lock = threading.Lock()
        self._seq = 0

    def next(self) -> str:
        with self._lock:
            self._seq += 1
            seq = self._seq
        if seq >= 1000:
            seq = seq % 1000
        return f"13{self._base:06d}{seq:03d}"[:11]


class CaseRecorder:
    """记录单用例断言、状态分布与关键指标。"""

    def __init__(self, case_id: str, title: str) -> None:
        self.case_id = case_id
        self.title = title
        self.concurrency: Any = 0
        self.checks: List[Tuple[bool, str, str]] = []
        self.elapsed_ms: float = 0.0
        self.status_dist: Dict[str, Any] = {}
        self.status_summary: str = ""
        self.server_errors_5xx: int = 0
        self.key_metrics: str = ""
        self.metrics: Dict[str, Any] = {}

    def check(self, ok: Any, desc: str, detail: str = "") -> bool:
        flag = bool(ok)
        clean = re.sub(r"\s+", " ", str(detail or "")).strip()
        self.checks.append((flag, desc, clean))
        line = f"  [{'PASS' if flag else 'FAIL'}] {desc}"
        if clean and (not flag or len(clean) <= 180):
            line += f" — {clean}"
        print(line, flush=True)
        return flag

    def require(self, ok: Any, desc: str, detail: str = "") -> None:
        if not self.check(ok, desc, detail):
            raise CaseAbort()

    @property
    def failed(self) -> List[Tuple[bool, str, str]]:
        return [c for c in self.checks if not c[0]]

    @property
    def passed(self) -> bool:
        return bool(self.checks) and not self.failed

    @property
    def passed_checks(self) -> int:
        return sum(1 for c in self.checks if c[0])

    @property
    def total_checks(self) -> int:
        return len(self.checks)

    def table_status_dist(self) -> str:
        if self.status_summary:
            return self.status_summary
        return dist_text(self.status_dist)


class TestEnv:
    def __init__(self, base_url: str, timeout: float) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)
        self.client = ApiClient(self.base_url, timeout=self.timeout)
        self.run_tag = (
            datetime.now().strftime("%y%m%d%H%M%S") + f"{random.randint(100, 999)}"
        )
        self.today = datetime.now(timezone.utc).date().isoformat()
        self.tokens: Dict[str, str] = {}
        self.accounts: List[Dict[str, Any]] = []
        self.credentials: List[Tuple[str, str]] = []
        self.phones = PhoneGenerator(self.run_tag)

    def new_client(self) -> ApiClient:
        return ApiClient(self.base_url, timeout=self.timeout)


# ===========================================================================
# 业务构造辅助
# ===========================================================================
def extract_encounter_no(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    return str(
        data.get("encounter_no")
        or (data.get("encounter") if isinstance(data.get("encounter"), dict) else {}).get(
            "encounter_no"
        )
        or ""
    )


def extract_patient_no(data: Any, fallback: str = "") -> str:
    if not isinstance(data, dict):
        return fallback
    nested = data.get("patient") if isinstance(data.get("patient"), dict) else {}
    return str(data.get("patient_no") or nested.get("patient_no") or fallback)


def extract_order_no(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    nested = data.get("order") if isinstance(data.get("order"), dict) else {}
    return str(data.get("order_no") or nested.get("order_no") or "")


def extract_settle_no(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    nested = data.get("settlement") if isinstance(data.get("settlement"), dict) else {}
    return str(data.get("settle_no") or nested.get("settle_no") or "")


def extract_ticket_no(data: Any) -> str:
    if not isinstance(data, dict):
        return ""
    cred = data.get("credential") if isinstance(data.get("credential"), dict) else {}
    return str(data.get("ticket_no") or data.get("queue_no") or cred.get("ticket_no") or "")


def extract_error_code(resp: HttpResult) -> str:
    """提取 API 统一错误码（兼容顶层 code 与 detail.code）。"""
    data = resp.data if isinstance(resp.data, dict) else {}
    code = data.get("code")
    if not code and isinstance(data.get("detail"), dict):
        code = data["detail"].get("code")
    return str(code or "")


def create_triage(
    env: TestEnv,
    rec: CaseRecorder,
    case_tag: str,
    idx: int = 0,
    *,
    department: str = "CARDIO",
    encounter_type: str = "OPD",
    insurance_type: str = "SELF_PAY",
    chief_complaint: str = "",
    token_user: str = "frontdesk",
) -> Dict[str, Any]:
    """通过 /clinical/triage 创建独立患者与就诊（带唯一手机号/证件占位）。"""
    tag = f"{case_tag}{env.run_tag}{idx:02d}"
    patient_no = f"SP{tag}"[:64]
    name = f"压测{case_tag}患者{env.run_tag}-{idx:02d}"[:128]
    phone = env.phones.next()
    body = {
        "patient_no": patient_no,
        "name": name,
        "gender": "M" if idx % 2 == 0 else "F",
        "birth_date": "1985-06-15",
        "id_card_masked": f"STRESS{tag}"[:64],
        "phone": phone,
        "insurance_type": insurance_type,
        "allergies_json": [],
        "blood_type": "A",
        "department_code": department,
        "encounter_type": encounter_type,
        "chief_complaint": chief_complaint or f"{case_tag} 压力测试就诊",
        "triage_level": 3,
        "vitals_json": {
            "temperature": 36.8,
            "spo2": 98,
            "sbp": 120,
            "heart_rate": 80,
        },
    }
    resp = env.client.post(
        "/api/v1/clinical/triage", token=env.tokens[token_user], json_body=body
    )
    rec.require(
        resp.status == 201 and isinstance(resp.data, dict),
        f"前置：创建 {case_tag} 独立患者/就诊",
        resp.brief(),
    )
    data = as_dict(resp)
    enc_no = extract_encounter_no(data)
    rec.require(
        bool(enc_no),
        f"前置：{case_tag} 返回就诊号 encounter_no",
        resp.brief(),
    )
    return {
        "patient_no": extract_patient_no(data, patient_no),
        "name": name,
        "phone": phone,
        "encounter_no": enc_no,
        "response": data,
    }


def create_charge_item(
    env: TestEnv,
    rec: CaseRecorder,
    encounter_no: str,
    *,
    item_name: str = "胸部CT平扫",
    item_code: str = "IMG_CT_CHEST",
    unit_price: float = 280.0,
    tag: str = "CHG",
) -> str:
    body = {
        "encounter_no": encounter_no,
        "item_name": item_name,
        "item_code": item_code,
        "category": "甲类",
        "quantity": 1,
        "unit_price": unit_price,
    }
    resp = env.client.post(
        "/api/v1/clinical/billing/charges",
        token=env.tokens["frontdesk"],
        json_body=body,
    )
    rec.require(
        resp.status == 201 and isinstance(resp.data, dict),
        f"前置：补录 {tag} 待结算费用项",
        resp.brief(),
    )
    data = as_dict(resp)
    charge_no = str(data.get("charge_no") or "")
    rec.require(bool(charge_no), f"前置：{tag} 返回 charge_no", resp.brief())
    return charge_no


def settle_once(
    env: TestEnv,
    rec: CaseRecorder,
    encounter_no: str,
    *,
    idempotency_key: Optional[str] = None,
    desc: str = "前置：完成单线程结算",
) -> HttpResult:
    body: Dict[str, Any] = {"encounter_no": encounter_no, "hospital_level": "三级"}
    headers: Dict[str, str] = {}
    if idempotency_key:
        body["idempotency_key"] = idempotency_key
        headers["Idempotency-Key"] = idempotency_key
    resp = env.client.post(
        "/api/v1/clinical/billing/settle",
        token=env.tokens["frontdesk"],
        json_body=body,
        headers=headers,
    )
    rec.require(resp.status in (200, 201), desc, resp.brief())
    return resp


def create_medication_order(
    env: TestEnv,
    rec: CaseRecorder,
    order_no_case: str,
    encounter_no: str,
    *,
    doctor_token_key: str,
    item_code: str,
    item_name: str,
    dosage: str,
    frequency: str,
    route: str,
    order_kind: Optional[str] = None,
    days: Optional[int] = None,
    extra: Optional[Dict[str, Any]] = None,
) -> str:
    body: Dict[str, Any] = {
        "encounter_no": encounter_no,
        "order_type": "MEDICATION",
        "item_code": item_code,
        "item_name": item_name,
        "dosage": dosage,
        "frequency": frequency,
        "route": route,
        "quantity": 1,
        "sign": True,
    }
    if order_kind:
        body["order_kind"] = order_kind
    if days is not None:
        body["days"] = days
    if extra:
        body.update(extra)
    resp = env.client.post(
        "/api/v1/clinical/orders",
        token=env.tokens[doctor_token_key],
        json_body=body,
    )
    rec.require(
        resp.status == 201 and isinstance(resp.data, dict),
        f"前置：开立 {order_no_case} 药品医嘱",
        resp.brief(),
    )
    order_no = extract_order_no(resp.data)
    rec.require(bool(order_no), f"前置：{order_no_case} 返回 order_no", resp.brief())
    return order_no


def review_order(
    env: TestEnv,
    rec: CaseRecorder,
    order_no: str,
    *,
    desc: str = "前置：药师审方通过",
) -> None:
    resp = env.client.post(
        f"/api/v1/clinical/pharmacy/{urllib.parse.quote(order_no)}/review",
        token=env.tokens["pharmacist"],
        json_body={"approved": True, "note": "压测审方通过"},
    )
    rec.require(resp.status == 200, desc, resp.brief())


def dispense_once(
    env: TestEnv,
    rec: CaseRecorder,
    order_no: str,
    *,
    desc: str = "前置：药房按 FEFO 发药",
    store_code: Optional[str] = None,
) -> Tuple[HttpResult, str]:
    body: Dict[str, Any] = {"note": "压测前置发药"}
    if store_code:
        body["store_code"] = store_code
    resp = env.client.post(
        f"/api/v1/clinical/pharmacy/{urllib.parse.quote(order_no)}/dispense",
        token=env.tokens["pharmacist"],
        json_body=body,
    )
    rec.require(
        resp.status == 200 and isinstance(resp.data, dict),
        desc,
        resp.brief(),
    )
    data = as_dict(resp)
    disp = data.get("dispense") if isinstance(data.get("dispense"), dict) else {}
    batch_no = str(data.get("batch_no") or disp.get("batch_no") or "")
    rec.require(bool(batch_no), "前置：发药响应返回真实批次号 batch_no", resp.brief())
    return resp, batch_no


def fetch_charge_status(
    env: TestEnv, encounter_no: str, charge_no: str
) -> Tuple[Optional[Dict[str, Any]], HttpResult]:
    resp = env.client.get(
        url_with(
            "/api/v1/clinical/billing/charges",
            {"encounter_no": encounter_no, "limit": 100},
        ),
        token=env.tokens["frontdesk"],
    )
    rows = as_list(as_dict(resp).get("results"))
    for row in rows:
        if isinstance(row, dict) and str(row.get("charge_no") or "") == charge_no:
            return row, resp
    return None, resp


def fetch_order_charge(
    env: TestEnv, encounter_no: str, order_no: str
) -> Tuple[Optional[Dict[str, Any]], HttpResult]:
    """查询医嘱自动生成的关联费用项（用于 C09 发药 vs 退费交叉竞争）。"""
    resp = env.client.get(
        url_with(
            "/api/v1/clinical/billing/charges",
            {"encounter_no": encounter_no, "limit": 100},
        ),
        token=env.tokens["frontdesk"],
    )
    rows = as_list(as_dict(resp).get("results"))
    for row in rows:
        if isinstance(row, dict) and str(row.get("order_no") or "") == order_no:
            return row, resp
    return None, resp


def parse_iso_datetime(value: Any) -> Optional[datetime]:
    """解析 API 返回的 ISO8601 时间字符串，统一为 UTC aware datetime。"""
    text = str(value or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def select_first_due_plan(
    plans: Sequence[Any],
) -> Tuple[Optional[Dict[str, Any]], Optional[datetime]]:
    """
    从护士校对的执行计划中选取“当前执行时间窗口内的首个即期计划”：
      - 仅考虑 status=PENDING 且带 plan_no 的计划；
      - 按 scheduled_at 升序、plan_no 次序取最早一条。
    """
    pending: List[Tuple[datetime, str, Dict[str, Any]]] = []
    fallback: List[Tuple[str, Dict[str, Any]]] = []
    for raw in plans:
        if not isinstance(raw, dict):
            continue
        plan_no = str(raw.get("plan_no") or "")
        if not plan_no or raw.get("status") != "PENDING":
            continue
        scheduled = parse_iso_datetime(raw.get("scheduled_at"))
        if scheduled is None:
            fallback.append((plan_no, raw))
            continue
        pending.append((scheduled, plan_no, raw))
    if pending:
        pending.sort(key=lambda item: (item[0], item[1]))
        scheduled, _plan_no, row = pending[0]
        return row, scheduled
    if fallback:
        fallback.sort(key=lambda item: item[0])
        return fallback[0][1], None
    return None, None


# ===========================================================================
# C01 · 自助机高并发抢号防超卖
# ===========================================================================
def case_c01(env: TestEnv, rec: CaseRecorder) -> None:
    client = env.client
    public = client.get(
        url_with(
            "/api/v1/clinical/public/schedules",
            {"date": env.today, "limit": 500},
        )
    )
    rec.require(
        public.status == 200 and isinstance(public.data, dict),
        "GET /clinical/public/schedules 公开排班查询成功",
        public.brief(),
    )
    rows = as_list(as_dict(public).get("results")) or as_list(
        as_dict(public).get("schedules")
    )
    if not any(to_int(r.get("remaining_quota")) >= 5 for r in rows if isinstance(r, dict)):
        fallback = client.get(
            url_with("/api/v1/clinical/public/schedules", {"limit": 500})
        )
        if fallback.status == 200:
            rows = as_list(as_dict(fallback).get("results")) or as_list(
                as_dict(fallback).get("schedules")
            )

    candidates = [
        r
        for r in rows
        if isinstance(r, dict) and to_int(r.get("remaining_quota")) >= 5
    ]
    rec.require(
        bool(candidates),
        "存在剩余号源 >= 5 的活动排班",
        f"rows={len(rows)} candidates={len(candidates)}",
    )
    target = min(
        candidates,
        key=lambda r: (to_int(r.get("remaining_quota")), str(r.get("schedule_no") or "")),
    )
    schedule_no = str(target.get("schedule_no") or "")
    schedule_date = str(target.get("schedule_date") or env.today)
    department_code = str(target.get("department_code") or "")
    remaining_before = to_int(target.get("remaining_quota"))
    n = min(remaining_before + 10, 30)
    expected_success = min(remaining_before, n)
    rec.concurrency = n
    print(
        f"  [INFO] 选中排班 {schedule_no}({department_code}) 余号 R={remaining_before}，"
        f"并发 N={n}，期望成功={expected_success}",
        flush=True,
    )

    def worker(idx: int) -> HttpResult:
        tag = f"C01{env.run_tag}{idx:02d}"
        body = {
            "terminal_code": "KIOSK-01",
            "patient_no": f"K{tag}"[:64],
            "name": f"抢号压测{env.run_tag}-{idx:02d}"[:128],
            "gender": "M" if idx % 2 == 0 else "F",
            "birth_date": "1991-03-08",
            "id_card_masked": f"KO{tag}"[:64],
            "phone": env.phones.next(),
            "insurance_type": "SELF_PAY",
            "allergies_json": [],
            "schedule_no": schedule_no,
            "department_code": department_code,
            "chief_complaint": "C01 高并发抢号防超卖压测",
            "triage_level": 4,
        }
        return client.post(
            "/api/v1/clinical/kiosk/register", json_body=body
        )

    results, elapsed_ms = run_burst(n, worker)
    rec.elapsed_ms = elapsed_ms
    rec.status_dist = status_distribution(results)
    rec.server_errors_5xx = count_5xx(results)
    statuses = [r.status for r in results]
    success = statuses.count(201)
    reject_400 = statuses.count(400)
    other = [r for r in results if r.status not in (201, 400)]
    network = count_network_errors(results)

    rec.check(
        success == expected_success,
        f"抢号成功数精确等于 min(R,N)={expected_success}（0 超卖）",
        f"201×{success}，400×{reject_400}",
    )
    rec.check(
        reject_400 == n - expected_success and not other,
        f"号满请求全部优雅返回 400（共 {n - expected_success} 次）",
        f"400×{reject_400} 非预期={[(r.status, r.brief(80)) for r in other[:3]]}",
    )
    rec.check(
        rec.server_errors_5xx == 0 and network == 0,
        "0 次 HTTP 500 / 网络异常",
        f"5xx={rec.server_errors_5xx} network={network}",
    )

    ticket_nos = [
        extract_ticket_no(r.data)
        for r in results
        if r.status == 201
    ]
    unique_tickets = {t for t in ticket_nos if t}
    rec.check(
        len(ticket_nos) == success
        and len(unique_tickets) == success
        and all(bool(t) for t in ticket_nos),
        "所有成功返回 ticket_no 100% 唯一无重复",
        f"tickets={len(ticket_nos)} unique={len(unique_tickets)}",
    )

    verify = client.get(
        url_with(
            "/api/v1/clinical/public/schedules",
            {"date": schedule_date, "limit": 500},
        )
    )
    verify_rows = (
        as_list(as_dict(verify).get("results"))
        or as_list(as_dict(verify).get("schedules"))
        if verify.status == 200
        else []
    )
    after_row = next(
        (
            r
            for r in verify_rows
            if isinstance(r, dict) and str(r.get("schedule_no") or "") == schedule_no
        ),
        None,
    )
    if after_row is None:
        verify_all = client.get(
            url_with("/api/v1/clinical/public/schedules", {"limit": 500})
        )
        if verify_all.status == 200:
            verify_rows = as_list(as_dict(verify_all).get("results")) or as_list(
                as_dict(verify_all).get("schedules")
            )
            after_row = next(
                (
                    r
                    for r in verify_rows
                    if isinstance(r, dict)
                    and str(r.get("schedule_no") or "") == schedule_no
                ),
                None,
            )
    remaining_after = (
        to_int(after_row.get("remaining_quota")) if isinstance(after_row, dict) else -1
    )
    expected_after = remaining_before - expected_success
    rec.check(
        after_row is not None
        and remaining_after == expected_after
        and remaining_after >= 0,
        "复查询排班剩余号源精确扣减且无超卖",
        f"R={remaining_before} -> after={remaining_after} expected={expected_after}",
    )
    rec.metrics.update(
        {
            "schedule_no": schedule_no,
            "R": remaining_before,
            "N": n,
            "expected_success": expected_success,
            "remaining_after": remaining_after,
            "unique_tickets": len(unique_tickets),
        }
    )
    rec.key_metrics = (
        f"R={remaining_before}, N={n}, 余号={remaining_after}, "
        f"ticket唯一={len(unique_tickets)}/{success}"
    )


# ===========================================================================
# C02 · 门诊医生高并发抢叫号防双接诊
# ===========================================================================
def case_c02(env: TestEnv, rec: CaseRecorder) -> None:
    client = env.client
    n = 12
    rec.concurrency = n
    department = f"RC{env.run_tag}"[:32]
    enc = create_triage(
        env,
        rec,
        "C02",
        idx=0,
        department=department,
        encounter_type="OPD",
        chief_complaint="C02 候诊叫号并发抢号压测",
    )
    encounter_no = enc["encounter_no"]

    qresp = client.get(
        url_with(
            "/api/v1/clinical/queue",
            {"encounter_no": encounter_no, "limit": 10},
        ),
        token=env.tokens["frontdesk"],
    )
    rec.require(
        qresp.status == 200 and isinstance(qresp.data, dict),
        "前置：查询 C02 候诊票成功",
        qresp.brief(),
    )
    tickets = as_list(as_dict(qresp).get("results"))
    rec.require(bool(tickets), "前置：C02 生成 WAITING 候诊票", qresp.brief())
    expected_ticket = str(tickets[0].get("ticket_no") or "")
    rec.require(
        bool(expected_ticket) and tickets[0].get("status") == "WAITING",
        "前置：候诊票初始为 WAITING",
        f"ticket_no={expected_ticket} status={tickets[0].get('status')}",
    )

    def worker(_idx: int) -> HttpResult:
        return client.post(
            "/api/v1/clinical/queue/call-next",
            token=env.tokens["outpatientdoc"],
            json_body={"department_code": department},
        )

    results, elapsed_ms = run_burst(n, worker)
    rec.elapsed_ms = elapsed_ms
    rec.status_dist = status_distribution(results)
    rec.server_errors_5xx = count_5xx(results)
    statuses = [r.status for r in results]
    success = sum(1 for s in statuses if 200 <= s < 300)
    reject_4xx = sum(1 for s in statuses if 400 <= s < 500)
    network = count_network_errors(results)

    won_tickets = [
        extract_ticket_no(r.data)
        for r in results
        if 200 <= r.status < 300
    ]
    rec.check(
        success == 1,
        "同一候诊票最多被 1 个请求抢到（绝无双医生叫号）",
        f"success={success} won={won_tickets}",
    )
    rec.check(
        bool(won_tickets) and won_tickets[0] == expected_ticket,
        "抢到的候诊票号与预期唯一候诊票一致",
        f"expected={expected_ticket} got={won_tickets}",
    )
    rec.check(
        reject_4xx == n - success and network == 0,
        "其余请求全部优雅拒绝（4xx）且无网络异常",
        f"4xx×{reject_4xx} distribution={dist_text(rec.status_dist)}",
    )
    rec.check(
        rec.server_errors_5xx == 0,
        "0 次 HTTP 500",
        f"5xx={rec.server_errors_5xx}",
    )

    qafter = client.get(
        url_with(
            "/api/v1/clinical/queue",
            {"encounter_no": encounter_no, "limit": 10},
        ),
        token=env.tokens["frontdesk"],
    )
    after_rows = as_list(as_dict(qafter).get("results"))
    row = next(
        (
            r
            for r in after_rows
            if isinstance(r, dict) and str(r.get("ticket_no") or "") == expected_ticket
        ),
        None,
    )
    rec.check(
        qafter.status == 200
        and isinstance(row, dict)
        and row.get("status") == "CALLED"
        and to_int(row.get("call_count")) == 1,
        "候诊票最终状态 CALLED 且 call_count 精确为 1",
        f"status={row.get('status') if isinstance(row, dict) else None} "
        f"call_count={row.get('call_count') if isinstance(row, dict) else None}",
    )
    rec.metrics.update(
        {
            "department": department,
            "ticket_no": expected_ticket,
            "success": success,
            "rejects": reject_4xx,
        }
    )
    rec.key_metrics = (
        f"叫号成功=1, 拦截={reject_4xx}, ticket={expected_ticket}, call_count=1"
    )


# ===========================================================================
# C03 · 药房高并发发药防双发与防负库存
# ===========================================================================
def fetch_aspirin_batches(
    env: TestEnv, rec: CaseRecorder, desc: str
) -> Dict[str, Dict[str, Any]]:
    resp = env.client.get(
        url_with(
            "/api/v1/clinical/pharmacy/batches",
            {
                "drug_code": "ASPIRIN",
                "store_code": "OPD_PHARM",
                "active": "true",
                "limit": 500,
            },
        ),
        token=env.tokens["pharmacist"],
    )
    rec.require(
        resp.status == 200 and isinstance(resp.data, dict),
        desc,
        resp.brief(),
    )
    rows = as_list(as_dict(resp).get("results"))
    mapping: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        if isinstance(row, dict) and row.get("batch_no"):
            mapping[str(row["batch_no"])] = row
    return mapping


def case_c03(env: TestEnv, rec: CaseRecorder) -> None:
    client = env.client
    n = 12
    rec.concurrency = n
    enc = create_triage(
        env,
        rec,
        "C03",
        idx=0,
        department="CARDIO",
        encounter_type="OPD",
        chief_complaint="C03 药房并发发药压测",
    )
    encounter_no = enc["encounter_no"]
    charge_no = create_charge_item(
        env,
        rec,
        encounter_no,
        item_name="胸部CT平扫",
        item_code="IMG_CT_CHEST",
        unit_price=280.0,
        tag="C03",
    )
    order_no = create_medication_order(
        env,
        rec,
        "C03-ASPIRIN",
        encounter_no,
        doctor_token_key="outpatientdoc",
        item_code="ASPIRIN",
        item_name="阿司匹林肠溶片",
        dosage="100mg",
        frequency="qd",
        route="po",
    )
    review_order(env, rec, order_no, desc="前置：C03 药师审方通过")
    settle_resp = settle_once(
        env, rec, encounter_no, desc="前置：C03 门诊处方缴费结算"
    )
    rec.require(
        bool(extract_settle_no(settle_resp.data))
        or settle_resp.status in (200, 201),
        "前置：C03 结算成功",
        settle_resp.brief(),
    )

    c_row, c_resp = fetch_charge_status(env, encounter_no, charge_no)
    rec.require(
        c_row is not None and c_row.get("status") == "SETTLED",
        "前置：C03 费用项已进入 SETTLED",
        f"status={c_row.get('status') if c_row else None} {c_resp.brief(120)}",
    )

    before = fetch_aspirin_batches(env, rec, "前置：读取发药前 ASPIRIN 批次库存")
    valid_before = [
        r
        for r in before.values()
        if r.get("is_active")
        and not r.get("is_expired")
        and to_int(r.get("available_qty")) >= 1
    ]
    valid_before.sort(
        key=lambda r: (str(r.get("expiry_date") or ""), to_int(r.get("id")))
    )
    expected_batch = (
        str(valid_before[0].get("batch_no") or "") if valid_before else ""
    )
    rec.require(
        bool(expected_batch),
        "前置：存在可用 ASPIRIN FEFO 批次",
        f"batches={len(before)}",
    )

    def worker(_idx: int) -> HttpResult:
        return client.post(
            f"/api/v1/clinical/pharmacy/{urllib.parse.quote(order_no)}/dispense",
            token=env.tokens["pharmacist"],
            json_body={"note": "C03 12 路并发发药压测"},
        )

    results, elapsed_ms = run_burst(n, worker)
    rec.elapsed_ms = elapsed_ms
    rec.status_dist = status_distribution(results)
    rec.server_errors_5xx = count_5xx(results)
    statuses = [r.status for r in results]
    success = statuses.count(200)
    reject_400 = statuses.count(400)
    network = count_network_errors(results)

    rec.check(
        success == 1,
        "12 并发发药精确只有 1 次成功 (200)",
        f"200×{success}, 400×{reject_400}",
    )
    rec.check(
        reject_400 == n - 1,
        f"其余 {n - 1} 次全部优雅拒绝 (400)",
        f"400×{reject_400} distribution={dist_text(rec.status_dist)}",
    )
    rec.check(
        rec.server_errors_5xx == 0 and network == 0,
        "0 次 HTTP 500 / 网络异常",
        f"5xx={rec.server_errors_5xx} network={network}",
    )

    after = fetch_aspirin_batches(env, rec, "复查询发药后 ASPIRIN 批次库存")
    all_batches = set(before) | set(after)
    deltas: Dict[str, int] = {}
    for batch_no in all_batches:
        q0 = to_int((before.get(batch_no) or {}).get("available_qty"))
        q1 = to_int((after.get(batch_no) or {}).get("available_qty"))
        deltas[batch_no] = q1 - q0
    changed = {k: v for k, v in deltas.items() if v != 0}
    total_delta = sum(deltas.values())
    negative = [
        k
        for k in after
        if to_int((after.get(k) or {}).get("available_qty")) < 0
    ]
    rec.check(
        total_delta == -1 and len(changed) == 1 and list(changed.values())[0] == -1,
        "对应批次库存精确只扣减 1 次（无重复扣减）",
        f"total_delta={total_delta} changed={changed}",
    )
    rec.check(
        changed.get(expected_batch) == -1,
        "扣减命中的批次为 FEFO 预期批次",
        f"expected={expected_batch} changed={changed}",
    )
    rec.check(
        not negative,
        "发药后所有批次均无负库存",
        f"negative={negative}",
    )

    order_check = client.get(
        f"/api/v1/clinical/orders/{urllib.parse.quote(order_no)}",
        token=env.tokens["pharmacist"],
    )
    rec.check(
        order_check.status == 200
        and as_dict(order_check).get("status") == "DISPENSED",
        "医嘱最终状态为 DISPENSED",
        f"status={as_dict(order_check).get('status')}",
    )
    batch_qty_before = to_int((before.get(expected_batch) or {}).get("available_qty"))
    batch_qty_after = to_int((after.get(expected_batch) or {}).get("available_qty"))
    rec.metrics.update(
        {
            "order_no": order_no,
            "batch_no": expected_batch,
            "qty_before": batch_qty_before,
            "qty_after": batch_qty_after,
        }
    )
    rec.key_metrics = (
        f"200×1/400×{reject_400}, batch={expected_batch} "
        f"{batch_qty_before}->{batch_qty_after}"
    )


# ===========================================================================
# C04 · 住院护士高并发重复扫码给药防双给药
# ===========================================================================
def case_c04(env: TestEnv, rec: CaseRecorder) -> None:
    client = env.client
    n = 12
    rec.concurrency = n
    enc = create_triage(
        env,
        rec,
        "C04",
        idx=0,
        department="CARDIO",
        encounter_type="IPD",
        insurance_type="EMPLOYEE",
        chief_complaint="C04 住院护士并发执行计划防双给药压测",
    )
    patient_no = str(enc["patient_no"])
    enc_no = enc["encounter_no"]
    order_no = create_medication_order(
        env,
        rec,
        "C04-CEFTRIAXONE",
        enc_no,
        doctor_token_key="inpatientdoc",
        item_code="CEFTRIAXONE",
        item_name="注射用头孢曲松钠",
        dosage="2.0g",
        frequency="Q4H",
        route="静滴",
        order_kind="LONG",
        days=2,
        extra={"priority": "ROUTINE"},
    )
    review_order(env, rec, order_no, desc="前置：C04 住院药师审方通过")
    _disp_resp, batch_no = dispense_once(
        env,
        rec,
        order_no,
        desc="前置：C04 住院药房 IPD_PHARM 发药",
        store_code="IPD_PHARM",
    )

    verify_resp = client.post(
        f"/api/v1/clinical/orders/{urllib.parse.quote(order_no)}/verify",
        token=env.tokens["nurse"],
        json_body={},
    )
    rec.require(
        verify_resp.status == 200 and isinstance(verify_resp.data, dict),
        "前置：护士校对立嘱拆执行计划",
        verify_resp.brief(),
    )
    plans = as_list(as_dict(verify_resp).get("plans"))
    selected_plan, selected_due = select_first_due_plan(plans)
    rec.require(
        isinstance(selected_plan, dict) and bool(selected_plan.get("plan_no")),
        "前置：校对返回 PENDING 执行计划",
        f"plans={len(plans)} pending={sum(1 for p in plans if isinstance(p, dict) and p.get('status') == 'PENDING')}",
    )
    plan_no = str(selected_plan.get("plan_no") or "")
    now_utc = datetime.now(timezone.utc)
    due_window_ok = (
        selected_due is not None
        and (now_utc - timedelta(minutes=30))
        <= selected_due
        <= (now_utc + timedelta(minutes=15))
    )
    rec.require(
        due_window_ok,
        "前置：所选执行计划位于当前执行时间窗口内（首个即期计划）",
        f"plan_no={plan_no} scheduled_at={selected_plan.get('scheduled_at')} now={now_utc.isoformat()}",
    )

    def worker(_idx: int) -> HttpResult:
        return client.post(
            f"/api/v1/clinical/execution-plans/{urllib.parse.quote(plan_no)}/execute",
            token=env.tokens["nurse"],
            json_body={
                "batch_no": batch_no,
                "patient_no": patient_no,
                "scanned_patient_no": patient_no,
                "dose_given": "2.0g",
                "route": "静滴",
                "verification_note": "五查八对：患者/床号/药名/剂量/途径/时间/批号/效期核对无误",
                "note": "C04 12 路并发扫码给药压测",
            },
        )

    results, elapsed_ms = run_burst(n, worker)
    rec.elapsed_ms = elapsed_ms
    rec.status_dist = status_distribution(results)
    rec.server_errors_5xx = count_5xx(results)
    statuses = [r.status for r in results]
    success = statuses.count(201)
    reject_400 = statuses.count(400)
    network = count_network_errors(results)

    rec.check(
        success == 1,
        "12 并发执行计划精确只有 1 次成功 (201)",
        f"201×{success}, 400×{reject_400}",
    )
    rec.check(
        reject_400 == n - 1,
        f"其余 {n - 1} 次重复给药全部优雅拒绝 (400)",
        f"400×{reject_400} distribution={dist_text(rec.status_dist)}",
    )
    rec.check(
        rec.server_errors_5xx == 0 and network == 0,
        "0 次 HTTP 500 / 网络异常（杜绝高并发重复给药）",
        f"5xx={rec.server_errors_5xx} network={network}",
    )

    plans_after_resp = client.get(
        url_with(
            "/api/v1/clinical/execution-plans",
            {"order_no": order_no, "limit": 100},
        ),
        token=env.tokens["nurse"],
    )
    plan_rows = as_list(as_dict(plans_after_resp).get("results"))
    executed = [
        r
        for r in plan_rows
        if isinstance(r, dict)
        and r.get("order_no") == order_no
        and r.get("status") == "EXECUTED"
    ]
    target_row = next(
        (
            r
            for r in plan_rows
            if isinstance(r, dict) and str(r.get("plan_no") or "") == plan_no
        ),
        None,
    )
    rec.check(
        plans_after_resp.status == 200
        and isinstance(target_row, dict)
        and target_row.get("status") == "EXECUTED"
        and len(executed) == 1,
        "目标执行计划状态 EXECUTED 且该医嘱仅 1 条计划被执行",
        f"plan_status={target_row.get('status') if isinstance(target_row, dict) else None} "
        f"executed={len(executed)}",
    )

    mar_resp = client.get(
        url_with(
            "/api/v1/clinical/nursing/mar",
            {"order_no": order_no, "limit": 100},
        ),
        token=env.tokens["nurse"],
    )
    mar_rows = [
        r
        for r in as_list(as_dict(mar_resp).get("results"))
        if isinstance(r, dict) and r.get("order_no") == order_no
    ]
    rec.check(
        mar_resp.status == 200 and len(mar_rows) == 1,
        "护士 MAR 给药记录精确仅生成 1 条（绝无重复给药）",
        f"mar_count={len(mar_rows)} api_count={as_dict(mar_resp).get('count')}",
    )
    rec.metrics.update(
        {
            "order_no": order_no,
            "plan_no": plan_no,
            "batch_no": batch_no,
            "patient_no": patient_no,
            "mar_count": len(mar_rows),
        }
    )
    rec.key_metrics = (
        f"201×1/400×{reject_400}, plan={plan_no}, MAR=1, batch={batch_no}"
    )


# ===========================================================================
# C05 · 住院高并发抢占同一空床
# ===========================================================================
def case_c05(env: TestEnv, rec: CaseRecorder) -> None:
    client = env.client
    n = 10
    rec.concurrency = n
    bed_code = f"STB{env.run_tag}"[:64]
    bed_resp = client.post(
        "/api/v1/clinical/beds",
        token=env.tokens["sysadmin"],
        json_body={
            "bed_code": bed_code,
            "department_code": "CARDIO",
            "ward_name": "压测病区",
            "room_no": "ST",
            "bed_type": "GENERAL",
            "status": "AVAILABLE",
        },
    )
    rec.require(
        bed_resp.status == 201 and isinstance(bed_resp.data, dict),
        "前置：创建独立 AVAILABLE 测试床位",
        bed_resp.brief(),
    )

    encounters: List[Dict[str, Any]] = []
    for i in range(n):
        encounters.append(
            create_triage(
                env,
                rec,
                "C05",
                idx=i,
                department="CARDIO",
                encounter_type="IPD",
                insurance_type="EMPLOYEE",
                chief_complaint=f"C05 抢占空床并发压测 #{i}",
            )
        )

    def worker(idx: int) -> HttpResult:
        return client.post(
            "/api/v1/clinical/beds/admit",
            token=env.tokens["inpatientdoc"],
            json_body={
                "encounter_no": encounters[idx]["encounter_no"],
                "bed_code": bed_code,
                "reason": f"C05 并发抢占空床 #{idx}",
            },
        )

    results, elapsed_ms = run_burst(n, worker)
    rec.elapsed_ms = elapsed_ms
    rec.status_dist = status_distribution(results)
    rec.server_errors_5xx = count_5xx(results)
    statuses = [r.status for r in results]
    success_indices = [i for i, s in enumerate(statuses) if s in (200, 201)]
    reject_indices = [i for i, s in enumerate(statuses) if s in (400, 409)]
    other_indices = [
        i for i, s in enumerate(statuses) if s not in (200, 201, 400, 409)
    ]
    network = count_network_errors(results)

    rec.check(
        len(success_indices) == 1,
        "同一空床并发抢占精确只有 1 名患者成功",
        f"成功={len(success_indices)} 分布={dist_text(rec.status_dist)}",
    )
    rec.check(
        len(reject_indices) == n - 1 and not other_indices,
        f"其余 {n - 1} 名患者全部优雅拒绝 (400/409)",
        f"400/409×{len(reject_indices)} 其他={[statuses[i] for i in other_indices]}",
    )
    rec.check(
        rec.server_errors_5xx == 0 and network == 0,
        "0 次 HTTP 500 / 网络异常",
        f"5xx={rec.server_errors_5xx} network={network}",
    )

    winner_idx = success_indices[0] if success_indices else -1
    winner_enc = (
        encounters[winner_idx]["encounter_no"] if winner_idx >= 0 else ""
    )
    bed_detail = client.get(
        f"/api/v1/clinical/beds/{urllib.parse.quote(bed_code)}",
        token=env.tokens["sysadmin"],
    )
    bed_data = as_dict(bed_detail)
    rec.check(
        bed_detail.status == 200
        and bed_data.get("status") == "OCCUPIED"
        and str(bed_data.get("current_encounter_no") or "") == winner_enc,
        "床位状态 OCCUPIED 且 current_encounter_no 指向唯一成功患者",
        f"status={bed_data.get('status')} current={bed_data.get('current_encounter_no')} "
        f"winner={winner_enc}",
    )

    winner_detail = client.get(
        f"/api/v1/clinical/encounters/{urllib.parse.quote(winner_enc)}",
        token=env.tokens["frontdesk"],
    ) if winner_enc else None
    winners_ok = (
        winner_detail is not None
        and winner_detail.status == 200
        and as_dict(winner_detail).get("status") == "ADMITTED"
        and str(as_dict(winner_detail).get("bed_code") or "") == bed_code
    )
    losers_ok = True
    loser_issue = ""
    for i, item in enumerate(encounters):
        if i == winner_idx:
            continue
        det = client.get(
            f"/api/v1/clinical/encounters/{urllib.parse.quote(item['encounter_no'])}",
            token=env.tokens["frontdesk"],
        )
        ddata = as_dict(det)
        if (
            det.status != 200
            or ddata.get("status") == "ADMITTED"
            or str(ddata.get("bed_code") or "")
        ):
            losers_ok = False
            loser_issue = (
                f"idx={i} status={ddata.get('status')} bed={ddata.get('bed_code')}"
            )
            break
    rec.check(
        winners_ok,
        "唯一成功患者就诊状态 ADMITTED 且占用目标床位",
        f"encounter={winner_enc} status={as_dict(winner_detail).get('status') if winner_detail else None} "
        f"bed={as_dict(winner_detail).get('bed_code') if winner_detail else None}",
    )
    rec.check(
        losers_ok,
        "其余 9 名患者均未被误办理入床",
        loser_issue or f"checked={n - 1}",
    )
    rec.metrics.update(
        {
            "bed_code": bed_code,
            "winner_index": winner_idx,
            "winner_encounter_no": winner_enc,
            "losers_clean": losers_ok,
        }
    )
    rec.key_metrics = (
        f"成功=1/拦截={len(reject_indices)}, bed={bed_code}, "
        f"winner={winner_enc[-12:] if winner_enc else '-'}"
    )


# ===========================================================================
# C06 · 财务医保高并发幂等结算 + 防双退费 + 防预交金透支 + 防重复日结
# ===========================================================================
def case_c06(env: TestEnv, rec: CaseRecorder) -> None:
    client = env.client
    n = 10
    rec.concurrency = f"{n}（4 子项）"
    total_elapsed = 0.0
    total_5xx = 0
    summaries: List[str] = []
    metrics: Dict[str, Any] = {}

    # ------------------------------------------------------------------
    # (a) 幂等结算：同一就诊 + 相同 idempotency_key，10 线程并发 settle
    # ------------------------------------------------------------------
    enc_a = create_triage(
        env,
        rec,
        "C06A",
        idx=0,
        department="CARDIO",
        encounter_type="OPD",
        chief_complaint="C06a 幂等结算并发压测",
    )
    enc_a_no = enc_a["encounter_no"]
    create_charge_item(
        env,
        rec,
        enc_a_no,
        item_name="C06a 胸部CT平扫",
        item_code="IMG_CT_CHEST",
        unit_price=280.0,
        tag="C06A",
    )
    idem_key = f"c06a-settle-{env.run_tag}"

    def worker_a(_idx: int) -> HttpResult:
        return client.post(
            "/api/v1/clinical/billing/settle",
            token=env.tokens["frontdesk"],
            json_body={
                "encounter_no": enc_a_no,
                "hospital_level": "三级",
                "idempotency_key": idem_key,
            },
            headers={"Idempotency-Key": idem_key},
        )

    res_a, el_a = run_burst(n, worker_a)
    total_elapsed += el_a
    dist_a = status_distribution(res_a)
    c5_a = count_5xx(res_a)
    total_5xx += c5_a
    ok_a = sum(1 for r in res_a if r.status in (200, 201))
    bad_a = [r for r in res_a if r.status not in (200, 201)]
    rec.check(
        ok_a == n,
        "(a) 相同 idempotency_key 的 10 并发结算全部不报错（2xx）",
        f"distribution={dist_text(dist_a)} bad={[(r.status, r.brief(80)) for r in bad_a[:3]]}",
    )
    rec.check(
        c5_a == 0 and count_network_errors(res_a) == 0,
        "(a) 幂等结算 0 次 HTTP 500 / 网络异常",
        f"5xx={c5_a} network={count_network_errors(res_a)}",
    )
    settle_nos_a = [
        extract_settle_no(r.data) for r in res_a if r.status in (200, 201)
    ]
    rec.check(
        len(set(settle_nos_a)) == 1 and all(bool(x) for x in settle_nos_a),
        "(a) 10 路幂等结算返回同一结算单号",
        f"distinct={sorted(set(settle_nos_a))}",
    )
    list_a = client.get(
        url_with(
            "/api/v1/clinical/billing/settlements",
            {"encounter_no": enc_a_no, "limit": 50},
        ),
        token=env.tokens["frontdesk"],
    )
    count_a = to_int(as_dict(list_a).get("count"), len(as_list(as_dict(list_a).get("results"))))
    rec.check(
        list_a.status == 200 and count_a == 1,
        "(a) 该就诊数据库仅生成 1 张结算单",
        f"settlements_count={count_a}",
    )
    summaries.append(f"a:2xx×{ok_a}/4xx×{n - ok_a}")
    metrics["settle_count"] = count_a

    # ------------------------------------------------------------------
    # (b) 防双退费：同一已结算费用项 10 线程并发 refund
    # ------------------------------------------------------------------
    enc_b = create_triage(
        env,
        rec,
        "C06B",
        idx=0,
        department="CARDIO",
        encounter_type="OPD",
        chief_complaint="C06b 并发防双退费压测",
    )
    enc_b_no = enc_b["encounter_no"]
    charge_b = create_charge_item(
        env,
        rec,
        enc_b_no,
        item_name="C06b 胸部CT平扫",
        item_code="IMG_CT_CHEST",
        unit_price=123.45,
        tag="C06B",
    )
    settle_once(
        env,
        rec,
        enc_b_no,
        idempotency_key=f"c06b-setup-{env.run_tag}",
        desc="前置：C06b 单线程结算",
    )
    charge_b_row, _ = fetch_charge_status(env, enc_b_no, charge_b)
    rec.require(
        charge_b_row is not None and charge_b_row.get("status") == "SETTLED",
        "前置：C06b 费用项已结算 SETTLED",
        f"status={charge_b_row.get('status') if charge_b_row else None}",
    )

    def worker_b(_idx: int) -> HttpResult:
        return client.post(
            "/api/v1/clinical/billing/refund",
            token=env.tokens["frontdesk"],
            json_body={
                "charge_no": charge_b,
                "reason": "C06b 10 路并发退费压测",
            },
        )

    res_b, el_b = run_burst(n, worker_b)
    total_elapsed += el_b
    dist_b = status_distribution(res_b)
    c5_b = count_5xx(res_b)
    total_5xx += c5_b
    ok_b = sum(1 for r in res_b if r.status in (200, 201))
    reject_b = sum(1 for r in res_b if r.status == 400)
    rec.check(
        ok_b == 1,
        "(b) 同一费用项 10 并发退费最多且精确 1 次成功",
        f"distribution={dist_text(dist_b)}",
    )
    rec.check(
        reject_b == n - 1,
        f"(b) 其余 {n - 1} 次双退费全部优雅返回 400",
        f"400×{reject_b} distribution={dist_text(dist_b)}",
    )
    rec.check(
        c5_b == 0 and count_network_errors(res_b) == 0,
        "(b) 并发退费 0 次 HTTP 500 / 网络异常",
        f"5xx={c5_b} network={count_network_errors(res_b)}",
    )
    charge_b_after, _ = fetch_charge_status(env, enc_b_no, charge_b)
    rec.check(
        charge_b_after is not None
        and charge_b_after.get("status") == "REFUNDED"
        and ok_b == 1,
        "(b) 费用项最终状态 REFUNDED（仅冲正 1 次）",
        f"status={charge_b_after.get('status') if charge_b_after else None}",
    )
    summaries.append(f"b:200×{ok_b}/400×{reject_b}")
    metrics["refund_success"] = ok_b

    # ------------------------------------------------------------------
    # (c) 防预交金透支：充值 100 元，10 线程并发各退 40 元（总申请 400）
    # ------------------------------------------------------------------
    enc_c = create_triage(
        env,
        rec,
        "C06C",
        idx=0,
        department="CARDIO",
        encounter_type="IPD",
        insurance_type="EMPLOYEE",
        chief_complaint="C06c 预交金并发防透支压测",
    )
    enc_c_no = enc_c["encounter_no"]
    dep_resp = client.post(
        "/api/v1/clinical/billing/deposits",
        token=env.tokens["frontdesk"],
        json_body={
            "encounter_no": enc_c_no,
            "tx_type": "DEPOSIT",
            "amount": 100.00,
            "payment_method": "CASH",
            "remark": "C06c 预交金充值 100 元",
        },
    )
    rec.require(
        dep_resp.status == 201 and isinstance(dep_resp.data, dict),
        "前置：C06c 住院预交金充值 100.00 元",
        dep_resp.brief(),
    )

    def worker_c(_idx: int) -> HttpResult:
        return client.post(
            "/api/v1/clinical/billing/deposits",
            token=env.tokens["frontdesk"],
            json_body={
                "encounter_no": enc_c_no,
                "tx_type": "REFUND",
                "amount": 40.00,
                "payment_method": "CASH",
                "remark": "C06c 并发退款 40 元",
            },
        )

    res_c, el_c = run_burst(n, worker_c)
    total_elapsed += el_c
    dist_c = status_distribution(res_c)
    c5_c = count_5xx(res_c)
    total_5xx += c5_c
    ok_c = sum(1 for r in res_c if r.status == 201)
    reject_c = sum(1 for r in res_c if r.status == 400)
    rec.check(
        ok_c <= 2,
        "(c) 10 路并发各退 40 元（总申请 400>余额 100）至多 2 次成功",
        f"201×{ok_c} distribution={dist_text(dist_c)}",
    )
    rec.check(
        reject_c == n - ok_c,
        "(c) 超额退款请求全部优雅返回 400",
        f"400×{reject_c} distribution={dist_text(dist_c)}",
    )
    rec.check(
        c5_c == 0 and count_network_errors(res_c) == 0,
        "(c) 预交金并发退款 0 次 HTTP 500 / 网络异常",
        f"5xx={c5_c} network={count_network_errors(res_c)}",
    )

    ledgers_resp = client.get(
        url_with(
            "/api/v1/clinical/billing/deposits",
            {"encounter_no": enc_c_no, "limit": 100},
        ),
        token=env.tokens["frontdesk"],
    )
    ledger_rows = as_list(as_dict(ledgers_resp).get("results"))
    deposits_sum = sum(
        float(r.get("amount") or 0)
        for r in ledger_rows
        if isinstance(r, dict) and r.get("tx_type") == "DEPOSIT"
    )
    outflows_sum = sum(
        float(r.get("amount") or 0)
        for r in ledger_rows
        if isinstance(r, dict) and r.get("tx_type") in ("REFUND", "DEDUCT")
    )
    balance = round(deposits_sum - outflows_sum, 2)
    expected_balance = round(100.00 - 40.00 * ok_c, 2)
    refund_row_count = sum(
        1
        for r in ledger_rows
        if isinstance(r, dict) and r.get("tx_type") == "REFUND"
    )
    rec.check(
        balance >= 0.0 and abs(balance - expected_balance) < 0.005,
        "(c) 最终预交金余额 >= 0.00 且与成功退款次数精确一致（绝不透支为负）",
        f"balance={balance} expected={expected_balance} "
        f"deposits={round(deposits_sum, 2)} refunds={round(outflows_sum, 2)}",
    )
    rec.check(
        ledgers_resp.status == 200 and refund_row_count == ok_c,
        "(c) 预交金流水记录的退款笔数与成功响应数一致",
        f"refund_rows={refund_row_count} success={ok_c}",
    )
    summaries.append(f"c:201×{ok_c}/400×{reject_c}/余额{balance:.2f}")
    metrics.update(
        {
            "deposit_balance": balance,
            "deposit_refund_success": ok_c,
            "deposit_refund_rows": refund_row_count,
        }
    )

    # ------------------------------------------------------------------
    # (d) 防重复个人日结：同一收费员 10 线程并发 daily-settlement
    # ------------------------------------------------------------------
    def worker_d(_idx: int) -> HttpResult:
        return client.post(
            "/api/v1/clinical/billing/daily-settlement",
            token=env.tokens["frontdesk"],
            json_body={"shift_date": env.today},
        )

    res_d, el_d = run_burst(n, worker_d)
    total_elapsed += el_d
    dist_d = status_distribution(res_d)
    c5_d = count_5xx(res_d)
    total_5xx += c5_d
    ok_d = sum(1 for r in res_d if r.status == 201)
    reject_d = sum(1 for r in res_d if r.status == 400)
    other_d = [r for r in res_d if r.status not in (201, 400)]
    rec.check(
        ok_d <= 1,
        "(d) 10 并发个人日结至多 1 次新建成功",
        f"distribution={dist_text(dist_d)}",
    )
    rec.check(
        reject_d == n - ok_d and not other_d,
        "(d) 其余请求全部安全拒绝 (400)（若当日已封账则全部拒绝）",
        f"400×{reject_d} other={[(r.status, r.brief(80)) for r in other_d[:3]]}",
    )
    rec.check(
        c5_d == 0 and count_network_errors(res_d) == 0,
        "(d) 并发个人日结 0 次 HTTP 500 / 网络异常",
        f"5xx={c5_d} network={count_network_errors(res_d)}",
    )

    daily_resp = client.get(
        url_with(
            "/api/v1/clinical/billing/daily-settlements",
            {"shift_date": env.today, "limit": 50},
        ),
        token=env.tokens["frontdesk"],
    )
    daily_rows = as_list(as_dict(daily_resp).get("results"))
    daily_count = to_int(
        as_dict(daily_resp).get("count"), len(daily_rows)
    )
    rec.check(
        daily_resp.status == 200 and daily_count == 1,
        "(d) 当日该收费员数据库个人日结记录数精确为 1",
        f"count={daily_count} rows={len(daily_rows)} shift_date={env.today}",
    )

    # ------------------------------------------------------------------
    # (d-2) 封账截止验证：日结封账后再次发起当日日结必须被拦截（严禁静默覆盖）
    #       （因此前 3 项 a/b/c 必须在 (d) 之前完成，确保先完成交易再封账）
    # ------------------------------------------------------------------
    close_probe = client.post(
        "/api/v1/clinical/billing/daily-settlement",
        token=env.tokens["frontdesk"],
        json_body={"shift_date": env.today},
    )
    total_5xx += count_5xx([close_probe])
    probe_code = str(as_dict(close_probe).get("code") or "")
    rec.check(
        close_probe.status in (400, 403, 409),
        "(d-2) 日结封账截止生效：封账后重复日结被优雅拦截（400/403/409）",
        f"status={close_probe.status} code={probe_code} {close_probe.brief(120)}",
    )
    rec.check(
        close_probe.status < 500 and count_network_errors([close_probe]) == 0,
        "(d-2) 封账截止校验请求 0 次 HTTP 500 / 网络异常",
        f"5xx={count_5xx([close_probe])} network={count_network_errors([close_probe])}",
    )
    # 校验完封账截止后，由系统管理员显式解封当日收费员班次，避免阻塞后续用例（如 C09 交叉竞争）
    frontdesk_cashier_id = (
        daily_rows[0].get("cashier") or daily_rows[0].get("cashier_id")
        if daily_rows and isinstance(daily_rows[0], dict)
        else None
    )
    reopen_body: Dict[str, Any] = {"shift_date": env.today, "reopen": True}
    if frontdesk_cashier_id is not None:
        reopen_body["cashier_id"] = frontdesk_cashier_id
    reopen_resp = client.post(
        "/api/v1/clinical/billing/daily-settlement",
        token=env.tokens["sysadmin"],
        json_body=reopen_body,
    )
    total_5xx += count_5xx([reopen_resp])
    rec.check(
        reopen_resp.status == 201 and as_dict(reopen_resp).get("is_finalized") is False,
        "(d-3) 系统管理员显式 reopen 解封班次成功（恢复后续用例结算能力）",
        reopen_resp.brief(120),
    )
    summaries.append(f"d:201×{ok_d}/400×{reject_d}/记录数{daily_count}")
    metrics.update(
        {
            "daily_new_success": ok_d,
            "daily_reject": reject_d,
            "daily_record_count": daily_count,
            "close_probe_status": close_probe.status,
            "close_probe_code": probe_code,
        }
    )

    rec.elapsed_ms = round(total_elapsed, 2)
    rec.server_errors_5xx = total_5xx
    rec.status_summary = "; ".join(summaries)
    rec.metrics.update(metrics)
    rec.key_metrics = "; ".join(summaries)


# ===========================================================================
# C07 · 等保审计哈希链高并发写入完整性压测
# ===========================================================================
def call_audit_verify(env: TestEnv) -> Tuple[str, str, HttpResult]:
    """优先 GET /api/v1/audit/verify，兼容回退到既有安全审计校验端点。"""
    attempts: List[Tuple[str, str, Optional[Dict[str, Any]]]] = [
        ("GET", "/api/v1/audit/verify", None),
        ("GET", "/api/v1/security/audit-logs/verify", None),
        ("POST", "/api/v1/security/audit-logs/verify", {"limit": 50000}),
    ]
    last: Tuple[str, str, HttpResult] = ("", "", HttpResult(0, {}, b"", 0, "", ""))
    for method, path, body in attempts:
        resp = env.client.request(
            method,
            path,
            token=env.tokens["sysadmin"],
            json_body=body,
        )
        last = (method, path, resp)
        if resp.status in (404, 405):
            continue
        if resp.status in (200, 201) and not isinstance(resp.data, dict):
            # 防止 SPA/HTML 回退误判为成功
            continue
        return last
    return last


def case_c07(env: TestEnv, rec: CaseRecorder) -> None:
    client = env.client
    n = 24
    rec.concurrency = n
    cohort_resp = client.post(
        "/api/v1/research/cohorts",
        token=env.tokens["researcher"],
        json_body={
            "name": f"C07 审计链并发压测队列-{env.run_tag}",
            "description": "C07 等保审计哈希链高并发写入压测",
            "condition_tree": {},
        },
    )
    rec.require(
        cohort_resp.status == 201 and isinstance(cohort_resp.data, dict),
        "前置：创建 C07 科研队列（用于科研导出审计写入）",
        cohort_resp.brief(),
    )
    cohort_no = str(as_dict(cohort_resp).get("cohort_no") or "")
    rec.require(
        bool(cohort_no),
        "前置：科研队列返回 cohort_no",
        cohort_resp.brief(),
    )

    credentials = env.credentials or [("sysadmin", "DawnHis@2026")]
    bg_tokens = [
        env.tokens.get("sysadmin", ""),
        env.tokens.get("outpatientdoc", ""),
        env.tokens.get("inpatientdoc", ""),
        env.tokens.get("nurse", ""),
        env.tokens.get("secauditor", ""),
    ]
    barrier = threading.Barrier(n)
    worker_outputs: List[List[Tuple[str, Optional[HttpResult], set, str]]] = [
        [] for _ in range(n)
    ]

    def worker(idx: int) -> None:
        local: List[Tuple[str, Optional[HttpResult], set, str]] = []
        try:
            barrier.wait(timeout=20.0)
        except Exception as exc:  # noqa: BLE001
            worker_outputs[idx] = [
                ("barrier", None, set(), f"BarrierError: {exc}")
            ]
            return
        try:
            # 第一波：24 路并发写审计链（12 破窗调阅 + 12 科研导出请求）
            if idx % 2 == 0:
                r = client.post(
                    "/api/v1/security/break-glass",
                    token=bg_tokens[idx % len(bg_tokens)],
                    json_body={
                        "patient_id": f"STRESSPAT-{env.run_tag}-{idx:02d}",
                        "reason": f"C07 等保审计链并发压测-{idx:02d}",
                        "expires_minutes": 5,
                    },
                )
                local.append(("break_glass", r, {201}, ""))
            else:
                r = client.post(
                    "/api/v1/research/exports",
                    token=env.tokens["researcher"],
                    json_body={
                        "cohort_no": cohort_no,
                        "export_format": "CSV",
                        "purpose": f"C07 审计链并发压测导出-{idx:02d}",
                    },
                )
                local.append(("research_export", r, {201}, ""))

            # 第二波：登录 / 权限校验混合请求
            if idx % 2 == 0:
                username, password = credentials[idx % len(credentials)]
                r = client.post(
                    "/api/v1/auth/login",
                    json_body={"username": username, "password": password},
                )
                local.append(("login", r, {200}, ""))
            elif idx % 4 == 1:
                r = client.get(
                    "/api/v1/auth/me",
                    token=env.tokens["outpatientdoc"],
                )
                local.append(("permission_me", r, {200}, ""))
            else:
                r = client.get(
                    url_with("/api/v1/security/audit-logs", {"limit": 1}),
                    token=env.tokens["researcher"],
                )
                local.append(("permission_denied", r, {403}, ""))
        except Exception as exc:  # noqa: BLE001
            local.append(("exception", None, set(), f"{type(exc).__name__}: {exc}"))
        worker_outputs[idx] = local

    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=n) as executor:
        futures = [executor.submit(worker, i) for i in range(n)]
        for fut in futures:
            fut.result()

    label_counts: Dict[str, int] = {}
    status_counts: Dict[str, int] = {}
    unexpected: List[str] = []
    total_ops = 0
    total_5xx = 0
    network = 0
    for local in worker_outputs:
        for label, resp, expected, err in local:
            total_ops += 1
            label_counts[label] = label_counts.get(label, 0) + 1
            if resp is None:
                unexpected.append(f"{label}:{err}")
                network += 1
                continue
            status_counts[str(resp.status)] = status_counts.get(str(resp.status), 0) + 1
            if resp.status >= 500:
                total_5xx += 1
            if resp.status == 0:
                network += 1
            if resp.status not in expected:
                unexpected.append(f"{label}={resp.status}:{resp.brief(100)}")

    rec.server_errors_5xx = total_5xx
    rec.status_dist = dict(
        sorted(status_counts.items(), key=lambda kv: int(kv[0]) if kv[0].isdigit() else 0)
    )
    rec.check(
        total_5xx == 0 and network == 0,
        "C07 并发审计压测操作 0 次 HTTP 500 / 网络异常",
        f"5xx={total_5xx} network={network} ops={total_ops}",
    )
    rec.check(
        not unexpected,
        "24 并发受控操作全部符合预期（登录/权限校验/破窗/科研导出）",
        f"label_counts={label_counts} unexpected={'; '.join(unexpected[:5])}",
    )

    method, path, verify_resp = call_audit_verify(env)
    rec.check(
        verify_resp.status == 200,
        f"审计链校验接口返回 200（{method} {path}）",
        verify_resp.brief(),
    )
    vdata = as_dict(verify_resp)
    valid = vdata.get("valid") is True
    has_broken_count = "broken_count" in vdata
    broken_count = (
        to_int(vdata.get("broken_count"), -1)
        if has_broken_count
        else (0 if vdata.get("broken_seq") is None else 1)
    )
    broken_seq = vdata.get("broken_seq")
    broken_ok = (
        broken_count == 0
        and ("broken_seq" not in vdata or broken_seq is None)
    )
    rec.check(
        verify_resp.status == 200 and valid and broken_ok,
        "审计哈希链完整性校验 valid=True 且 broken_count=0（0 链分叉）",
        f"valid={vdata.get('valid')} broken_count={broken_count} "
        f"broken_seq={broken_seq} checked_count={vdata.get('checked_count')} "
        f"total_count={vdata.get('total_count')}",
    )

    rec.elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
    rec.metrics.update(
        {
            "audit_ops": total_ops,
            "label_counts": label_counts,
            "verify_method": method,
            "verify_path": path,
            "audit_valid": valid,
            "broken_count": broken_count,
            "broken_seq": broken_seq,
            "checked_count": vdata.get("checked_count"),
            "total_count": vdata.get("total_count"),
        }
    )
    rec.key_metrics = (
        f"24 并发/{total_ops} 操作, verify valid={vdata.get('valid')}, "
        f"broken={broken_count}, checked={vdata.get('checked_count')}/{vdata.get('total_count')}"
    )


# ===========================================================================
# C08 · 多设备高并发 SSE 扇出 + 混合业务吞吐基准
# ===========================================================================
class SseListener:
    """独立线程读取一条真实 SSE 长连接，记录事件到达时间戳。"""

    def __init__(
        self,
        base_url: str,
        ticket: str,
        label: str,
        terminal_code: str,
        *,
        is_public: bool,
        is_queue_screen: bool,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.ticket = ticket
        self.label = label
        self.terminal_code = terminal_code
        self.is_public = is_public
        self.is_queue_screen = is_queue_screen
        self.events: List[Dict[str, Any]] = []
        self.lock = threading.RLock()
        self.connected_event = threading.Event()
        self.connected_payload: Optional[Dict[str, Any]] = None
        self.error = ""
        self.status = 0
        self.stop_event = threading.Event()
        self.response: Any = None
        self.thread = threading.Thread(
            target=self._run, name=f"sse-{label}", daemon=True
        )

    def start(self) -> None:
        self.thread.start()

    def wait_connected(self, timeout: float) -> bool:
        return self.connected_event.wait(max(0.0, float(timeout)))

    def _append_frame(self, event_name: Optional[str], data_lines: List[str]) -> None:
        if not event_name and not data_lines:
            return
        raw = "\n".join(data_lines).strip()
        payload: Any = {}
        if raw:
            try:
                payload = json.loads(raw)
            except Exception:
                payload = {"raw": raw}
        received_at = time.perf_counter()
        entry = {
            "event": event_name or "",
            "data": payload,
            "received_at": received_at,
        }
        with self.lock:
            self.events.append(entry)
            is_connected = event_name == "connected" or (
                isinstance(payload, dict)
                and payload.get("session_id")
                and payload.get("terminal_code")
                and payload.get("server_time")
                and not payload.get("event_type")
            )
            if is_connected:
                if isinstance(payload, dict):
                    self.connected_payload = payload
                self.connected_event.set()

    def _run(self) -> None:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        url = (
            f"{self.base_url}/api/v1/realtime/stream?"
            f"ticket={urllib.parse.quote(self.ticket)}"
        )
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "text/event-stream",
                "Cache-Control": "no-cache",
                "User-Agent": "dawn-his-stress-sse/2.2",
            },
            method="GET",
        )
        try:
            resp = opener.open(req, timeout=10.0)
            self.response = resp
            self.status = int(getattr(resp, "status", 200) or 200)
            raw_fp = getattr(resp, "fp", None)
            raw_io = getattr(raw_fp, "raw", None)
            raw_sock = getattr(raw_io, "_sock", None)
            if raw_sock is not None:
                try:
                    raw_sock.settimeout(1.0)
                except Exception:
                    pass
            event_name: Optional[str] = None
            data_lines: List[str] = []
            while not self.stop_event.is_set():
                try:
                    raw_line = resp.readline()
                except TimeoutError:
                    continue
                except socket.timeout:
                    continue
                except Exception as exc:  # noqa: BLE001
                    if not self.stop_event.is_set():
                        self.error = f"{type(exc).__name__}: {exc}"
                    break
                if not raw_line:
                    if not self.stop_event.is_set() and not self.error:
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
        except urllib.error.HTTPError as exc:
            self.status = int(exc.code or 0)
            if not self.stop_event.is_set():
                self.error = f"HTTP {exc.code}"
        except Exception as exc:  # noqa: BLE001
            if not self.stop_event.is_set():
                self.error = f"{type(exc).__name__}: {exc}"
        finally:
            try:
                if self.response is not None:
                    self.response.close()
            except Exception:
                pass

    def snapshot(self) -> List[Dict[str, Any]]:
        with self.lock:
            return list(self.events)

    def wait_for_ticket_event(
        self, ticket_no: str, deadline: float
    ) -> Optional[float]:
        while time.perf_counter() < deadline:
            with self.lock:
                for entry in self.events:
                    data = entry.get("data")
                    if not isinstance(data, dict):
                        continue
                    ev_type = str(data.get("event_type") or entry.get("event") or "")
                    if ev_type not in ("REGISTRATION_CREATED", "QUEUE_WAITING"):
                        continue
                    payload = data.get("safe_payload")
                    if isinstance(payload, dict) and str(
                        payload.get("ticket_no") or ""
                    ) == ticket_no:
                        return float(entry.get("received_at") or 0.0)
            if self.error:
                return None
            time.sleep(0.01)
        return None

    def close(self) -> None:
        self.stop_event.set()
        try:
            resp = self.response
            raw_fp = getattr(resp, "fp", None) if resp is not None else None
            raw_io = getattr(raw_fp, "raw", None) if raw_fp is not None else None
            raw_sock = getattr(raw_io, "_sock", None) if raw_io is not None else None
            if raw_sock is not None:
                raw_sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            self.thread.join(timeout=1.5)
        except Exception:
            pass


def _find_keys_recursive(obj: Any, forbidden: set) -> set:
    found = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k) in forbidden:
                found.add(str(k))
            found |= _find_keys_recursive(v, forbidden)
    elif isinstance(obj, list):
        for item in obj:
            found |= _find_keys_recursive(item, forbidden)
    return found


def run_c08_sse(env: TestEnv, rec: CaseRecorder) -> Dict[str, Any]:
    sse_started = time.perf_counter()
    client = env.client
    specs: List[Tuple[str, Optional[str], str]] = []
    for i in range(5):
        specs.append(("SCREEN-01", None, f"SCREEN-01#{i + 1}"))
    for i in range(5):
        specs.append(("SCREEN-PHARM-01", None, f"SCREEN-PHARM-01#{i + 1}"))
    for i in range(4):
        specs.append(("OPD-03", env.tokens["outpatientdoc"], f"OPD-03#{i + 1}"))
    for i in range(3):
        specs.append(("CASH-01", env.tokens["frontdesk"], f"CASH-01#{i + 1}"))
    for i in range(3):
        specs.append(("PHARM-01", env.tokens["pharmacist"], f"PHARM-01#{i + 1}"))

    sessions: List[Dict[str, Any]] = []
    failures: List[str] = []
    sse_5xx = 0
    for terminal_code, token, label in specs:
        resp = client.post(
            "/api/v1/realtime/sessions",
            token=token,
            json_body={"terminal_code": terminal_code},
        )
        if resp.status >= 500:
            sse_5xx += 1
        data = as_dict(resp)
        ticket = str(data.get("sse_ticket") or "")
        if resp.status != 201 or not ticket:
            failures.append(f"{label}:HTTP {resp.status}")
            continue
        sessions.append(
            {
                "label": label,
                "terminal_code": terminal_code,
                "ticket": ticket,
                "is_public": terminal_code in ("SCREEN-01", "SCREEN-PHARM-01"),
                "is_queue_screen": terminal_code == "SCREEN-01",
                "session_id": str(data.get("session_id") or ""),
            }
        )
    rec.require(
        not failures and len(sessions) == 20,
        "创建 20 路终端实时会话（10 公共屏 + 10 员工工作站）",
        f"success={len(sessions)}/20 failures={failures[:3]}",
    )

    # 选择 C08 用的活动排班（取最大余号，避免 C01 已将最小号源排班耗尽）
    pub = client.get(
        url_with(
            "/api/v1/clinical/public/schedules",
            {"date": env.today, "limit": 500},
        )
    )
    schedules = as_list(as_dict(pub).get("results")) or as_list(
        as_dict(pub).get("schedules")
    )
    candidates = [
        r
        for r in schedules
        if isinstance(r, dict) and to_int(r.get("remaining_quota")) >= 5
    ]
    rec.require(
        pub.status == 200 and bool(candidates),
        "C08 存在剩余号源 >= 5 的排班用于 5 笔实时挂号",
        f"rows={len(schedules)} candidates={len(candidates)}",
    )
    target_schedule = max(
        candidates, key=lambda r: (to_int(r.get("remaining_quota")), str(r.get("schedule_no") or ""))
    )
    schedule_no = str(target_schedule.get("schedule_no") or "")
    department_code = str(target_schedule.get("department_code") or "")

    listeners: List[SseListener] = []
    latencies_ms: List[float] = []
    registrations: List[Dict[str, Any]] = []
    try:
        for sess in sessions:
            listener = SseListener(
                env.base_url,
                sess["ticket"],
                sess["label"],
                sess["terminal_code"],
                is_public=sess["is_public"],
                is_queue_screen=sess["is_queue_screen"],
            )
            listener.start()
            listeners.append(listener)

        deadline = time.perf_counter() + 12.0
        not_connected: List[str] = []
        for listener in listeners:
            remaining = deadline - time.perf_counter()
            if not listener.wait_connected(max(0.0, remaining)):
                not_connected.append(
                    f"{listener.label}:{listener.error or 'connected timeout'}"
                )
        rec.require(
            not not_connected,
            "20 路并发 SSE 长连接全部建立并收到 connected 初始化帧",
            f"connected={len(listeners) - len(not_connected)}/20 "
            f"failed={not_connected[:3]}",
        )

        queue_listeners = [l for l in listeners if l.is_queue_screen]
        missing_events = 0
        missing_detail: List[str] = []
        for j in range(5):
            body = {
                "terminal_code": "KIOSK-01",
                "patient_no": f"K08{env.run_tag}{j:02d}"[:64],
                "name": f"大屏压测患者{j}-{env.run_tag}"[:128],
                "gender": "F" if j % 2 == 0 else "M",
                "birth_date": "1988-08-08",
                "id_card_masked": f"K08{env.run_tag}{j:02d}"[:64],
                "phone": env.phones.next(),
                "insurance_type": "SELF_PAY",
                "allergies_json": [],
                "schedule_no": schedule_no,
                "department_code": department_code,
                "chief_complaint": "C08 多设备 SSE 实时推送压测",
                "triage_level": 4,
                "vitals_json": {
                    "temperature": 36.6,
                    "spo2": 99,
                    "sbp": 118,
                    "heart_rate": 78,
                },
            }
            t0 = time.perf_counter()
            resp = client.post("/api/v1/clinical/kiosk/register", json_body=body)
            rec.require(
                resp.status == 201 and isinstance(resp.data, dict),
                f"第 {j + 1} 笔实时自助挂号成功 (201)",
                resp.brief(),
            )
            data = as_dict(resp)
            ticket = extract_ticket_no(data)
            rec.require(
                bool(ticket),
                f"第 {j + 1} 笔实时自助挂号返回 ticket_no",
                resp.brief(),
            )
            cred = data.get("credential") if isinstance(data.get("credential"), dict) else {}
            registrations.append(
                {
                    "ticket_no": ticket,
                    "patient_no": extract_patient_no(data, str(body["patient_no"])),
                    "name": str(body["name"]),
                    "phone": str(body["phone"]),
                    "encounter_no": str(
                        data.get("encounter_no") or cred.get("encounter_no") or ""
                    ),
                }
            )
            for listener in queue_listeners:
                arrived = listener.wait_for_ticket_event(
                    ticket, time.perf_counter() + 4.0
                )
                if arrived is None:
                    missing_events += 1
                    missing_detail.append(f"{listener.label}/#{j + 1}")
                else:
                    latencies_ms.append(round((arrived - t0) * 1000.0, 2))

        rec.check(
            missing_events == 0 and len(latencies_ms) == 25,
            "5 笔自助挂号事件 100% 实时扇出至 5 路公共候诊大屏",
            f"samples={len(latencies_ms)}/25 missing={missing_events} "
            f"detail={missing_detail[:5]}",
        )

        unhealthy = [
            f"{l.label}:{l.error or 'not-connected'}"
            for l in listeners
            if l.error or not l.connected_event.is_set() or not l.thread.is_alive()
        ]
        sse_5xx += sum(1 for l in listeners if l.status >= 500)
        rec.check(
            not unhealthy,
            "20 路并发 SSE 长连接全程健康（无断流 / 无错误）",
            f"healthy={len(listeners) - len(unhealthy)}/20 "
            f"bad={unhealthy[:3]}",
        )

        forbidden_keys = {
            "patient_name",
            "patient_no",
            "encounter_no",
            "item_name",
            "allergies",
            "allergies_json",
            "phone",
            "id_card",
            "id_card_masked",
            "diagnosis",
            "chief_complaint",
            "vitals_json",
            "name",
        }
        public_frames: List[Dict[str, Any]] = []
        for listener in listeners:
            if listener.is_public:
                public_frames.extend(listener.snapshot())
        leaked_keys: set = set()
        frame_texts: List[str] = []
        for entry in public_frames:
            data = entry.get("data")
            leaked_keys |= _find_keys_recursive(data, forbidden_keys)
            frame_texts.append(json.dumps(data, ensure_ascii=False))

        plaintext_hits: set = set()
        for reg in registrations:
            for label, value in (
                ("patient_name", reg["name"]),
                ("patient_no", reg["patient_no"]),
                ("encounter_no", reg["encounter_no"]),
                ("phone", reg["phone"]),
            ):
                if value and any(value in text for text in frame_texts):
                    plaintext_hits.add(label)
        rec.check(
            not leaked_keys and not plaintext_hits,
            "公共屏 SSE 推送帧 0 明文 PII 泄露",
            f"public_frames={len(public_frames)} "
            f"leaked_keys={sorted(leaked_keys)} plaintext={sorted(plaintext_hits)}",
        )

        stats = latency_stats(latencies_ms)
        rec.check(
            len(latencies_ms) > 0 and stats["p95"] >= 0,
            "端到端 SSE 推送延迟采样成功",
            f"p50={stats['p50']}ms p95={stats['p95']}ms max={stats['max']}ms "
            f"samples={stats['count']}",
        )
        return {
            "sessions": len(sessions),
            "healthy": len(listeners) - len(unhealthy),
            "samples": len(latencies_ms),
            "missing": missing_events,
            "latency": stats,
            "public_frames": len(public_frames),
            "leaked_keys": sorted(leaked_keys),
            "plaintext_hits": sorted(plaintext_hits),
            "p50": stats["p50"],
            "p95": stats["p95"],
            "max": stats["max"],
            "sse_5xx": sse_5xx,
            "elapsed_ms": round((time.perf_counter() - sse_started) * 1000.0, 2),
        }
    finally:
        for listener in listeners:
            listener.close()


def run_c08_benchmark(env: TestEnv, rec: CaseRecorder) -> Dict[str, Any]:
    users = 20
    per_user = 12
    total_expected = users * per_user
    specs: List[Tuple[str, str, Optional[Dict[str, Any]], Optional[str]]] = [
        ("health", "/api/v1/health", None, None),
        (
            "public_schedules",
            "/api/v1/clinical/public/schedules",
            {"date": env.today, "limit": 20},
            None,
        ),
        (
            "queue",
            "/api/v1/clinical/queue",
            {"limit": 20},
            env.tokens["nurse"],
        ),
        (
            "pharmacy_batches",
            "/api/v1/clinical/pharmacy/batches",
            {"limit": 20},
            env.tokens["pharmacist"],
        ),
        (
            "director_overview",
            "/api/v1/quality/bi/director-overview",
            None,
            env.tokens["opsdirector"],
        ),
        (
            "public_queue_board",
            "/api/v1/realtime/public/queue-board",
            None,
            None,
        ),
    ]
    barrier = threading.Barrier(users)
    lock = threading.Lock()
    records: List[Tuple[str, HttpResult]] = []
    worker_errors: List[str] = []

    def worker(uid: int) -> None:
        local_client = env.new_client()
        try:
            barrier.wait(timeout=20.0)
        except Exception as exc:  # noqa: BLE001
            with lock:
                worker_errors.append(f"u{uid}:BarrierError:{exc}")
            return
        local_records: List[Tuple[str, HttpResult]] = []
        for j in range(per_user):
            label, path, params, token = specs[(uid + j) % len(specs)]
            resp = local_client.get(url_with(path, params), token=token)
            local_records.append((label, resp))
        with lock:
            records.extend(local_records)

    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=users) as executor:
        futures = [executor.submit(worker, i) for i in range(users)]
        for fut in futures:
            fut.result()
    elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)

    total = len(records)
    statuses = [r.status for _, r in records]
    latencies = [r.elapsed_ms for _, r in records]
    success = sum(1 for s in statuses if 200 <= s < 300)
    success_200 = statuses.count(200)
    c5xx = count_5xx([r for _, r in records])
    network = count_network_errors([r for _, r in records])
    success_rate = round(100.0 * success / total, 2) if total else 0.0
    qps = round(total / (elapsed_ms / 1000.0), 2) if elapsed_ms > 0 else 0.0
    stats = latency_stats(latencies)

    per_endpoint: Dict[str, Dict[str, Any]] = {}
    for label, resp in records:
        entry = per_endpoint.setdefault(label, {"count": 0, "ok": 0, "5xx": 0})
        entry["count"] += 1
        if 200 <= resp.status < 300:
            entry["ok"] += 1
        if resp.status >= 500:
            entry["5xx"] += 1

    rec.check(
        total == total_expected,
        f"20 并发虚拟用户完成 {total_expected} 次混合业务请求",
        f"actual={total}",
    )
    rec.check(
        success == total_expected and success_200 == total_expected,
        "混合业务请求 100% 成功（全部 200）",
        f"success={success}/{total} rate={success_rate}% per_endpoint={per_endpoint}",
    )
    rec.check(
        c5xx == 0 and network == 0 and not worker_errors,
        "混合业务吞吐压测 0 次 HTTP 500 / 网络异常",
        f"5xx={c5xx} network={network} worker_errors={worker_errors[:3]}",
    )
    rec.check(
        qps > 0 and stats["p99"] >= stats["p50"] >= 0,
        "QPS 与 p50/p95/p99 延迟指标采集有效",
        f"QPS={qps} p50={stats['p50']} p95={stats['p95']} p99={stats['p99']}ms",
    )
    rec.elapsed_ms = elapsed_ms
    return {
        "users": users,
        "total": total,
        "success": success,
        "success_200": success_200,
        "success_rate": success_rate,
        "5xx": c5xx,
        "network": network,
        "qps": qps,
        "elapsed_ms": elapsed_ms,
        "latency": stats,
        "p50": stats["p50"],
        "p95": stats["p95"],
        "p99": stats["p99"],
        "per_endpoint": per_endpoint,
    }


def case_c08(env: TestEnv, rec: CaseRecorder) -> None:
    rec.concurrency = "SSE 20 路 + 20 VU"
    sse_metrics: Dict[str, Any] = {}
    bench_metrics: Dict[str, Any] = {}
    sse_start_idx = len(rec.checks)
    try:
        sse_metrics = run_c08_sse(env, rec)
    except CaseAbort:
        if not any(not ok for ok, _d, _x in rec.checks[sse_start_idx:]):
            rec.check(False, "C08(a) 20 路并发 SSE 扇出场景完成", "前置步骤提前终止")
    except Exception as exc:  # noqa: BLE001
        rec.check(False, "C08(a) 20 路并发 SSE 场景异常", f"{type(exc).__name__}: {exc}")

    bench_start_idx = len(rec.checks)
    try:
        bench_metrics = run_c08_benchmark(env, rec)
    except Exception as exc:  # noqa: BLE001
        rec.check(False, "C08(b) 混合业务吞吐基准异常", f"{type(exc).__name__}: {exc}")

    sse_ok = bool(
        rec.checks[sse_start_idx : bench_start_idx]
    ) and all(ok for ok, _d, _x in rec.checks[sse_start_idx:bench_start_idx])
    bench_ok = bool(
        rec.checks[bench_start_idx:]
    ) and all(ok for ok, _d, _x in rec.checks[bench_start_idx:])

    rec.metrics["sse"] = sse_metrics
    rec.metrics["benchmark"] = bench_metrics
    rec.server_errors_5xx = to_int(bench_metrics.get("5xx"), 0) + to_int(
        sse_metrics.get("sse_5xx"), 0
    )
    rec.status_summary = (
        f"SSE {sse_metrics.get('healthy', 0)}/20; "
        f"业务 200×{bench_metrics.get('success_200', 0)}/{bench_metrics.get('total', 0)}"
    )
    rec.elapsed_ms = round(
        float(sse_metrics.get("elapsed_ms", 0.0) or 0.0)
        + float(bench_metrics.get("elapsed_ms", 0.0) or 0.0),
        2,
    )
    sse_lat = sse_metrics.get("latency") or {}
    pii_clean = not sse_metrics.get("leaked_keys") and not sse_metrics.get(
        "plaintext_hits"
    )
    rec.key_metrics = (
        f"SSE健康 {sse_metrics.get('healthy', 0)}/20, "
        f"推送 p50={sse_lat.get('p50', 0)}/p95={sse_lat.get('p95', 0)}/"
        f"max={sse_lat.get('max', 0)}ms, PII泄露={'0' if pii_clean else '有'}; "
        f"混合 {bench_metrics.get('total', 0)} req "
        f"成功率={bench_metrics.get('success_rate', 0)}% "
        f"QPS={bench_metrics.get('qps', 0)} "
        f"p50={bench_metrics.get('p50', 0)}/p95={bench_metrics.get('p95', 0)}/"
        f"p99={bench_metrics.get('p99', 0)}ms"
    )


# ===========================================================================
# C09 · 交叉竞争：药房发药 vs 收费退费并发竞争
# ===========================================================================
def case_c09(env: TestEnv, rec: CaseRecorder) -> None:
    """Dispense vs Refund Cross-Race：同一已缴费门诊药品医嘱/关联费用项并发发药与退费。"""
    client = env.client
    dispense_threads = 6
    refund_threads = 6
    n = dispense_threads + refund_threads
    rec.concurrency = "6 发药 + 6 退费（12 线程）"
    enc = create_triage(
        env,
        rec,
        "C09",
        idx=0,
        department="CARDIO",
        encounter_type="OPD",
        chief_complaint="C09 发药 vs 退费交叉竞争压测",
    )
    encounter_no = enc["encounter_no"]
    order_no = create_medication_order(
        env,
        rec,
        "C09-ASPIRIN",
        encounter_no,
        doctor_token_key="outpatientdoc",
        item_code="ASPIRIN",
        item_name="阿司匹林肠溶片",
        dosage="100mg",
        frequency="qd",
        route="po",
    )
    review_order(env, rec, order_no, desc="前置：C09 药师审方通过")

    charge_row, charge_resp = fetch_order_charge(env, encounter_no, order_no)
    rec.require(
        charge_row is not None and bool(charge_row.get("charge_no")),
        "前置：定位 C09 医嘱关联的 charge_no",
        f"order_no={order_no} {charge_resp.brief(120)}",
    )
    charge_no = str(charge_row.get("charge_no") or "")
    settle_once(
        env,
        rec,
        encounter_no,
        idempotency_key=f"c09-settle-{env.run_tag}",
        desc="前置：C09 门诊处方缴费结算",
    )
    charge_before, _ = fetch_charge_status(env, encounter_no, charge_no)
    rec.require(
        charge_before is not None and charge_before.get("status") == "SETTLED",
        "前置：C09 关联费用项已进入 SETTLED",
        f"charge_no={charge_no} status={charge_before.get('status') if charge_before else None}",
    )

    def worker(idx: int) -> HttpResult:
        if idx < dispense_threads:
            return client.post(
                f"/api/v1/clinical/pharmacy/{urllib.parse.quote(order_no)}/dispense",
                token=env.tokens["pharmacist"],
                json_body={"note": "C09 药房发药 vs 收费退费交叉竞争"},
            )
        return client.post(
            "/api/v1/clinical/billing/refund",
            token=env.tokens["frontdesk"],
            json_body={
                "charge_no": charge_no,
                "reason": "C09 药房发药 vs 收费退费交叉竞争",
            },
        )

    results, elapsed_ms = run_burst(n, worker)
    dispense_results = results[:dispense_threads]
    refund_results = results[dispense_threads:]
    rec.elapsed_ms = elapsed_ms
    rec.status_dist = status_distribution(results)
    rec.server_errors_5xx = count_5xx(results)
    network = count_network_errors(results)
    deadlock_hits = [
        r
        for r in results
        if "deadlock" in (r.text or "").lower()
        or "deadlock" in (r.error or "").lower()
    ]
    dispense_ok = sum(1 for r in dispense_results if 200 <= r.status < 300)
    refund_ok = sum(1 for r in refund_results if 200 <= r.status < 300)
    unexpected = [
        r for r in results if r.status not in (200, 201, 400, 409)
    ]

    rec.check(
        rec.server_errors_5xx == 0 and network == 0 and not deadlock_hits,
        "C09 发药 vs 退费交叉竞争 0 次 HTTP 500 / 死锁 / 网络异常",
        f"5xx={rec.server_errors_5xx} network={network} "
        f"deadlock={len(deadlock_hits)} dist={dist_text(rec.status_dist)}",
    )
    rec.check(
        len(dispense_results) == dispense_threads
        and len(refund_results) == refund_threads,
        "6 路药师发药 + 6 路收费员退费全部完成响应",
        f"dispense={len(dispense_results)} refund={len(refund_results)}",
    )

    order_after_resp = client.get(
        f"/api/v1/clinical/orders/{urllib.parse.quote(order_no)}",
        token=env.tokens["pharmacist"],
    )
    order_status = str(as_dict(order_after_resp).get("status") or "")
    charge_after, _ = fetch_charge_status(env, encounter_no, charge_no)
    charge_status = (
        str(charge_after.get("status") or "") if charge_after is not None else ""
    )
    both_bad = order_status == "DISPENSED" and charge_status == "REFUNDED"
    rec.check(
        not both_bad,
        "绝对禁止出现“既已发药又已退费”的医院资损状态",
        f"order_status={order_status} charge_status={charge_status}",
    )
    rec.check(
        dispense_ok <= 1
        and refund_ok <= 1
        and dispense_ok + refund_ok == 1
        and not unexpected,
        "发药与退费严格互斥，精确仅一方 1 次成功且其余全部 4xx 优雅拒绝",
        f"发药2xx={dispense_ok} 退费2xx={refund_ok} "
        f"unexpected={[(r.status, r.brief(80)) for r in unexpected[:3]]}",
    )

    if dispense_ok == 1 and refund_ok == 0:
        branch_ok = order_status == "DISPENSED" and charge_status == "SETTLED"
        branch_desc = "发药胜出：order=DISPENSED 且 charge=SETTLED，退费全部失败"
        losing = refund_results
    elif refund_ok == 1 and dispense_ok == 0:
        branch_ok = charge_status == "REFUNDED" and order_status != "DISPENSED"
        branch_desc = "退费胜出：charge=REFUNDED 且 order!=DISPENSED，发药全部失败"
        losing = dispense_results
    else:
        branch_ok = False
        branch_desc = "发药/退费最终互斥状态校验"
        losing = []
    rec.check(
        branch_ok,
        branch_desc,
        f"order_status={order_status} charge_status={charge_status} "
        f"order_http={order_after_resp.status}",
    )
    rec.check(
        bool(losing) and all(400 <= r.status < 500 for r in losing),
        "败方请求全部优雅拒绝 (4xx)，无越权/异常成功",
        f"losing_dist={status_distribution(losing)}",
    )

    rec.metrics.update(
        {
            "order_no": order_no,
            "charge_no": charge_no,
            "dispense_ok": dispense_ok,
            "refund_ok": refund_ok,
            "order_status": order_status,
            "charge_status": charge_status,
            "both_dispensed_and_refunded": both_bad,
        }
    )
    rec.key_metrics = (
        f"发药2xx={dispense_ok}/退费2xx={refund_ok}, order={order_status}, "
        f"charge={charge_status}, 互斥={'OK' if branch_ok and not both_bad else 'VIOLATION'}"
    )


# ===========================================================================
# C10 · 交叉竞争：医生停嘱 vs 护士执行计划并发竞争
# ===========================================================================
def case_c10(env: TestEnv, rec: CaseRecorder) -> None:
    """Stop-Order vs Execute-Plan Cross-Race：长期药品医嘱停嘱与护士执行即期计划并发。"""
    client = env.client
    stop_threads = 6
    exec_threads = 6
    n = stop_threads + exec_threads
    rec.concurrency = "6 停嘱 + 6 执行计划（12 线程）"
    enc = create_triage(
        env,
        rec,
        "C10",
        idx=0,
        department="CARDIO",
        encounter_type="IPD",
        insurance_type="EMPLOYEE",
        chief_complaint="C10 停嘱 vs 护士执行计划交叉竞争压测",
    )
    patient_no = str(enc["patient_no"])
    encounter_no = enc["encounter_no"]
    order_no = create_medication_order(
        env,
        rec,
        "C10-CEFTRIAXONE",
        encounter_no,
        doctor_token_key="inpatientdoc",
        item_code="CEFTRIAXONE",
        item_name="注射用头孢曲松钠",
        dosage="2.0g",
        frequency="Q4H",
        route="静滴",
        order_kind="LONG",
        days=2,
        extra={"priority": "ROUTINE"},
    )
    review_order(env, rec, order_no, desc="前置：C10 住院药师审方通过")
    _disp_resp, batch_no = dispense_once(
        env,
        rec,
        order_no,
        desc="前置：C10 住院药房 IPD_PHARM 发药",
        store_code="IPD_PHARM",
    )
    verify_resp = client.post(
        f"/api/v1/clinical/orders/{urllib.parse.quote(order_no)}/verify",
        token=env.tokens["nurse"],
        json_body={},
    )
    rec.require(
        verify_resp.status == 200 and isinstance(verify_resp.data, dict),
        "前置：C10 护士校对立嘱拆执行计划",
        verify_resp.brief(),
    )
    plans = as_list(as_dict(verify_resp).get("plans"))
    selected_plan, selected_due = select_first_due_plan(plans)
    rec.require(
        isinstance(selected_plan, dict) and bool(selected_plan.get("plan_no")),
        "前置：C10 校对返回 PENDING 执行计划",
        f"plans={len(plans)}",
    )
    plan_no = str(selected_plan.get("plan_no") or "")
    now_utc = datetime.now(timezone.utc)
    rec.require(
        selected_due is not None
        and (now_utc - timedelta(minutes=30))
        <= selected_due
        <= (now_utc + timedelta(minutes=15)),
        "前置：C10 所选执行计划位于当前执行时间窗口内（首个即期计划）",
        f"plan_no={plan_no} scheduled_at={selected_plan.get('scheduled_at')} now={now_utc.isoformat()}",
    )

    def worker(idx: int) -> HttpResult:
        if idx < stop_threads:
            return client.post(
                f"/api/v1/clinical/orders/{urllib.parse.quote(order_no)}/stop",
                token=env.tokens["inpatientdoc"],
                json_body={"reason": "C10 医生停嘱 vs 护士执行计划交叉竞争"},
            )
        return client.post(
            f"/api/v1/clinical/nursing/execution-plans/{urllib.parse.quote(plan_no)}/execute",
            token=env.tokens["nurse"],
            json_body={
                "batch_no": batch_no,
                "patient_no": patient_no,
                "scanned_patient_no": patient_no,
                "dose_given": "2.0g",
                "route": "静滴",
                "verification_note": "五查八对：患者/床号/药名/剂量/途径/时间/批号/效期核对无误",
                "note": "C10 停嘱 vs 执行计划交叉竞争",
            },
        )

    results, elapsed_ms = run_burst(n, worker)
    stop_results = results[:stop_threads]
    exec_results = results[stop_threads:]
    rec.elapsed_ms = elapsed_ms
    rec.status_dist = status_distribution(results)
    rec.server_errors_5xx = count_5xx(results)
    network = count_network_errors(results)
    deadlock_hits = [
        r
        for r in results
        if "deadlock" in (r.text or "").lower()
        or "deadlock" in (r.error or "").lower()
    ]
    stop_ok = sum(1 for r in stop_results if 200 <= r.status < 300)
    exec_ok = sum(1 for r in exec_results if 200 <= r.status < 300)
    unexpected = [
        r for r in results if r.status not in (200, 201, 400, 409)
    ]

    rec.check(
        rec.server_errors_5xx == 0 and network == 0 and not deadlock_hits,
        "C10 停嘱 vs 执行计划交叉竞争 0 次 HTTP 500 / 死锁 / 网络异常",
        f"5xx={rec.server_errors_5xx} network={network} "
        f"deadlock={len(deadlock_hits)} dist={dist_text(rec.status_dist)}",
    )
    rec.check(
        exec_ok <= 1,
        "最多 1 次执行计划成功 (2xx)",
        f"执行2xx={exec_ok} 停嘱2xx={stop_ok}",
    )
    rec.check(
        stop_ok == 1,
        "停嘱请求精确 1 次成功（其余并发停嘱优雅拒绝）",
        f"停嘱2xx={stop_ok} 分布={dist_text(status_distribution(stop_results))}",
    )
    rec.check(
        not unexpected,
        "全部 12 路请求均为 2xx 或 4xx 优雅拒绝",
        f"unexpected={[(r.status, r.brief(80)) for r in unexpected[:3]]}",
    )

    plans_after_resp = client.get(
        url_with(
            "/api/v1/clinical/execution-plans",
            {"order_no": order_no, "limit": 100},
        ),
        token=env.tokens["nurse"],
    )
    plan_rows = [
        r
        for r in as_list(as_dict(plans_after_resp).get("results"))
        if isinstance(r, dict) and str(r.get("order_no") or "") == order_no
    ]
    target_row = next(
        (
            r
            for r in plan_rows
            if str(r.get("plan_no") or "") == plan_no
        ),
        None,
    )
    target_status = str(target_row.get("status") or "") if target_row else ""
    executed_plans = [r for r in plan_rows if r.get("status") == "EXECUTED"]
    cancelled_plans = [r for r in plan_rows if r.get("status") == "CANCELLED"]
    pending_plans = [r for r in plan_rows if r.get("status") == "PENDING"]
    remaining_rows = [
        r for r in plan_rows if str(r.get("plan_no") or "") != plan_no
    ]

    mar_resp = client.get(
        url_with(
            "/api/v1/clinical/nursing/mar",
            {"order_no": order_no, "limit": 100},
        ),
        token=env.tokens["nurse"],
    )
    mar_rows = [
        r
        for r in as_list(as_dict(mar_resp).get("results"))
        if isinstance(r, dict) and str(r.get("order_no") or "") == order_no
    ]
    mar_count = len(mar_rows)
    order_after_resp = client.get(
        f"/api/v1/clinical/orders/{urllib.parse.quote(order_no)}",
        token=env.tokens["inpatientdoc"],
    )
    order_status = str(as_dict(order_after_resp).get("status") or "")

    rec.check(
        plans_after_resp.status == 200
        and mar_resp.status == 200
        and order_after_resp.status == 200
        and isinstance(target_row, dict),
        "复查询执行计划 / MAR / 医嘱最终状态成功",
        f"plans_http={plans_after_resp.status} mar_http={mar_resp.status} "
        f"order_http={order_after_resp.status} target={target_status}",
    )
    rec.check(
        mar_count == exec_ok and len(executed_plans) == exec_ok,
        "MAR 记录数与 EXECUTED 计划数严格一致（不重复、不为取消计划生成 MAR）",
        f"mar={mar_count} exec_ok={exec_ok} executed_plans={len(executed_plans)} "
        f"cancelled={len(cancelled_plans)} pending={len(pending_plans)}",
    )
    rec.check(
        not (target_status == "CANCELLED" and mar_count > 0),
        "绝不允许对已取消执行计划生成 MAR",
        f"target_status={target_status} mar_count={mar_count}",
    )

    if exec_ok == 1:
        branch_ok = (
            target_status == "EXECUTED"
            and mar_count == 1
            and len(remaining_rows) > 0
            and all(r.get("status") == "CANCELLED" for r in remaining_rows)
            and not pending_plans
            and order_status == "CANCELLED"
        )
        branch_desc = (
            "执行先赢：计划 EXECUTED、MAR=1 且剩余未执行计划全部 CANCELLED"
        )
    else:
        branch_ok = (
            target_status == "CANCELLED"
            and mar_count == 0
            and not executed_plans
            and not pending_plans
            and all(r.get("status") == "CANCELLED" for r in plan_rows)
            and order_status == "CANCELLED"
        )
        branch_desc = "停嘱先赢：目标计划 CANCELLED 且 MAR=0（绝不生成 MAR）"
    rec.check(
        branch_ok,
        branch_desc,
        f"order_status={order_status} target={target_status} mar={mar_count} "
        f"executed={len(executed_plans)} cancelled={len(cancelled_plans)} "
        f"pending={len(pending_plans)}",
    )

    rec.metrics.update(
        {
            "order_no": order_no,
            "plan_no": plan_no,
            "batch_no": batch_no,
            "patient_no": patient_no,
            "stop_ok": stop_ok,
            "exec_ok": exec_ok,
            "target_plan_status": target_status,
            "mar_count": mar_count,
            "executed_plans": len(executed_plans),
            "cancelled_plans": len(cancelled_plans),
            "pending_plans": len(pending_plans),
            "order_status": order_status,
        }
    )
    rec.key_metrics = (
        f"停嘱2xx={stop_ok}/执行2xx={exec_ok}, plan={target_status}, "
        f"MAR={mar_count}, 剩余取消={len(cancelled_plans)}, order={order_status}"
    )


# ===========================================================================
# C11 · 交叉竞争：同一患者并发抢占两张不同空床
# ===========================================================================
def case_c11(env: TestEnv, rec: CaseRecorder) -> None:
    """Single-Patient Multi-Bed Cross-Race：同一患者并发入两张不同空床，严禁一人占两床。"""
    client = env.client
    bed1 = f"STC11A{env.run_tag}"[:64]
    bed2 = f"STC11B{env.run_tag}"[:64]
    per_bed_threads = 5
    n = per_bed_threads * 2
    rec.concurrency = "5 入 B1 + 5 入 B2（10 线程）"
    for code in (bed1, bed2):
        bed_resp = client.post(
            "/api/v1/clinical/beds",
            token=env.tokens["sysadmin"],
            json_body={
                "bed_code": code,
                "department_code": "CARDIO",
                "ward_name": "C11 交叉竞争病区",
                "room_no": "C11",
                "bed_type": "GENERAL",
                "status": "AVAILABLE",
            },
        )
        rec.require(
            bed_resp.status == 201 and isinstance(bed_resp.data, dict),
            f"前置：创建独立 AVAILABLE 测试床位 {code}",
            bed_resp.brief(),
        )
    enc = create_triage(
        env,
        rec,
        "C11",
        idx=0,
        department="CARDIO",
        encounter_type="IPD",
        insurance_type="EMPLOYEE",
        chief_complaint="C11 同一患者并发抢占两张空床交叉竞争压测",
    )
    encounter_no = enc["encounter_no"]

    def worker(idx: int) -> HttpResult:
        target_bed = bed1 if idx < per_bed_threads else bed2
        return client.post(
            "/api/v1/clinical/beds/admit",
            token=env.tokens["inpatientdoc"],
            json_body={
                "encounter_no": encounter_no,
                "bed_code": target_bed,
                "reason": f"C11 同一患者并发入床 #{idx} -> {target_bed}",
            },
        )

    results, elapsed_ms = run_burst(n, worker)
    rec.elapsed_ms = elapsed_ms
    rec.status_dist = status_distribution(results)
    rec.server_errors_5xx = count_5xx(results)
    statuses = [r.status for r in results]
    success_indices = [i for i, s in enumerate(statuses) if s in (200, 201)]
    reject_indices = [i for i, s in enumerate(statuses) if s in (400, 409)]
    other_indices = [
        i for i, s in enumerate(statuses) if s not in (200, 201, 400, 409)
    ]
    network = count_network_errors(results)
    deadlock_hits = [
        r
        for r in results
        if "deadlock" in (r.text or "").lower()
        or "deadlock" in (r.error or "").lower()
    ]

    rec.check(
        rec.server_errors_5xx == 0 and network == 0 and not deadlock_hits,
        "C11 同一患者抢占双床交叉竞争 0 次 HTTP 500 / 死锁 / 网络异常",
        f"5xx={rec.server_errors_5xx} network={network} "
        f"deadlock={len(deadlock_hits)} dist={dist_text(rec.status_dist)}",
    )
    rec.check(
        len(success_indices) == 1,
        "同一患者并发抢占两张不同空床精确只有 1 次成功",
        f"成功={len(success_indices)} 分布={dist_text(rec.status_dist)}",
    )
    rec.check(
        len(reject_indices) == n - 1 and not other_indices,
        f"其余 {n - 1} 个并发入床请求全部优雅拒绝 (400/409)",
        f"400/409×{len(reject_indices)} 其他={[statuses[i] for i in other_indices]}",
    )

    winner_idx = success_indices[0] if success_indices else -1
    winner_bed = (
        (bed1 if winner_idx < per_bed_threads else bed2)
        if winner_idx >= 0
        else ""
    )
    loser_bed = bed2 if winner_bed == bed1 else bed1

    enc_detail = client.get(
        f"/api/v1/clinical/encounters/{urllib.parse.quote(encounter_no)}",
        token=env.tokens["frontdesk"],
    )
    enc_data = as_dict(enc_detail)
    enc_bed = str(enc_data.get("bed_code") or "")
    rec.check(
        enc_detail.status == 200
        and enc_data.get("status") == "ADMITTED"
        and enc_bed in {bed1, bed2}
        and (not winner_bed or enc_bed == winner_bed),
        "患者就诊状态 ADMITTED 且 bed_code 仅指向唯一胜出床位",
        f"status={enc_data.get('status')} bed_code={enc_bed} winner_bed={winner_bed}",
    )

    bed_details: Dict[str, Dict[str, Any]] = {}
    bed_status_http: Dict[str, int] = {}
    for code in (bed1, bed2):
        resp = client.get(
            f"/api/v1/clinical/beds/{urllib.parse.quote(code)}",
            token=env.tokens["sysadmin"],
        )
        bed_status_http[code] = resp.status
        bed_details[code] = as_dict(resp)

    occupied = [
        code
        for code, data in bed_details.items()
        if data.get("status") == "OCCUPIED"
        and str(data.get("current_encounter_no") or "") == encounter_no
    ]
    available = [
        code
        for code, data in bed_details.items()
        if data.get("status") == "AVAILABLE"
        and not str(data.get("current_encounter_no") or "")
    ]
    rec.check(
        bed_status_http.get(bed1) == 200
        and bed_status_http.get(bed2) == 200
        and len(occupied) == 1
        and occupied[0] == winner_bed
        and len(available) == 1
        and available[0] == loser_bed,
        "该患者仅占用 1 张床位，另一张床位仍保持 AVAILABLE（杜绝一人占两床）",
        f"occupied={occupied} available={available} "
        f"bed1={bed_details.get(bed1, {}).get('status')} "
        f"bed2={bed_details.get(bed2, {}).get('status')}",
    )

    rec.metrics.update(
        {
            "encounter_no": encounter_no,
            "bed1": bed1,
            "bed2": bed2,
            "winner_bed": winner_bed,
            "loser_bed": loser_bed,
            "occupied_beds": occupied,
            "available_beds": available,
            "success": len(success_indices),
            "rejects": len(reject_indices),
        }
    )
    rec.key_metrics = (
        f"成功=1/拦截={len(reject_indices)}, winner={winner_bed}, "
        f"occupied={len(occupied)}, 另一床AVAILABLE={'YES' if len(available) == 1 else 'NO'}"
    )


# ===========================================================================
# C12 · 交叉竞争：IPD 住院发药 vs 退费并发竞争
# ===========================================================================
def case_c12(env: TestEnv, rec: CaseRecorder) -> None:
    """IPD Dispense vs Refund Cross-Race：住院发药与关联费用退费并发争夺同一医嘱/费用。"""
    client = env.client
    dispense_threads = 6
    refund_threads = 6
    n = dispense_threads + refund_threads
    rec.concurrency = "6 住院发药 + 6 费用退费（12 线程）"
    enc = create_triage(
        env,
        rec,
        "C12",
        idx=0,
        department="CARDIO",
        encounter_type="IPD",
        insurance_type="EMPLOYEE",
        chief_complaint="C12 住院发药 vs 退费交叉竞争压测",
    )
    encounter_no = enc["encounter_no"]
    order_no = create_medication_order(
        env,
        rec,
        "C12-CEFTRIAXONE",
        encounter_no,
        doctor_token_key="inpatientdoc",
        item_code="CEFTRIAXONE",
        item_name="注射用头孢曲松钠",
        dosage="2.0g",
        frequency="qd",
        route="静滴",
    )
    review_order(env, rec, order_no, desc="前置：C12 住院药师审方通过")
    charge_row, charge_resp = fetch_order_charge(env, encounter_no, order_no)
    rec.require(
        charge_row is not None and bool(charge_row.get("charge_no")),
        "前置：定位 C12 住院医嘱关联的 charge_no",
        f"order_no={order_no} {charge_resp.brief(120)}",
    )
    charge_no = str(charge_row.get("charge_no") or "")

    def worker(idx: int) -> HttpResult:
        if idx < dispense_threads:
            return client.post(
                f"/api/v1/clinical/pharmacy/{urllib.parse.quote(order_no)}/dispense",
                token=env.tokens["pharmacist"],
                json_body={
                    "note": "C12 IPD 住院发药 vs 退费交叉竞争",
                    "store_code": "IPD_PHARM",
                },
            )
        return client.post(
            "/api/v1/clinical/billing/refund",
            token=env.tokens["frontdesk"],
            json_body={
                "charge_no": charge_no,
                "reason": "C12 IPD 住院发药 vs 退费交叉竞争",
            },
        )

    results, elapsed_ms = run_burst(n, worker)
    dispense_results = results[:dispense_threads]
    refund_results = results[dispense_threads:]
    rec.elapsed_ms = elapsed_ms
    rec.status_dist = status_distribution(results)
    rec.server_errors_5xx = count_5xx(results)
    network = count_network_errors(results)
    deadlock_hits = [
        r
        for r in results
        if "deadlock" in (r.text or "").lower()
        or "deadlock" in (r.error or "").lower()
    ]
    dispense_ok = sum(1 for r in dispense_results if 200 <= r.status < 300)
    refund_ok = sum(1 for r in refund_results if 200 <= r.status < 300)
    unexpected = [r for r in results if r.status not in (200, 201, 400, 409)]

    rec.check(
        rec.server_errors_5xx == 0 and network == 0 and not deadlock_hits,
        "C12 IPD 发药 vs 退费交叉竞争 0 次 HTTP 500 / 死锁 / 网络异常",
        f"5xx={rec.server_errors_5xx} network={network} "
        f"deadlock={len(deadlock_hits)} dist={dist_text(rec.status_dist)}",
    )
    rec.check(
        dispense_ok <= 1
        and refund_ok <= 1
        and dispense_ok + refund_ok == 1
        and not unexpected,
        "C12 住院发药与退费严格互斥，精确仅一方 1 次成功且其余全部 4xx 优雅拒绝",
        f"发药2xx={dispense_ok} 退费2xx={refund_ok} "
        f"unexpected={[(r.status, r.brief(80)) for r in unexpected[:3]]}",
    )

    order_after_resp = client.get(
        f"/api/v1/clinical/orders/{urllib.parse.quote(order_no)}",
        token=env.tokens["pharmacist"],
    )
    order_status = str(as_dict(order_after_resp).get("status") or "")
    charge_after, _ = fetch_charge_status(env, encounter_no, charge_no)
    charge_status = str(charge_after.get("status") or "") if charge_after is not None else ""
    both_bad = order_status == "DISPENSED" and charge_status in {"REFUNDED", "VOIDED"}
    rec.check(
        not both_bad,
        "C12 绝对禁止出现“已发药 DISPENSED + 已退费/作废 REFUNDED/VOIDED”资损状态",
        f"order_status={order_status} charge_status={charge_status}",
    )

    if dispense_ok == 1:
        branch_ok = order_status == "DISPENSED" and charge_status == "UNPAID"
        branch_desc = "发药胜出：order=DISPENSED 且 charge 保持 UNPAID，退费全部失败"
    else:
        branch_ok = charge_status in {"REFUNDED", "VOIDED"} and order_status != "DISPENSED"
        branch_desc = "退费胜出：charge=REFUNDED/VOIDED 且 order!=DISPENSED，发药全部失败"
    rec.check(
        branch_ok,
        branch_desc,
        f"order_status={order_status} charge_status={charge_status} "
        f"order_http={order_after_resp.status}",
    )

    rec.metrics.update(
        {
            "order_no": order_no,
            "charge_no": charge_no,
            "dispense_ok": dispense_ok,
            "refund_ok": refund_ok,
            "order_status": order_status,
            "charge_status": charge_status,
            "both_dispensed_and_refunded": both_bad,
        }
    )
    rec.key_metrics = (
        f"发药2xx={dispense_ok}/退费2xx={refund_ok}, order={order_status}, "
        f"charge={charge_status}, 资损互斥={'OK' if branch_ok and not both_bad else 'VIOLATION'}"
    )


# ===========================================================================
# C13 · 交叉竞争：并发转床 Transfer-Bed Cross-Race
# ===========================================================================
def case_c13(env: TestEnv, rec: CaseRecorder) -> None:
    """Transfer-Bed Cross-Race：患者入住 B0 后 5 线程转 B1 + 5 线程转 B2，绝无双床占用。"""
    client = env.client
    bed0 = f"STC13A{env.run_tag}"[:64]
    bed1 = f"STC13B{env.run_tag}"[:64]
    bed2 = f"STC13C{env.run_tag}"[:64]
    all_beds = (bed0, bed1, bed2)
    per_target = 5
    n = per_target * 2
    rec.concurrency = f"入住 {bed0} 后 5 转 {bed1} + 5 转 {bed2}（10 线程）"
    for code in all_beds:
        bed_resp = client.post(
            "/api/v1/clinical/beds",
            token=env.tokens["sysadmin"],
            json_body={
                "bed_code": code,
                "department_code": "CARDIO",
                "ward_name": "C13 转床交叉竞争病区",
                "room_no": "C13",
                "bed_type": "GENERAL",
                "status": "AVAILABLE",
            },
        )
        rec.require(
            bed_resp.status == 201 and isinstance(bed_resp.data, dict),
            f"前置：创建独立 AVAILABLE 测试床位 {code}",
            bed_resp.brief(),
        )
    enc = create_triage(
        env,
        rec,
        "C13",
        idx=0,
        department="CARDIO",
        encounter_type="IPD",
        insurance_type="EMPLOYEE",
        chief_complaint="C13 并发转床交叉竞争压测",
    )
    encounter_no = enc["encounter_no"]
    admit_resp = client.post(
        "/api/v1/clinical/beds/admit",
        token=env.tokens["inpatientdoc"],
        json_body={
            "encounter_no": encounter_no,
            "bed_code": bed0,
            "reason": "C13 前置入住 B0",
        },
    )
    rec.require(
        admit_resp.status == 200
        and as_dict(admit_resp).get("bed_code") == bed0,
        "前置：患者入住 B0 成功",
        admit_resp.brief(),
    )

    def worker(idx: int) -> HttpResult:
        target_bed = bed1 if idx < per_target else bed2
        return client.post(
            "/api/v1/clinical/beds/transfer",
            token=env.tokens["inpatientdoc"],
            json_body={
                "encounter_no": encounter_no,
                "to_bed_code": target_bed,
                "reason": f"C13 并发转床 #{idx} -> {target_bed}",
            },
        )

    results, elapsed_ms = run_burst(n, worker)
    rec.elapsed_ms = elapsed_ms
    rec.status_dist = status_distribution(results)
    rec.server_errors_5xx = count_5xx(results)
    network = count_network_errors(results)
    deadlock_hits = [
        r
        for r in results
        if "deadlock" in (r.text or "").lower()
        or "deadlock" in (r.error or "").lower()
    ]
    success = sum(1 for r in results if r.status in (200, 201))
    rejects = sum(1 for r in results if r.status in (400, 409))
    other = [r for r in results if r.status not in (200, 201, 400, 409)]

    rec.check(
        rec.server_errors_5xx == 0 and network == 0 and not deadlock_hits,
        "C13 并发转床交叉竞争 0 次 HTTP 500 / 死锁 / 网络异常",
        f"5xx={rec.server_errors_5xx} network={network} "
        f"deadlock={len(deadlock_hits)} dist={dist_text(rec.status_dist)}",
    )
    rec.check(
        success >= 1 and not other,
        "C13 至少 1 次转床成功，其余冲突优雅拒绝 (400/409)",
        f"2xx={success} 400/409={rejects} "
        f"other={[(r.status, r.brief(80)) for r in other[:3]]}",
    )

    bed_details: Dict[str, Dict[str, Any]] = {}
    for code in all_beds:
        resp = client.get(
            f"/api/v1/clinical/beds/{urllib.parse.quote(code)}",
            token=env.tokens["sysadmin"],
        )
        rec.require(
            resp.status == 200 and isinstance(resp.data, dict),
            f"复查询转床后床位 {code} 状态返回 200",
            resp.brief(),
        )
        bed_details[code] = as_dict(resp)
    occupied = [
        code
        for code, data in bed_details.items()
        if data.get("status") == "OCCUPIED"
        and str(data.get("current_encounter_no") or "") == encounter_no
    ]
    available = [
        code
        for code, data in bed_details.items()
        if data.get("status") == "AVAILABLE"
        and not str(data.get("current_encounter_no") or "")
    ]
    rec.check(
        len(occupied) == 1 and len(available) == 2,
        "C13 最终仅 1 张床 OCCUPIED，其余 2 张床保持 AVAILABLE（绝无双床占用）",
        f"occupied={occupied} available={available}",
    )

    enc_detail = client.get(
        f"/api/v1/clinical/encounters/{urllib.parse.quote(encounter_no)}",
        token=env.tokens["frontdesk"],
    )
    enc_data = as_dict(enc_detail)
    enc_bed = str(enc_data.get("bed_code") or "")
    rec.check(
        enc_detail.status == 200
        and enc_data.get("status") == "ADMITTED"
        and len(occupied) == 1
        and enc_bed == occupied[0],
        "C13 就诊当前床位与唯一 OCCUPIED 床位严格一致",
        f"status={enc_data.get('status')} enc_bed={enc_bed} occupied={occupied}",
    )

    rec.metrics.update(
        {
            "encounter_no": encounter_no,
            "beds": list(all_beds),
            "occupied": occupied,
            "available": available,
            "success": success,
            "rejects": rejects,
            "final_bed": enc_bed,
        }
    )
    rec.key_metrics = (
        f"转床2xx={success}/4xx={rejects}, occupied={len(occupied)}({occupied[0] if occupied else '-'}), "
        f"AVAILABLE={len(available)}"
    )


# ===========================================================================
# C14 · 交叉竞争：Q4H 相邻执行计划并发过密执行
# ===========================================================================
def case_c14(env: TestEnv, rec: CaseRecorder) -> None:
    """Q4H Adjacent-Plan Dense Dosing Race：第 1/2 条计划 6+6 并发，精确最多 1 次成功。"""
    client = env.client
    plan1_threads = 6
    plan2_threads = 6
    n = plan1_threads + plan2_threads
    rec.concurrency = "6 执行第 1 条计划 + 6 并发执行第 2 条计划（12 线程）"
    enc = create_triage(
        env,
        rec,
        "C14",
        idx=0,
        department="CARDIO",
        encounter_type="IPD",
        insurance_type="EMPLOYEE",
        chief_complaint="C14 Q4H 相邻执行计划并发过密执行竞争压测",
    )
    patient_no = str(enc["patient_no"])
    encounter_no = enc["encounter_no"]
    order_no = create_medication_order(
        env,
        rec,
        "C14-CEFTRIAXONE",
        encounter_no,
        doctor_token_key="inpatientdoc",
        item_code="CEFTRIAXONE",
        item_name="注射用头孢曲松钠",
        dosage="2.0g",
        frequency="Q4H",
        route="静滴",
        order_kind="LONG",
        days=1,
        extra={"priority": "ROUTINE"},
    )
    review_order(env, rec, order_no, desc="前置：C14 住院药师审方通过")
    _disp_resp, batch_no = dispense_once(
        env,
        rec,
        order_no,
        desc="前置：C14 住院药房 IPD_PHARM 发药",
        store_code="IPD_PHARM",
    )
    verify_resp = client.post(
        f"/api/v1/clinical/orders/{urllib.parse.quote(order_no)}/verify",
        token=env.tokens["nurse"],
        json_body={},
    )
    rec.require(
        verify_resp.status == 200 and isinstance(verify_resp.data, dict),
        "前置：C14 护士校对 Q4H 长期医嘱拆执行计划",
        verify_resp.brief(),
    )
    plans = [
        p
        for p in as_list(as_dict(verify_resp).get("plans"))
        if isinstance(p, dict) and p.get("plan_no") and p.get("status") == "PENDING"
    ]
    plans.sort(
        key=lambda row: (
            parse_iso_datetime(row.get("scheduled_at")) or datetime.max.replace(tzinfo=timezone.utc),
            str(row.get("plan_no") or ""),
        )
    )
    rec.require(
        len(plans) >= 2,
        "前置：C14 Q4H 校对生成至少 2 条 PENDING 相邻计划",
        f"plans={len(plans)}",
    )
    plan1 = plans[0]
    plan2 = plans[1]
    plan1_no = str(plan1.get("plan_no") or "")
    plan2_no = str(plan2.get("plan_no") or "")
    plan1_at = parse_iso_datetime(plan1.get("scheduled_at"))
    plan2_at = parse_iso_datetime(plan2.get("scheduled_at"))
    rec.require(
        plan1_at is not None
        and plan2_at is not None
        and abs((plan2_at - plan1_at).total_seconds() - 4 * 3600) <= 1.0,
        "前置：C14 相邻两条执行计划严格间隔 4 小时",
        f"plan1={plan1_no}@{plan1.get('scheduled_at')} "
        f"plan2={plan2_no}@{plan2.get('scheduled_at')}",
    )

    def worker(idx: int) -> HttpResult:
        target_plan_no = plan1_no if idx < plan1_threads else plan2_no
        return client.post(
            f"/api/v1/clinical/execution-plans/{urllib.parse.quote(target_plan_no)}/execute",
            token=env.tokens["nurse"],
            json_body={
                "batch_no": batch_no,
                "patient_no": patient_no,
                "scanned_patient_no": patient_no,
                "dose_given": "2.0g",
                "route": "静滴",
                "verification_note": "五查八对：患者/床号/药名/剂量/途径/时间/批号/效期核对无误",
                "note": "C14 Q4H 相邻计划并发过密执行竞争",
            },
        )

    results, elapsed_ms = run_burst(n, worker)
    plan1_results = results[:plan1_threads]
    plan2_results = results[plan1_threads:]
    rec.elapsed_ms = elapsed_ms
    rec.status_dist = status_distribution(results)
    rec.server_errors_5xx = count_5xx(results)
    network = count_network_errors(results)
    deadlock_hits = [
        r
        for r in results
        if "deadlock" in (r.text or "").lower()
        or "deadlock" in (r.error or "").lower()
    ]
    success = sum(1 for r in results if r.status == 201)
    reject_400 = sum(1 for r in results if r.status == 400)
    unexpected = [r for r in results if r.status not in (201, 400)]

    rec.check(
        rec.server_errors_5xx == 0 and network == 0 and not deadlock_hits,
        "C14 Q4H 相邻计划并发过密执行 0 次 HTTP 500 / 死锁 / 网络异常",
        f"5xx={rec.server_errors_5xx} network={network} "
        f"deadlock={len(deadlock_hits)} dist={dist_text(rec.status_dist)}",
    )
    rec.check(
        success == 1 and reject_400 == n - 1 and not unexpected,
        "C14 12 路并发执行精确仅 1 条成功 (201)，其余 11 路全部 400 优雅拒绝",
        f"201×{success} 400×{reject_400} "
        f"unexpected={[(r.status, r.brief(80)) for r in unexpected[:3]]}",
    )

    plans_after_resp = client.get(
        url_with(
            "/api/v1/clinical/execution-plans",
            {"order_no": order_no, "limit": 100},
        ),
        token=env.tokens["nurse"],
    )
    plan_rows = [
        r
        for r in as_list(as_dict(plans_after_resp).get("results"))
        if isinstance(r, dict) and str(r.get("order_no") or "") == order_no
    ]
    executed_plans = [r for r in plan_rows if r.get("status") == "EXECUTED"]
    winner_plan_no = str(executed_plans[0].get("plan_no") or "") if len(executed_plans) == 1 else ""

    mar_resp = client.get(
        url_with(
            "/api/v1/clinical/nursing/mar",
            {"order_no": order_no, "limit": 100},
        ),
        token=env.tokens["nurse"],
    )
    mar_rows = [
        r
        for r in as_list(as_dict(mar_resp).get("results"))
        if isinstance(r, dict) and r.get("order_no") == order_no
    ]
    rec.check(
        plans_after_resp.status == 200
        and mar_resp.status == 200
        and len(executed_plans) == 1
        and len(mar_rows) == 1,
        "C14 双计划并发后医嘱 MAR 精确为 1 条且仅 1 条计划 EXECUTED",
        f"executed={len(executed_plans)} winner={winner_plan_no} mar={len(mar_rows)}",
    )

    losing_results = (
        plan2_results
        if winner_plan_no == plan1_no
        else plan1_results
        if winner_plan_no == plan2_no
        else []
    )
    losing_codes = [extract_error_code(r) for r in losing_results]
    rec.check(
        bool(losing_results)
        and all(r.status == 400 for r in losing_results)
        and all(code == "min_dose_interval_violation" for code in losing_codes),
        "C14 另一条相邻计划全部被 400 min_dose_interval_violation 阻断（绝不允许毫秒内连续给药 2 次）",
        f"winner={winner_plan_no} losing_codes={sorted(set(losing_codes))} "
        f"losing_status={status_distribution(losing_results)}",
    )

    rec.metrics.update(
        {
            "order_no": order_no,
            "plan1_no": plan1_no,
            "plan2_no": plan2_no,
            "winner_plan_no": winner_plan_no,
            "batch_no": batch_no,
            "patient_no": patient_no,
            "success": success,
            "rejects": reject_400,
            "mar_count": len(mar_rows),
            "executed_plans": len(executed_plans),
        }
    )
    rec.key_metrics = (
        f"201×{success}/400×{reject_400}, MAR={len(mar_rows)}, "
        f"winner={winner_plan_no or '-'}, 过密阻断=min_dose_interval_violation"
    )


# ===========================================================================
# 用例执行封装 / 预检
# ===========================================================================
def preflight(env: TestEnv) -> bool:
    print(f"[PREFLIGHT] 目标服务：{env.base_url}，运行标识：{env.run_tag}", flush=True)
    health = env.client.get("/api/v1/health")
    if health.status != 200 or not (
        isinstance(health.data, dict)
        and health.data.get("status") == "ok"
        and health.data.get("database") == "ok"
    ):
        print(f"  [FAIL] GET /api/v1/health — {health.brief()}", flush=True)
        return False
    print(
        f"  [PASS] GET /api/v1/health status=ok database=ok",
        flush=True,
    )

    demo = env.client.get("/api/v1/auth/demo-accounts")
    accounts: List[Dict[str, Any]] = []
    if demo.status == 200 and isinstance(demo.data, dict):
        accounts = [
            a for a in as_list(demo.data.get("accounts")) if isinstance(a, dict)
        ]
    if not accounts:
        fallback_users = [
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
        accounts = [
            {"username": u, "role": r, "demo_password": "DawnHis@2026"}
            for u, r in fallback_users
        ]

    credentials: List[Tuple[str, str]] = []
    for acct in accounts:
        username = str(acct.get("username") or "").strip()
        password = str(acct.get("demo_password") or "DawnHis@2026")
        if not username:
            continue
        credentials.append((username, password))
        resp = env.client.post(
            "/api/v1/auth/login",
            json_body={"username": username, "password": password},
        )
        token = str(as_dict(resp).get("token") or "")
        if resp.status != 200 or not token:
            print(
                f"  [FAIL] 演示账号登录 {username} — {resp.brief()}",
                flush=True,
            )
            return False
        env.tokens[username] = token

    env.accounts = accounts
    env.credentials = credentials
    if len(env.tokens) < len(credentials):
        print("  [FAIL] 演示账号令牌不完整", flush=True)
        return False
    print(
        f"  [PASS] {len(env.tokens)} 个演示账号 JWT 登录成功",
        flush=True,
    )
    return True


def execute_case(
    env: TestEnv,
    case_id: str,
    title: str,
    fn: Callable[[TestEnv, CaseRecorder], None],
) -> CaseRecorder:
    print("\n" + "=" * 74, flush=True)
    print(f"[{case_id}] {title}", flush=True)
    print("-" * 74, flush=True)
    rec = CaseRecorder(case_id, title)
    started = time.perf_counter()
    try:
        fn(env, rec)
    except CaseAbort:
        pass
    except Exception as exc:  # noqa: BLE001
        rec.check(False, "未预期异常", f"{type(exc).__name__}: {exc}")
    if rec.elapsed_ms <= 0:
        rec.elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
    verdict = "PASS" if rec.passed else "FAIL"
    print(
        f"[{case_id} RESULT] {verdict} — 断言 {rec.passed_checks}/{rec.total_checks}，"
        f"5xx={rec.server_errors_5xx}，耗时={rec.elapsed_ms:.1f}ms",
        flush=True,
    )
    return rec


# ===========================================================================
# Markdown 汇总表与报告
# ===========================================================================
def _md_cell(value: Any) -> str:
    text = str(value if value is not None else "")
    return text.replace("|", "\\|").replace("\n", " ").strip()


def current_git_commit() -> str:
    """读取当前仓库短提交号，失败时返回 unknown（不阻断压测报告生成）。"""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        value = (proc.stdout or "").strip()
        if proc.returncode == 0 and value:
            return value
    except Exception:  # noqa: BLE001
        pass
    return "unknown"


def build_summary_table(results: Sequence[CaseRecorder]) -> str:
    lines = [
        "| 用例 | 场景 | 并发数 | 结果 | 成功/拦截状态分布 | 5xx | 耗时(ms) | 关键延迟/业务指标 |",
        "| --- | --- | ---: | :---: | --- | ---: | ---: | --- |",
    ]
    for rec in results:
        verdict = "PASS" if rec.passed else "FAIL"
        lines.append(
            "| {case} | {title} | {conc} | {verdict} | {dist} | {c5} | {elapsed} | {metrics} |".format(
                case=_md_cell(rec.case_id),
                title=_md_cell(rec.title),
                conc=_md_cell(rec.concurrency),
                verdict=verdict,
                dist=_md_cell(rec.table_status_dist()),
                c5=_md_cell(rec.server_errors_5xx),
                elapsed=f"{rec.elapsed_ms:.1f}",
                metrics=_md_cell(rec.key_metrics or "-"),
            )
        )
    return "\n".join(lines)


def build_report(
    env: TestEnv,
    results: Sequence[CaseRecorder],
    started_at: str,
    total_elapsed_ms: float,
    command_text: str = "",
) -> str:
    passed_cases = sum(1 for r in results if r.passed)
    c08 = next((r for r in results if r.case_id == "C08"), None)
    git_commit = current_git_commit()
    finished_at = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
    lines: List[str] = []
    lines.append("# Dawn HIS v2.3 医院级高并发与跨资源交叉竞态压力测试报告")
    lines.append("")
    lines.append(f"- Git Commit：`{git_commit}`")
    lines.append(f"- 执行时间：`{started_at}`（完成时间：`{finished_at}`）")
    lines.append(f"- 测试命令：`{command_text or 'python3 scripts/stress-test.py'}`")
    lines.append(f"- 目标地址：`{env.base_url}`")
    lines.append(f"- 运行标识：`{env.run_tag}`")
    lines.append(f"- 总耗时：`{total_elapsed_ms:.1f} ms`")
    lines.append(
        f"- 总体结果：**{passed_cases}/{len(results)} PASS**"
        f"（退出码 {'0' if passed_cases == len(results) else '1'}）"
    )
    lines.append("")
    lines.append("## 一、汇总表")
    lines.append("")
    lines.append(build_summary_table(results))
    lines.append("")

    if c08 is not None:
        sse = (c08.metrics or {}).get("sse") or {}
        bench = (c08.metrics or {}).get("benchmark") or {}
        lines.append("## 二、C08 吞吐与延迟基准明细")
        lines.append("")
        lines.append("### C08(a) 20 路并发 SSE 长连接扇出")
        lines.append("")
        lines.append(f"- 终端会话建立：`{sse.get('sessions', 0)}/20`（10 公共屏 + 10 员工工作站）")
        lines.append(f"- 健康连接：`{sse.get('healthy', 0)}/20`")
        lines.append(f"- 推送样本数：`{sse.get('samples', 0)}/25`（缺失 `{sse.get('missing', 0)}`）")
        lines.append(
            f"- 端到端推送延迟：p50=`{sse.get('p50', 0)} ms`，"
            f"p95=`{sse.get('p95', 0)} ms`，max=`{sse.get('max', 0)} ms`"
        )
        lines.append(
            f"- 公共屏推送帧：`{sse.get('public_frames', 0)}`，"
            f"PII 泄露字段：`{sse.get('leaked_keys', [])}`，"
            f"明文命中：`{sse.get('plaintext_hits', [])}`"
        )
        lines.append("")
        lines.append("### C08(b) 20 VU 混合业务吞吐基准（240 请求）")
        lines.append("")
        lines.append(f"- 总请求数：`{bench.get('total', 0)}`")
        lines.append(
            f"- 成功率：`{bench.get('success_rate', 0)}%`"
            f"（2xx={bench.get('success', 0)}，HTTP 200={bench.get('success_200', 0)}）"
        )
        lines.append(f"- 5xx 数量：`{bench.get('5xx', 0)}`")
        lines.append(f"- 吞吐 QPS：`{bench.get('qps', 0)}`")
        lat = bench.get("latency") or {}
        lines.append(
            f"- 延迟：p50=`{bench.get('p50', 0)} ms`，"
            f"p95=`{bench.get('p95', 0)} ms`，"
            f"p99=`{bench.get('p99', 0)} ms`，"
            f"max=`{lat.get('max', 0)} ms`，avg=`{lat.get('avg', 0)} ms`"
        )
        per_ep = bench.get("per_endpoint") or {}
        if per_ep:
            lines.append("")
            lines.append("| 接口 | 请求数 | 2xx | 5xx |")
            lines.append("| --- | ---: | ---: | ---: |")
            for label, item in sorted(per_ep.items()):
                lines.append(
                    f"| `{label}` | {item.get('count', 0)} | {item.get('ok', 0)} | {item.get('5xx', 0)} |"
                )
        lines.append("")

    lines.append("## 三、C01–C14 用例断言明细")
    lines.append("")
    for rec in results:
        verdict = "PASS" if rec.passed else "FAIL"
        lines.append(f"### {rec.case_id} · {rec.title} — **{verdict}**")
        lines.append("")
        lines.append(f"- 并发数：`{rec.concurrency}`")
        lines.append(f"- 状态分布：`{rec.table_status_dist()}`")
        lines.append(f"- 5xx：`{rec.server_errors_5xx}`")
        lines.append(f"- 耗时：`{rec.elapsed_ms:.1f} ms`")
        lines.append(f"- 关键指标：`{rec.key_metrics or '-'}`")
        lines.append("")
        lines.append("| 断言 | 结果 | 详情 |")
        lines.append("| --- | :---: | --- |")
        for ok, desc, detail in rec.checks:
            lines.append(
                f"| {_md_cell(desc)} | {'PASS' if ok else 'FAIL'} | {_md_cell(detail or '-')} |"
            )
        lines.append("")
    lines.append("## 四、说明")
    lines.append("")
    lines.append(
        "- 全部场景仅通过真实 HTTP API 与 PostgreSQL 事务/行锁触发并发竞争，未直接访问数据库；"
    )
    lines.append(
        "- 并发规模控制在 10–24 线程、单轮请求约 500–650 次，适配笔记本静音模式压测；"
        "C09–C14 额外验证跨资源交叉竞争（门诊/住院发药 vs 退费、停嘱 vs 执行计划、"
        "同一患者双床、并发转床、Q4H 相邻计划并发过密执行）下的严格互斥与 0 死锁。"
    )
    lines.append("")
    return "\n".join(lines)


# ===========================================================================
# CLI 入口
# ===========================================================================
def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Dawn HIS v2.3 医院级高并发与跨资源交叉竞态压力测试套件 (C01–C14)"
    )
    parser.add_argument(
        "--base-url",
        default="http://localhost:8080",
        help="Dawn HIS 统一入口地址（默认 http://localhost:8080）",
    )
    parser.add_argument(
        "--report",
        default="",
        help="可选：输出结构化 Markdown 压测报告路径",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="单请求超时秒数（默认 30）",
    )
    args = parser.parse_args(argv)

    # 语义化 stdout UTF-8（避免非 UTF-8 终端打印中文断言异常）
    try:
        if hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    raw_argv = (
        list(sys.argv)
        if argv is None
        else ["scripts/stress-test.py", *list(argv)]
    )
    command_text = "python3 " + " ".join(shlex.quote(str(part)) for part in raw_argv)

    env = TestEnv(args.base_url, args.timeout)
    started_at = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
    print("=" * 74)
    print("Dawn HIS v2.3 医院级高并发与跨资源交叉竞态压力测试套件 (C01–C14)")
    print("=" * 74)

    if not preflight(env):
        print("\n[ABORT] 预检失败，无法执行压测。")
        return 1

    cases: List[Tuple[str, str, Callable[[TestEnv, CaseRecorder], None]]] = [
        ("C01", "自助机高并发抢号防超卖（Schedule Quota Oversell Race）", case_c01),
        ("C02", "门诊医生高并发抢叫号防双接诊（Queue Call-Next Race）", case_c02),
        ("C03", "药房高并发发药防双发与防负库存（FEFO Double-Dispense Race）", case_c03),
        ("C04", "住院护士高并发重复扫码给药防双给药（MAR Double-Administration Race）", case_c04),
        ("C05", "住院高并发抢占同一空床（Bed Double-Admission Race）", case_c05),
        ("C06", "财务医保高并发幂等结算/防双退费/防预支透支/防重复日结", case_c06),
        ("C07", "等保审计哈希链高并发写入完整性压测（Audit Hash Chain Concurrency）", case_c07),
        ("C08", "多设备高并发 SSE 长连接扇出 + 混合业务吞吐基准", case_c08),
        ("C09", "交叉竞争：药房发药 vs 收费退费并发竞争（Dispense vs Refund Cross-Race）", case_c09),
        ("C10", "交叉竞争：医生停嘱 vs 护士执行计划并发竞争（Stop-Order vs Execute-Plan Cross-Race）", case_c10),
        ("C11", "交叉竞争：同一患者并发抢占两张不同空床（Single-Patient Multi-Bed Cross-Race）", case_c11),
        ("C12", "交叉竞争：IPD 住院发药 vs 退费并发竞争（IPD Dispense vs Refund Cross-Race）", case_c12),
        ("C13", "交叉竞争：并发转床交叉竞争（Transfer-Bed Cross-Race）", case_c13),
        ("C14", "交叉竞争：Q4H 相邻执行计划并发过密执行（Q4H Adjacent-Plan Dense Dosing Race）", case_c14),
    ]

    suite_started = time.perf_counter()
    results: List[CaseRecorder] = []
    for case_id, title, fn in cases:
        results.append(execute_case(env, case_id, title, fn))
    total_elapsed_ms = round((time.perf_counter() - suite_started) * 1000.0, 2)

    passed_cases = sum(1 for r in results if r.passed)
    all_passed = passed_cases == len(results) and all(
        r.server_errors_5xx == 0 for r in results
    )

    print("\n" + "=" * 74, flush=True)
    print("压测汇总（Markdown）", flush=True)
    print("=" * 74, flush=True)
    summary_table = build_summary_table(results)
    print(summary_table, flush=True)
    print(
        f"\n总计：{passed_cases}/{len(results)} PASS，"
        f"总耗时={total_elapsed_ms:.1f}ms，最终退出码={'0' if all_passed else '1'}",
        flush=True,
    )

    if args.report:
        report_text = build_report(
            env,
            results,
            started_at,
            total_elapsed_ms,
            command_text=command_text,
        )
        report_path = os.path.abspath(os.path.expanduser(args.report))
        try:
            os.makedirs(os.path.dirname(report_path), exist_ok=True)
            with open(report_path, "w", encoding="utf-8") as fh:
                fh.write(report_text)
            print(f"报告已写入：{report_path}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(
                f"[FAIL] 写入报告失败：{report_path} — {type(exc).__name__}: {exc}",
                flush=True,
            )
            return 1

    return 0 if all_passed else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n[INTERRUPTED] 用户中断压测。", file=sys.stderr)
        sys.exit(130)
