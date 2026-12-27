#!/usr/bin/env python3
"""Dawn HIS v3.1 只读性能基线与改造前后对比脚本（默认纯内存 SQLite）。

覆盖 4 类指标：
  1. orders_med.schedules.list_plans（护士无参队列，N=10/50/150）
  2. diagnostics.list_specimens / access_workqueue（技师与护士无参队列，N=10/50/150）
  3. gateway.services.patient_context.build_patient_context
  4. frontend/dist/assets/ 首屏主 JS/CSS 原始字节与 gzip 字节

用法：
  python3 scripts/bench_v31_baseline.py --save v31-perf-baseline.json
  python3 scripts/bench_v31_baseline.py --compare v31-perf-baseline.json
"""

from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import statistics
import sys
import time
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
FRONTEND_DIST = ROOT / "frontend" / "dist"
SIZES = (10, 50, 150)

# 强制纯内存 SQLite，避免脚本误连或污染线上数据库。
os.environ["DAWN_DB_ENGINE"] = "sqlite"
os.environ["DAWN_SQLITE_NAME"] = ":memory:"
os.environ.setdefault("DAWN_DEMO_MODE", "true")
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "dawn_his.settings")
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

import django  # noqa: E402

django.setup()

from django.core.management import call_command  # noqa: E402
from django.db import connection  # noqa: E402
from django.test.utils import CaptureQueriesContext  # noqa: E402
from django.utils import timezone  # noqa: E402

from apps.diagnostics import facade as diagnostics  # noqa: E402
from apps.diagnostics.models import Specimen  # noqa: E402
from apps.gateway.services.patient_context import build_patient_context  # noqa: E402
from apps.kernel.models import Department, StaffUser  # noqa: E402
from apps.orders_med import facade as orders  # noqa: E402
from apps.orders_med.models import ClinicalOrder, OrderExecutionPlan  # noqa: E402
from apps.patient_resource.models import Encounter, Patient  # noqa: E402


def _new_id() -> str:
    return str(uuid4())


def _mk_staff(dept, username: str, role: str, license_no: str = "") -> StaffUser:
    return StaffUser.objects.create(
        username=username,
        password="!",
        staff_no=f"BENCH-{username}",
        role=role,
        display_name=username,
        department=dept,
        license_no=license_no,
        is_active=True,
    )


def _seed_base() -> dict:
    dept = Department.objects.create(code="BENCH-ED", name="基准急诊科")
    nurse = _mk_staff(dept, "bench_nurse", "nurse", "BENCH-LIC-N1")
    tech = _mk_staff(dept, "bench_tech", "technician")
    doc = _mk_staff(dept, "bench_doc", "outpatient_doc", "BENCH-LIC-D1")
    patient = Patient.objects.create(
        mrn=f"BENCHMRN-{uuid4().hex[:8]}",
        name="基准患者",
        birth_date=timezone.localdate() - timedelta(days=365 * 45),
        sex="M",
        status="ACTIVE",
        department_code=dept.code,
    )
    encounter = Encounter.objects.create(
        patient=patient,
        department_code=dept.code,
        attending_id=doc.pk,
        mode="OUTPATIENT",
        status="ACTIVE",
        started_at=timezone.now(),
    )
    return {
        "dept": dept,
        "nurse": nurse,
        "tech": tech,
        "doc": doc,
        "patient": patient,
        "encounter": encounter,
    }


