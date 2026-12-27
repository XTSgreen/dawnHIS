"""dawn_worker 双环运行时：Outbox 唤醒投影环与独立 housekeeping 环。"""

from __future__ import annotations

import inspect
import logging
import threading

import django.db
from django.conf import settings
from django.db import connection
from django.utils import timezone

from apps.kernel.models import OutboxEvent

from .outbox_projector import process_outbox_once, run_scheduled_housekeeping

logger = logging.getLogger(__name__)

OUTBOX_NOTIFY_CHANNEL = "dawn_outbox"
DEFAULT_FALLBACK_INTERVAL = 5.0
DEFAULT_HOUSEKEEPING_INTERVAL = 15.0
_RECONNECT_BACKOFF_SECONDS = 0.1
_IDLE_BACKOFF_SECONDS = 0.1


def close_old_connections() -> None:
    """清理失效 ORM 连接；保留模块级别名便于测试替身替换。"""
    try:
        django.db.close_old_connections()
    except Exception:
        logger.debug("close_old_connections skipped", exc_info=True)


def _supports_stop_event(fn) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "stop_event" in params or any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
    )


def get_next_outbox_wait_seconds(fallback_seconds: float = 5.0) -> float:
    """计算距离下一条待投递 Outbox 事件的等待秒数。"""
    fallback = max(0.0, float(fallback_seconds))
    next_at = (
        OutboxEvent.objects.filter(status=OutboxEvent.STATUS_PENDING)
        .order_by("available_at")
        .values_list("available_at", flat=True)
        .first()
    )
    if next_at is None:
        return fallback
    now = timezone.now()
    if next_at <= now:
        return 0.0
    remaining = (next_at - now).total_seconds()
    return min(fallback, max(0.05, remaining))


def drain_outbox(limit: int = 100, processor=None, stop_event=None) -> dict:
    """满批连续排空 Outbox，避免持续高流量下的事件饥饿；允许优雅中断。"""
    processor = processor or process_outbox_once
    try:
        batch_limit = max(1, int(limit or 100))
    except (TypeError, ValueError):
        batch_limit = 100
    totals = {
        "batches": 0, "processed": 0, "published": 0, "failed": 0, "dead": 0,
    }
    while True:
        if stop_event is not None and stop_event.is_set():
            break
        stats = processor(limit=batch_limit) or {}
        totals["batches"] += 1
        for key in ("processed", "published", "failed", "dead"):
            totals[key] += int(stats.get(key, 0) or 0)
        if int(stats.get("processed", 0) or 0) < batch_limit:
            break
    return totals


def open_pg_notify_connection():
    """为 PostgreSQL 建立独立的 autocommit LISTEN 连接；非 PG 返回 None。"""
    if connection.vendor != "postgresql":
        return None
    import psycopg

    config = settings.DATABASES["default"]
    kwargs = {"dbname": config.get("NAME"), "autocommit": True}
    for setting_key, param_key in (
        ("USER", "user"),
        ("PASSWORD", "password"),
        ("HOST", "host"),
        ("PORT", "port"),
    ):
        value = config.get(setting_key)
        if value not in (None, ""):
            kwargs[param_key] = value
    conn = psycopg.connect(**kwargs)
    try:
        with conn.cursor() as cursor:
            cursor.execute(f"LISTEN {OUTBOX_NOTIFY_CHANNEL}")
    except Exception:
        conn.close()
        raise
    return conn


def run_projector_loop(
    *,
    limit: int = 100,
    fallback_interval: float = DEFAULT_FALLBACK_INTERVAL,
    stop_event=None,
    connect_fn=None,
    drain_fn=None,
    wait_fn=None,
) -> None:
    """监听唤醒或定时轮询驱动 Outbox 排空；监听失败自动降级补扫并重连。"""
    connect = connect_fn or open_pg_notify_connection
    drain = drain_fn or drain_outbox
    wait_seconds_fn = wait_fn or get_next_outbox_wait_seconds
    stop = stop_event if stop_event is not None else threading.Event()
    fallback = max(0.0, float(fallback_interval))
    drain_accepts_stop = _supports_stop_event(drain)
    conn = None

    try:
        while not stop.is_set():
            try:
                if conn is None:
                    try:
                        conn = connect()
                    except Exception as exc:
                        conn = None
                        close_old_connections()
                        logger.warning(
                            "dawn_worker notify listener connect failed: %s; fallback polling",
                            exc,
                        )
                if drain_accepts_stop:
                    stats = drain(limit=limit, stop_event=stop)
                else:
                    stats = drain(limit=limit)
                if stop.is_set():
                    break
                processed = int((stats or {}).get("processed", 0) or 0)
                timeout = max(0.0, float(wait_seconds_fn(fallback)))
                if processed == 0 and timeout <= 0.0:
                    stop.wait(_IDLE_BACKOFF_SECONDS)
                    continue
                if conn is None:
                    stop.wait(min(fallback, timeout))
                    continue
                if timeout > 0:
                    gen = conn.notifies(timeout=timeout, stop_after=1)
                    try:
                        for _ in gen:
                            break
                    finally:
                        if hasattr(gen, "close"):
                            gen.close()
                else:
                    stop.wait(0)
            except Exception as exc:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                    conn = None
                close_old_connections()
                logger.warning(
                    "dawn_worker projector loop error: %s; reconnecting", exc
                )
                if stop.wait(_RECONNECT_BACKOFF_SECONDS):
                    break
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
            conn = None
        close_old_connections()


def run_housekeeping_loop(
    *,
    interval: float = DEFAULT_HOUSEKEEPING_INTERVAL,
    stop_event=None,
    runner=None,
) -> None:
    """独立 housekeeping 定时环，异常隔离且绝不阻塞 projector。"""
    run = runner or run_scheduled_housekeeping
    stop = stop_event if stop_event is not None else threading.Event()
    wait_interval = max(0.0, float(interval))
    while not stop.is_set():
        try:
            run()
        except Exception:
            logger.exception("dawn_worker housekeeping cycle failed; will retry")
        finally:
            close_old_connections()
        if stop.wait(wait_interval):
            break


__all__ = [
    "OUTBOX_NOTIFY_CHANNEL",
    "DEFAULT_FALLBACK_INTERVAL",
    "DEFAULT_HOUSEKEEPING_INTERVAL",
    "get_next_outbox_wait_seconds",
    "drain_outbox",
    "open_pg_notify_connection",
    "run_projector_loop",
    "run_housekeeping_loop",
]
