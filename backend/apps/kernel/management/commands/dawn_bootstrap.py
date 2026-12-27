"""dawn_bootstrap 管理命令：生产初始化与演示账号清理（F5-T19）。"""

from __future__ import annotations

import json
import os

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.kernel.services.bootstrap import (
    bootstrap,
    purge_demo_accounts,
    recheck_demo_cleanup,
)
from dawn_his.exceptions import DomainError


class Command(BaseCommand):
    help = "Dawn HIS v3.0 生产初始化 / 演示账号清理"

    def add_arguments(self, parser):
        parser.add_argument(
            "--env",
            dest="env",
            choices=["demo", "production"],
            default=None,
            help="初始化模式（默认跟随 DAWN_DEMO_MODE）",
        )
        parser.add_argument("--operator", default="cli", help="操作者标识")
        parser.add_argument("--idempotency-key", default="", help="幂等键")
        parser.add_argument("--reason", default="", help="清理演示账号理由")
        parser.add_argument(
            "--approver-username",
            "--approver",
            dest="approver_username",
            default=None,
            help="双人审批管理员用户名",
        )
        parser.add_argument("--confirm-token", default="", help="二次确认令牌")
        parser.add_argument("--admin-username", default=None, help="管理员用户名")
        parser.add_argument("--admin-password", default=None, help="管理员强口令")
        parser.add_argument(
            "--purge-demo",
            action="store_true",
            default=False,
            help="仅停用并清除演示账号口令",
        )
        parser.add_argument(
            "--force",
            action="store_true",
            default=False,
            help="破坏性重建（生产禁止）",
        )

    def handle(self, *args, **options):
        try:
            if options.get("purge_demo") and not options.get("admin_username"):
                report = purge_demo_accounts(
                    operator=options.get("operator") or "cli",
                    reason=options.get("reason") or "",
                    approver_username=options.get("approver_username"),
                    confirm_token=options.get("confirm_token") or "",
                )
                report["recheck"] = recheck_demo_cleanup()
                self.stdout.write(json.dumps(report, ensure_ascii=False, default=str))
                return
            mode = options.get("env")
            if mode is None:
                mode = (
                    "demo"
                    if bool(getattr(settings, "DAWN_DEMO_MODE", True))
                    else "production"
                )
            admin_username = options.get("admin_username") or os.environ.get("DAWN_ADMIN_USERNAME") or None
            admin_password = options.get("admin_password") or os.environ.get("DAWN_ADMIN_PASSWORD") or None
            report = bootstrap(
                mode,
                operator=options.get("operator") or "cli",
                idempotency_key=options.get("idempotency_key") or "",
                force=bool(options.get("force")),
                admin_username=admin_username,
                admin_password=admin_password,
                purge_demo=bool(options.get("purge_demo")),
                reason=options.get("reason") or "",
                approver_username=options.get("approver_username"),
                confirm_token=options.get("confirm_token") or "",
            )
            self.stdout.write(json.dumps(report, ensure_ascii=False, default=str))
        except DomainError as exc:
            raise CommandError(f"{exc.code}: {exc.message}") from exc