def _create_plans(base: dict, count: int) -> None:
    now = timezone.now()
    local_now = timezone.localtime(now)
    orders_to_create = [
        ClinicalOrder(
            encounter_id=base["encounter"].pk,
            patient_id=base["patient"].pk,
            order_no=f"BENCH-ORD-{uuid4().hex[:10]}",
            order_type="DRUG",
            drug_code="BENCH-DRUG",
            dose=Decimal("10"),
            dose_unit="mg",
            route="PO",
            freq_code="QD",
            status="ACTIVE",
            review_status="APPROVED",
            authorized_qty=Decimal("1"),
            created_by=base["doc"].pk,
            created_at=now,
            updated_at=now,
            version=1,
        )
        for _ in range(count)
    ]
    ClinicalOrder.objects.bulk_create(orders_to_create)
    plans = [
        OrderExecutionPlan(
            order=order,
            seq=1,
            planned_at=now + timedelta(minutes=index),
            local_date=local_now.date(),
            local_time=local_now.time(),
            rule_type="QD",
            status="READY",
            max_doses=1,
            max_daily_dose=Decimal("0"),
            min_interval_minutes=0,
            window_seconds=0,
            created_at=now,
            updated_at=now,
            version=1,
        )
        for index, order in enumerate(orders_to_create)
    ]
    OrderExecutionPlan.objects.bulk_create(plans)


def _clear_plans() -> None:
    OrderExecutionPlan.objects.all().delete()
    ClinicalOrder.objects.all().delete()


def _create_specimens(base: dict, count: int) -> None:
    now = timezone.now()
    Specimen.objects.bulk_create([
        Specimen(
            barcode=f"BENCH-SPEC-{uuid4().hex[:12]}",
            order_id=uuid4(),
            patient_id=base["patient"].pk,
            encounter_id=base["encounter"].pk,
            status="APPLIED",
            item_codes=["K", "NA"],
            created_at=now,
            updated_at=now,
            version=1,
        )
        for _ in range(count)
    ])


def _clear_specimens() -> None:
    Specimen.objects.all().delete()


def _measure(fn, *, samples: int = 1, warmup: bool = False) -> dict:
    if warmup:
        fn()
    sql_counts: list[int] = []
    times_ms: list[float] = []
    result = None
    for _ in range(samples):
        # 清空 queries_log，避免长跑超过 Django 9000 条 deque 上限导致计数截断/告警。
        connection.queries_log.clear()
        with CaptureQueriesContext(connection) as captured:
            started = time.perf_counter()
            result = fn()
            elapsed_ms = (time.perf_counter() - started) * 1000
        sql_counts.append(len(captured))
        times_ms.append(elapsed_ms)
        connection.queries_log.clear()
    return {
        "sql_queries": int(sql_counts[-1]),
        "elapsed_ms": round(float(statistics.median(times_ms)), 3),
        "min_ms": round(float(min(times_ms)), 3),
        "max_ms": round(float(max(times_ms)), 3),
        "samples": samples,
        "_result": result,
    }


def _public(metric: dict) -> dict:
    return {k: v for k, v in metric.items() if not k.startswith("_")}


def _frontend_metrics() -> dict:
    assets = FRONTEND_DIST / "assets"
    if not FRONTEND_DIST.exists() or not assets.exists():
        return {
            "status": "not_built",
            "js_file": None,
            "js_bytes": None,
            "js_gzip_bytes": None,
            "css_file": None,
            "css_bytes": None,
            "css_gzip_bytes": None,
        }
    html = FRONTEND_DIST / "index.html"
    js_name = css_name = None
    if html.exists():
        text = html.read_text(encoding="utf-8", errors="replace")
        match = re.search(r'src="/assets/(index-[^"]+\.js)"', text)
        if match:
            js_name = match.group(1)
        match = re.search(r'href="/assets/(index-[^"]+\.css)"', text)
        if match:
            css_name = match.group(1)
    if not js_name:
        candidates = sorted(assets.glob("index-*.js"))
        js_name = candidates[0].name if candidates else None
    if not css_name:
        candidates = sorted(assets.glob("index-*.css"))
        css_name = candidates[0].name if candidates else None
    if not js_name or not css_name:
        return {
            "status": "not_built",
            "js_file": None,
            "js_bytes": None,
            "js_gzip_bytes": None,
            "css_file": None,
            "css_bytes": None,
            "css_gzip_bytes": None,
        }
    js_path = assets / js_name
    css_path = assets / css_name
    js_raw = js_path.read_bytes()
    css_raw = css_path.read_bytes()
    return {
        "status": "measured",
        "js_file": js_name,
        "js_bytes": len(js_raw),
        "js_gzip_bytes": len(gzip.compress(js_raw, compresslevel=9)),
        "css_file": css_name,
        "css_bytes": len(css_raw),
        "css_gzip_bytes": len(gzip.compress(css_raw, compresslevel=9)),
    }


