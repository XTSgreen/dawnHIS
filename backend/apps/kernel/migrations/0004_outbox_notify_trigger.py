"""PostgreSQL Outbox AFTER INSERT 轻量唤醒触发器（无业务载荷）。"""

from __future__ import annotations

from django.db import migrations


def create_trigger(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute(
        "CREATE OR REPLACE FUNCTION dawn_notify_outbox() "
        "RETURNS trigger LANGUAGE plpgsql AS $$ "
        "BEGIN PERFORM pg_notify('dawn_outbox', ''); RETURN NEW; END; $$;"
    )
    schema_editor.execute(
        "DROP TRIGGER IF EXISTS trg_kernel_outboxevent_notify "
        "ON kernel_outbox_event;"
    )
    schema_editor.execute(
        "CREATE TRIGGER trg_kernel_outboxevent_notify "
        "AFTER INSERT ON kernel_outbox_event "
        "FOR EACH ROW EXECUTE FUNCTION dawn_notify_outbox();"
    )


def drop_trigger(apps, schema_editor) -> None:
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute(
        "DROP TRIGGER IF EXISTS trg_kernel_outboxevent_notify "
        "ON kernel_outbox_event;"
    )
    schema_editor.execute("DROP FUNCTION IF EXISTS dawn_notify_outbox();")


class Migration(migrations.Migration):

    dependencies = [
        ("kernel", "0003_department_is_active"),
    ]

    operations = [
        migrations.RunPython(create_trigger, drop_trigger),
    ]
