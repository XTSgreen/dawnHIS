"""模块 01：核心内核与安全（洁净骨架）。"""

from django.apps import AppConfig


def _patch_sqlite_flush() -> None:
    """SQLite 测试 flush 使用 DELETE；临时摘除不可变触发器，flush 后原样恢复。"""
    try:
        from django.db.backends.sqlite3.operations import DatabaseOperations
    except Exception:
        return
    original = DatabaseOperations.execute_sql_flush
    if getattr(original, "_dawn_immutable_patch", False):
        return

    def execute_sql_flush(self, sql_list):
        if not sql_list:
            return original(self, sql_list)
        connection = self.connection
        saved: list[tuple[str, str]] = []
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT name, sql FROM sqlite_master WHERE type='trigger' "
                    "AND (name LIKE 'trg_event_log_immutable%' "
                    "OR name LIKE 'trg_audit_immutable%')"
                )
                saved = list(cursor.fetchall())
                for name, _sql in saved:
                    cursor.execute(f'DROP TRIGGER IF EXISTS "{name}"')
            return original(self, sql_list)
        finally:
            with connection.cursor() as cursor:
                for _name, sql in saved:
                    if sql:
                        cursor.execute(sql)

    execute_sql_flush._dawn_immutable_patch = True
    DatabaseOperations.execute_sql_flush = execute_sql_flush


def validate_crypto_startup_security() -> None:
    """生产模式启动硬校验：JWT 与字段加密密钥环必须独立、非占位且配置完整。"""
    from django.conf import settings
    if bool(getattr(settings, "DAWN_DEMO_MODE", False)):
        return
    from apps.kernel.crypto.provider import get_crypto_suite
    get_crypto_suite()


class KernelConfig(AppConfig):
    name = "apps.kernel"
    label = "kernel"
    verbose_name = "核心内核与安全"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        from apps.kernel.locking import install_atomic_hooks

        install_atomic_hooks()
        _patch_sqlite_flush()
        validate_crypto_startup_security()