def collect_metrics() -> dict:
    call_command("migrate", verbosity=0, interactive=False)
    base = _seed_base()
    metrics: dict[str, dict] = {}

    # 3. patient_context：固定单患者/单就诊/空业务事实的最小聚合快照。
    ctx_metric = _measure(
        lambda: build_patient_context(base["nurse"], encounter_id=str(base["encounter"].pk)),
        samples=3,
        warmup=True,
    )
    ctx_result = ctx_metric.pop("_result") or {}
    ctx_metric["keys"] = sorted(ctx_result.keys()) if isinstance(ctx_result, dict) else []
    metrics["gateway.patient_context.build_patient_context"] = _public(ctx_metric)

    # 1. schedules.list_plans：护士无参病区待执行计划队列。
    for size in SIZES:
        _clear_plans()
        _create_plans(base, size)
        metric = _measure(
            lambda: orders.list_plans(None, actor=base["nurse"]),
            samples=3,
            warmup=True,
        )
        result = metric.pop("_result") or {}
        metric["rows"] = int(result.get("count") or 0)
        metric["items"] = int(result.get("count") or 0)
        metrics[f"orders_med.schedules.list_plans.nurse.no_arg.n{size}"] = _public(metric)

    _clear_plans()

    # 2. diagnostics.list_specimens / access_workqueue：技师与护士无参队列。
    for size in SIZES:
        _clear_specimens()
        _create_specimens(base, size)
        for label, actor in (("technician", base["tech"]), ("nurse", base["nurse"])):
            metric = _measure(
                lambda actor=actor: diagnostics.list_specimens(actor),
                samples=1,
                warmup=False,
            )
            result = metric.pop("_result") or {}
            metric["count"] = int(result.get("count") or 0)
            metrics[f"diagnostics.list_specimens.{label}.no_arg.n{size}"] = _public(metric)

    _clear_specimens()
    metrics["frontend.dist.main_bundle"] = _frontend_metrics()
    return {
        "schema_version": 1,
        "script": "scripts/bench_v31_baseline.py",
        "environment": {
            "db_engine": "sqlite",
            "db_name": ":memory:",
            "django": django.get_version(),
            "python": sys.version.split()[0],
        },
        "sizes": list(SIZES),
        "metrics": metrics,
    }


def _fmt_num(value, digits: int = 1) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def _delta(before, after):
    if before in (None, "-") or after in (None, "-"):
        return None
    return after - before


