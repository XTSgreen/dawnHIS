"""后台 Worker 管理命令：Outbox 投影 + 到期回收 + SimPy 排队仿真。"""

from __future__ import annotations

import logging
import signal
import threading

from django.core.management.base import BaseCommand

from apps.gateway.services.outbox_projector import (
    process_outbox_once,
    run_scheduled_housekeeping,
)
from apps.gateway.services.worker_runtime import (
    DEFAULT_FALLBACK_INTERVAL,
    DEFAULT_HOUSEKEEPING_INTERVAL,
    run_housekeeping_loop,
    run_projector_loop,
)

logger = logging.getLogger("dawn_worker")


class Command(BaseCommand):
    help = "Dawn HIS v3.0 轻量后台 Worker（无 Redis/Celery）"

    def add_arguments(self, parser):
        parser.add_argument(
            "--once", action="store_true",
            help="执行一轮 Outbox 投影 + 到期回收 + SimPy 排队仿真后立即退出",
        )
        parser.add_argument(
            "--interval", type=float, default=DEFAULT_FALLBACK_INTERVAL,
            help="常驻模式兜底轮询间隔秒数（默认 5.0）",
        )
        parser.add_argument(
            "--limit", type=int, default=100,
            help="单轮 Outbox 最大消费条数（默认 100）",
        )
        parser.add_argument(
            "--mode",
            choices=["all", "projector", "housekeeping"],
            default="all",
            help="常驻运行模式（默认 all：双环解耦并行）",
        )
        parser.add_argument(
            "--housekeeping-interval", type=float,
            default=DEFAULT_HOUSEKEEPING_INTERVAL,
            help="housekeeping 独立环间隔秒数（默认 15.0）",
        )

    def _run_cycle(self, limit: int) -> dict:
        outbox = process_outbox_once(limit=limit)
        housekeeping = run_scheduled_housekeeping()
        return {"outbox": outbox, "housekeeping": housekeeping}

    def _run_resident(self, *, mode: str, limit: int, interval: float,
                      housekeeping_interval: float, stop_event: threading.Event) -> None:
        if mode == "projector":
            run_projector_loop(
                limit=limit, fallback_interval=interval, stop_event=stop_event,
            )
            return
        if mode == "housekeeping":
            run_housekeeping_loop(
                interval=housekeeping_interval, stop_event=stop_event,
            )
            return
        worker = threading.Thread(
            target=run_housekeeping_loop,
            kwargs={
                "interval": housekeeping_interval,
                "stop_event": stop_event,
            },
            name="dawn-housekeeping",
            daemon=True,
        )
        worker.start()
        try:
            run_projector_loop(
                limit=limit, fallback_interval=interval, stop_event=stop_event,
            )
        finally:
            stop_event.set()
            worker.join(timeout=5.0)

    def handle(self, *args, **options):
        once = bool(options.get("once"))
        limit = int(options.get("limit") or 100)
        interval = max(0.1, float(options.get("interval") or DEFAULT_FALLBACK_INTERVAL))
        mode = str(options.get("mode") or "all")
        housekeeping_interval = max(
            0.1,
            float(
                options.get("housekeeping_interval")
                or DEFAULT_HOUSEKEEPING_INTERVAL
            ),
        )
        if once:
            result = self._run_cycle(limit)
            outbox = result["outbox"]
            self.stdout.write(
                f"[dawn_worker] once processed={outbox.get('processed', 0)} "
                f"published={outbox.get('published', 0)} "
                f"failed={outbox.get('failed', 0)}"
            )
            return

        stop_event = threading.Event()

        def _handle_stop(signum, frame):
            stop_event.set()

        previous_sigterm = None
        try:
            previous_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGTERM, _handle_stop)
        except (ValueError, OSError):
            previous_sigterm = None

        self.stdout.write(
            f"[dawn_worker] started mode={mode} interval={interval}s "
            f"limit={limit} housekeeping_interval={housekeeping_interval}s"
        )
        try:
            self._run_resident(
                mode=mode,
                limit=limit,
                interval=interval,
                housekeeping_interval=housekeeping_interval,
                stop_event=stop_event,
            )
        except KeyboardInterrupt:
            stop_event.set()
        finally:
            if previous_sigterm is not None:
                try:
                    signal.signal(signal.SIGTERM, previous_sigterm)
                except (ValueError, OSError):
                    pass
        self.stdout.write("[dawn_worker] stopped")
