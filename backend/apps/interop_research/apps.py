"""模块 09 应用配置：SQLite 测试 flush 时临时摘除本模块 ir_% 触发器。"""

from django.apps import AppConfig


def _patch_sqlite_flush() -> None:
    try:
        from django.db.backends.sqlite3.operations import DatabaseOperations
    except Exception:
        return
    original = DatabaseOperations.execute_sql_flush
    if getattr(original, "_dawn_interop_patch", False):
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
                    "AND name LIKE 'ir_%'"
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

    execute_sql_flush._dawn_interop_patch = True
    DatabaseOperations.execute_sql_flush = execute_sql_flush


class InteropResearchConfig(AppConfig):
    name = "apps.interop_research"
    label = "interop_research"
    verbose_name = "科研队列与互联互通"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        _patch_sqlite_flush()
