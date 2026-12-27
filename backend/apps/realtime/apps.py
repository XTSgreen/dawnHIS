"""模块 02：多终端实时总线。"""

from django.apps import AppConfig


class RealtimeConfig(AppConfig):
    name = "apps.realtime"
    label = "realtime"
    verbose_name = "多终端实时总线"
    default_auto_field = "django.db.models.BigAutoField"
