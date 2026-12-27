"""管理命令：导出零 PII 合成复现包（公开 Issue 专用）。"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from apps.gateway.services.repro_export import export_repro_bundle
from dawn_his.exceptions import DomainError


class Command(BaseCommand):
    help = "按 X-Request-Id 导出零 PII 合成复现包（repro_bundle_v1）"

    def add_arguments(self, parser):
        parser.add_argument(
            "--request-id", required=True,
            help="原始请求链路 X-Request-Id（仅用于院内查询，不写入复现包）",
        )
        parser.add_argument(
            "-o", "--output", default="",
            help="输出 JSON 文件路径（缺省写到 stdout）",
        )
        parser.add_argument(
            "--code-version", default="3.1.0",
            help="复现包记录的代码版本（默认 3.1.0）",
        )

    def handle(self, *args, **options):
        try:
            bundle = export_repro_bundle(
                request_id=options["request_id"],
                code_version=options.get("code_version") or "3.1.0",
            )
        except DomainError as exc:
            self.stderr.write(f"ERROR {exc.code}: {exc.message}")
            raise CommandError(exc.code) from exc
        payload = json.dumps(bundle, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        output = str(options.get("output") or "").strip()
        if not output:
            self.stdout.write(payload, ending="")
            return
        destination = Path(output)
        destination.parent.mkdir(parents=True, exist_ok=True)
        handle = None
        temp_name = ""
        try:
            handle = tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=str(destination.parent),
                prefix=f".{destination.name}.", suffix=".tmp", delete=False,
            )
            temp_name = handle.name
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            handle = None
            os.replace(temp_name, destination)
        except Exception as exc:
            if handle is not None:
                handle.close()
            if temp_name and os.path.exists(temp_name):
                try:
                    os.unlink(temp_name)
                except OSError:
                    pass
            self.stderr.write(f"ERROR REPRO_WRITE_FAILED: {exc}")
            raise CommandError("REPRO_WRITE_FAILED") from exc
