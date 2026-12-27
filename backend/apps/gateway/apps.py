"""Dawn HIS v3.0 API 组合根应用（跨模块编排、Outbox Worker 与演示种子）。"""

from django.apps import AppConfig


class GatewayConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.gateway"
    verbose_name = "Dawn HIS 组合根 Gateway"
