"""72 小时全院演示种子命令（仅 DAWN_DEMO_MODE=True 允许执行）。"""

from __future__ import annotations

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.gateway.services.seed_clinical import seed_hospital


class Command(BaseCommand):
    help = "初始化 Dawn HIS 演示医院生态与近 72 小时典型业务流（幂等）"

    def add_arguments(self, parser):
        parser.add_argument(
            "--force", action="store_true",
            help="强制重新同步演示主数据与业务流（保持幂等，不重复造脏数据）",
        )

    def handle(self, *args, **options):
        if not bool(getattr(settings, "DAWN_DEMO_MODE", False)):
            raise CommandError("生产模式禁止执行 seed_hospital")
        result = seed_hospital(force=bool(options.get("force")))
        outbox = result.get("outbox") or {}
        self.stdout.write(
            "[seed_hospital] done "
            f"departments={result.get('departments')} "
            f"users={result.get('users')} terminals={result.get('terminals')} "
            f"beds={result.get('beds')} patients={result.get('patients')} "
            f"encounters={result.get('encounters')} "
            f"outbox_published={outbox.get('published', 0)}"
        )