def print_compare(before_doc: dict, after_doc: dict) -> None:
    before = before_doc.get("metrics") or {}
    after = after_doc.get("metrics") or {}
    print("")
    print("=== 改造前 vs 改造后量化对比（SQL 次数 / 耗时 ms） ===")
    header = (
        f"{'指标':<56} {'SQL前':>6} {'SQL后':>6} {'SQLΔ':>6} "
        f"{'ms前':>10} {'ms后':>10} {'msΔ':>10}"
    )
    print(header)
    print("-" * len(header))
    for name in sorted(set(before) | set(after)):
        if name.startswith("frontend."):
            continue
        b = before.get(name) or {}
        a = after.get(name) or {}
        b_sql, a_sql = b.get("sql_queries"), a.get("sql_queries")
        b_ms, a_ms = b.get("elapsed_ms"), a.get("elapsed_ms")
        d_sql = _delta(b_sql, a_sql)
        d_ms = _delta(b_ms, a_ms)
        delta_ms_text = f"{d_ms:+.1f}" if isinstance(d_ms, (int, float)) else "-"
        print(
            f"{name:<56} {_fmt_num(b_sql, 0):>6} {_fmt_num(a_sql, 0):>6} "
            f"{_fmt_num(d_sql, 0):>6} {_fmt_num(b_ms, 2):>10} {_fmt_num(a_ms, 2):>10} "
            f"{delta_ms_text:>10}"
        )

    print("")
    print("=== 改造前 vs 改造后量化对比（前端主包原始字节 / gzip 字节） ===")
    fb = before.get("frontend.dist.main_bundle") or {}
    fa = after.get("frontend.dist.main_bundle") or {}
    f_header = (
        f"{'资源':<40} {'状态前':>10} {'状态后':>10} {'原始前':>10} {'原始后':>10} "
        f"{'原始Δ':>10} {'gzip前':>9} {'gzip后':>9} {'gzipΔ':>9}"
    )
    print(f_header)
    print("-" * len(f_header))
    for label, raw_key, gz_key, file_key in (
        ("主 JS (index-*.js)", "js_bytes", "js_gzip_bytes", "js_file"),
        ("主 CSS (index-*.css)", "css_bytes", "css_gzip_bytes", "css_file"),
    ):
        b_status = fb.get("status", "missing")
        a_status = fa.get("status", "missing")
        b_raw, a_raw = fb.get(raw_key), fa.get(raw_key)
        b_gz, a_gz = fb.get(gz_key), fa.get(gz_key)
        d_raw = _delta(b_raw, a_raw)
        d_gz = _delta(b_gz, a_gz)
        d_raw_text = f"{d_raw:+d}" if isinstance(d_raw, int) else "-"
        d_gz_text = f"{d_gz:+d}" if isinstance(d_gz, int) else "-"
        label_text = f"{label} [{fa.get(file_key) or fb.get(file_key) or '-'}]"
        print(
            f"{label_text:<40} {b_status:>10} {a_status:>10} "
            f"{_fmt_num(b_raw, 0):>10} {_fmt_num(a_raw, 0):>10} {d_raw_text:>10} "
            f"{_fmt_num(b_gz, 0):>9} {_fmt_num(a_gz, 0):>9} {d_gz_text:>9}"
        )
    print("")


def print_summary(doc: dict) -> None:
    print("Dawn HIS v3.1 性能基线采集完成：")
    for name, metric in doc["metrics"].items():
        if name.startswith("frontend."):
            print(
                f"  - {name}: status={metric.get('status')} "
                f"js={metric.get('js_bytes')}B/gzip={metric.get('js_gzip_bytes')}B "
                f"css={metric.get('css_bytes')}B/gzip={metric.get('css_gzip_bytes')}B"
            )
        else:
            print(
                f"  - {name}: sql={metric.get('sql_queries')} "
                f"elapsed_ms={metric.get('elapsed_ms')}"
            )


def main() -> int:
    parser = argparse.ArgumentParser(description="Dawn HIS v3.1 性能基线与对比")
    parser.add_argument("--save", metavar="PATH", help="保存本次基线 JSON 到指定路径")
    parser.add_argument("--compare", metavar="BASELINE", help="与指定基线对比并打印量化表")
    args = parser.parse_args()

    current = collect_metrics()

    if args.save:
        save_path = Path(args.save)
        if not save_path.is_absolute():
            save_path = ROOT / save_path
        save_path.parent.mkdir(parents=True, exist_ok=True)
        save_path.write_text(
            json.dumps(current, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"基线已保存：{save_path}")

    if args.compare:
        compare_path = Path(args.compare)
        if not compare_path.is_absolute():
            compare_path = ROOT / compare_path
        before_doc = json.loads(compare_path.read_text(encoding="utf-8"))
        print_compare(before_doc, current)
    elif not args.save:
        print_summary(current)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
