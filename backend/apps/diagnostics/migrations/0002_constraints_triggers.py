"""模块 06 双引擎不可变、绑定、发布报告与危急值状态触发器。"""

from __future__ import annotations

from django.db import migrations

IMMUTABLE_TABLES = (
    ("diagnostics_specimenbindingaudit", "diag_immut_specimenbindingaudit"),
    ("diagnostics_criticalvalueack", "diag_immut_criticalvalueack"),
    ("diagnostics_criticalvalueattempt", "diag_immut_criticalvalueattempt"),
)

REPORT_SPECS = (
    {
        "table": "diagnostics_labreport",
        "prefix": "diag_labreport",
        "core": (
            "specimen_id", "order_id", "patient_id", "encounter_id", "version", "status",
            "result_json", "snapshot_hash", "late_after_stop", "published_at",
            "verified_by", "verified_at", "released_by", "source_message_id",
            "rule_version", "created_at",
        ),
    },
    {
        "table": "diagnostics_imagingreport",
        "prefix": "diag_imagingreport",
        "core": (
            "order_id", "accession_no", "patient_id", "encounter_id", "version", "status",
            "report_json", "snapshot_hash", "late_after_stop", "published_at",
            "verified_by", "verified_at", "released_by", "source_message_id",
            "rule_version", "created_at",
        ),
    },
)


def _sqlite_trigger(editor, name, timing, operation, table, condition):
    editor.execute(f"DROP TRIGGER IF EXISTS {name}")
    editor.execute(
        f"CREATE TRIGGER {name} {timing} {operation} ON {table} "
        f"WHEN {condition} BEGIN SELECT RAISE(ABORT, '{name}'); END;"
    )


def _pg_function(editor, fn_name, body: str):
    editor.execute(
        f"CREATE OR REPLACE FUNCTION {fn_name}() RETURNS trigger LANGUAGE plpgsql AS $$ "
        f"BEGIN {body} END; $$"
    )


def _pg_trigger(editor, trigger_name, timing_events, table, fn_name, *, deferrable=False):
    editor.execute(f"DROP TRIGGER IF EXISTS {trigger_name} ON {table}")
    kind = "CONSTRAINT TRIGGER" if deferrable else "TRIGGER"
    clause = f"CREATE {kind} {trigger_name} {timing_events} ON {table} "
    if deferrable:
        clause += "DEFERRABLE INITIALLY DEFERRED "
    clause += "FOR EACH ROW "
    editor.execute(clause + f"EXECUTE FUNCTION {fn_name}()")


def _sqlite_ne(pg, col, prefix="NEW", old="OLD"):
    if pg:
        return f"{prefix}.{col} IS DISTINCT FROM {old}.{col}"
    return f"{prefix}.{col} IS NOT {old}.{col}"


def _sqlite_install(editor):
    for table, prefix in IMMUTABLE_TABLES:
        _sqlite_trigger(editor, f"{prefix}_u", "BEFORE", "UPDATE", table, "1")
        _sqlite_trigger(editor, f"{prefix}_d", "BEFORE", "DELETE", table, "1")

    specimen = "diagnostics_specimen"
    binding = (
        "NEW.order_id IS NOT OLD.order_id OR NEW.patient_id IS NOT OLD.patient_id "
        "OR NEW.encounter_id IS NOT OLD.encounter_id"
    )
    _sqlite_trigger(editor, "diag_specimen_binding_immutable_u", "BEFORE", "UPDATE",
                    specimen, binding)
    terminal = (
        "(OLD.status IN ('DISPOSED','REJECTED','CANCELLED') AND NEW.status IS NOT OLD.status) "
        "OR (OLD.status = 'CONSUMED' AND NEW.status NOT IN ('CONSUMED','DISPOSED'))"
    )
    _sqlite_trigger(editor, "diag_specimen_terminal_status_u", "BEFORE", "UPDATE",
                    specimen, terminal)
    barcode = "OLD.status <> 'APPLIED' AND NEW.barcode IS NOT OLD.barcode"
    _sqlite_trigger(editor, "diag_specimen_barcode_immutable_u", "BEFORE", "UPDATE",
                    specimen, barcode)
    order_mismatch = (
        "EXISTS (SELECT 1 FROM orders_med_clinicalorder o "
        "WHERE o.id = NEW.order_id AND (o.patient_id IS NOT NEW.patient_id "
        "OR o.encounter_id IS NOT NEW.encounter_id))"
    )
    _sqlite_trigger(editor, "diag_specimen_binding_insert_i", "BEFORE", "INSERT",
                    specimen, order_mismatch)
    _sqlite_trigger(editor, "diag_specimen_binding_update_u", "BEFORE", "UPDATE",
                    specimen, order_mismatch)

    for spec in REPORT_SPECS:
        table, prefix, core = spec["table"], spec["prefix"], spec["core"]
        changed = " OR ".join(
            f"NEW.{col} IS NOT OLD.{col}"
            for col in core
            if col != "status"
        )
        status_changed = "NEW.status IS NOT OLD.status AND NEW.status IS NOT 'RELEASED'"
        released_guard = (
            f"OLD.status = 'RELEASED' AND ({changed} OR {status_changed} "
            "OR (NEW.current = 1 AND OLD.current = 0))"
        )
        _sqlite_trigger(editor, f"{prefix}_released_immutable_u", "BEFORE", "UPDATE",
                        table, released_guard)
        _sqlite_trigger(editor, f"{prefix}_released_delete_d", "BEFORE", "DELETE",
                        table, "OLD.status = 'RELEASED'")
        late_insert = "NEW.late_after_stop = 1 AND NEW.status = 'RELEASED'"
        _sqlite_trigger(editor, f"{prefix}_late_insert_i", "BEFORE", "INSERT",
                        table, late_insert)
        late_update = (
            "(OLD.late_after_stop = 1 AND NEW.late_after_stop = 0) "
            "OR (NEW.late_after_stop = 1 AND NEW.status = 'RELEASED')"
        )
        _sqlite_trigger(editor, f"{prefix}_late_guard_u", "BEFORE", "UPDATE",
                        table, late_update)

    crit = "diagnostics_criticalvaluedelivery"
    crit_update = (
        "(OLD.status = 'ACKED' AND NEW.status NOT IN ('ACKED','CLOSED')) "
        "OR (OLD.status = 'CLOSED' AND NEW.status IS NOT 'CLOSED')"
    )
    _sqlite_trigger(editor, "diag_crit_delivery_status_u", "BEFORE", "UPDATE", crit, crit_update)
    _sqlite_trigger(editor, "diag_crit_delivery_delete_d", "BEFORE", "DELETE", crit,
                    "OLD.status IN ('ACKED','CLOSED')")


def _pg_install(editor):
    _pg_function(editor, "diag_reject_mutation",
                 "RAISE EXCEPTION 'diag_immutable_table_mutation_forbidden' USING ERRCODE = '23514';")
    for table, prefix in IMMUTABLE_TABLES:
        _pg_trigger(editor, f"{prefix}_immutable", "BEFORE UPDATE OR DELETE", table,
                    "diag_reject_mutation")

    specimen = "diagnostics_specimen"
    _pg_function(
        editor, "diag_specimen_binding_fn",
        "IF TG_OP = 'UPDATE' AND (NEW.order_id IS DISTINCT FROM OLD.order_id "
        "OR NEW.patient_id IS DISTINCT FROM OLD.patient_id "
        "OR NEW.encounter_id IS DISTINCT FROM OLD.encounter_id) THEN "
        "RAISE EXCEPTION 'diag_specimen_binding_immutable' USING ERRCODE = '23514'; END IF; "
        "RETURN NEW;",
    )
    _pg_trigger(editor, "diag_specimen_binding_immutable", "BEFORE INSERT OR UPDATE",
                specimen, "diag_specimen_binding_fn")
    _pg_function(
        editor, "diag_specimen_terminal_fn",
        "IF ((OLD.status IN ('DISPOSED','REJECTED','CANCELLED') "
        "AND NEW.status IS DISTINCT FROM OLD.status) OR "
        "(OLD.status = 'CONSUMED' AND NEW.status NOT IN ('CONSUMED','DISPOSED'))) THEN "
        "RAISE EXCEPTION 'diag_specimen_terminal_status' USING ERRCODE = '23514'; END IF; "
        "IF OLD.status <> 'APPLIED' AND NEW.barcode IS DISTINCT FROM OLD.barcode THEN "
        "RAISE EXCEPTION 'diag_specimen_barcode_immutable' USING ERRCODE = '23514'; END IF; "
        "RETURN NEW;",
    )
    _pg_trigger(editor, "diag_specimen_terminal_guard", "BEFORE UPDATE", specimen,
                "diag_specimen_terminal_fn")
    _pg_function(
        editor, "diag_specimen_binding_validate_fn",
        "IF EXISTS (SELECT 1 FROM orders_med_clinicalorder o WHERE o.id = NEW.order_id "
        "AND (o.patient_id IS DISTINCT FROM NEW.patient_id "
        "OR o.encounter_id IS DISTINCT FROM NEW.encounter_id)) THEN "
        "RAISE EXCEPTION 'diag_specimen_order_binding_mismatch' USING ERRCODE = '23514'; "
        "END IF; RETURN NEW;",
    )
    _pg_trigger(
        editor, "diag_specimen_binding_validate",
        "AFTER INSERT OR UPDATE", specimen,
        "diag_specimen_binding_validate_fn", deferrable=True,
    )

    for spec in REPORT_SPECS:
        table, prefix, core = spec["table"], spec["prefix"], spec["core"]
        changed = " OR ".join(
            f"NEW.{col} IS DISTINCT FROM OLD.{col}" for col in core if col != "status"
        )
        status_changed = "NEW.status IS DISTINCT FROM OLD.status AND NEW.status <> 'RELEASED'"
        body = (
            f"IF OLD.status = 'RELEASED' AND ({changed} OR {status_changed} "
            "OR (NEW.current AND NOT OLD.current)) THEN "
            f"RAISE EXCEPTION '{prefix}_released_immutable' USING ERRCODE = '23514'; END IF; "
            "IF TG_OP = 'DELETE' THEN "
            "IF OLD.status = 'RELEASED' THEN "
            f"RAISE EXCEPTION '{prefix}_released_immutable' USING ERRCODE = '23514'; END IF; "
            "RETURN OLD; END IF; RETURN NEW;"
        )
        _pg_function(editor, f"{prefix}_released_fn", body)
        _pg_trigger(editor, f"{prefix}_released_immutable", "BEFORE UPDATE OR DELETE",
                    table, f"{prefix}_released_fn")
        late_body = (
            "IF TG_OP = 'INSERT' THEN "
            "IF NEW.late_after_stop AND NEW.status = 'RELEASED' THEN "
            f"RAISE EXCEPTION '{prefix}_late_after_stop' USING ERRCODE = '23514'; END IF; "
            "RETURN NEW; END IF; "
            "IF (OLD.late_after_stop AND NOT NEW.late_after_stop) "
            "OR (NEW.late_after_stop AND NEW.status = 'RELEASED') THEN "
            f"RAISE EXCEPTION '{prefix}_late_after_stop' USING ERRCODE = '23514'; END IF; "
            "RETURN NEW;"
        )
        _pg_function(editor, f"{prefix}_late_fn", late_body)
        _pg_trigger(editor, f"{prefix}_late_guard", "BEFORE INSERT OR UPDATE", table,
                    f"{prefix}_late_fn")

    crit = "diagnostics_criticalvaluedelivery"
    crit_body = (
        "IF TG_OP = 'DELETE' THEN "
        "IF OLD.status IN ('ACKED','CLOSED') THEN "
        "RAISE EXCEPTION 'diag_critical_acked_immutable' USING ERRCODE = '23514'; END IF; "
        "RETURN OLD; END IF; "
        "IF (OLD.status = 'ACKED' AND NEW.status NOT IN ('ACKED','CLOSED')) "
        "OR (OLD.status = 'CLOSED' AND NEW.status IS DISTINCT FROM 'CLOSED') THEN "
        "RAISE EXCEPTION 'diag_critical_acked_regression' USING ERRCODE = '23514'; END IF; "
        "RETURN NEW;"
    )
    _pg_function(editor, "diag_crit_delivery_status_fn", crit_body)
    _pg_trigger(editor, "diag_crit_delivery_status_guard", "BEFORE UPDATE OR DELETE",
                crit, "diag_crit_delivery_status_fn")
    _pg_restrict_fks(editor)


def _pg_restrict_fks(editor):
    prefix = "diagnostics_"
    with editor.connection.cursor() as cursor:
        cursor.execute(
            "SELECT c.conname, t.relname, pg_get_constraintdef(c.oid) "
            "FROM pg_constraint c JOIN pg_class t ON t.oid = c.conrelid "
            "JOIN pg_namespace n ON n.oid = t.relnamespace "
            "WHERE c.contype = 'f' AND n.nspname = current_schema() "
            "AND left(t.relname, %s) = %s",
            [len(prefix), prefix],
        )
        relations = cursor.fetchall()
    for name, target, definition in relations:
        quote = editor.quote_name
        if "ON DELETE NO ACTION" in definition:
            definition = definition.replace("ON DELETE NO ACTION", "ON DELETE RESTRICT")
        elif "ON DELETE" not in definition:
            definition = definition.replace(" DEFERRABLE", " ON DELETE RESTRICT DEFERRABLE")
        editor.execute(
            f"ALTER TABLE {quote(target)} DROP CONSTRAINT {quote(name)}, "
            f"ADD CONSTRAINT {quote(name)} {definition}"
        )


def _pg_uninstall(editor):
    names = [
        ("diag_reject_mutation", "diag_immut_specimenbindingaudit_immutable", "diagnostics_specimenbindingaudit"),
    ]
    for table, prefix in IMMUTABLE_TABLES:
        editor.execute(f"DROP TRIGGER IF EXISTS {prefix}_immutable ON {table}")
    functions = ["diag_reject_mutation"]
    for table, prefix in IMMUTABLE_TABLES:
        pass
    editor.execute("DROP TRIGGER IF EXISTS diag_specimen_binding_immutable ON diagnostics_specimen")
    editor.execute("DROP TRIGGER IF EXISTS diag_specimen_terminal_guard ON diagnostics_specimen")
    editor.execute("DROP TRIGGER IF EXISTS diag_specimen_binding_validate ON diagnostics_specimen")
    functions += [
        "diag_specimen_binding_fn", "diag_specimen_terminal_fn",
        "diag_specimen_binding_validate_fn",
    ]
    for spec in REPORT_SPECS:
        table, prefix = spec["table"], spec["prefix"]
        editor.execute(f"DROP TRIGGER IF EXISTS {prefix}_released_immutable ON {table}")
        editor.execute(f"DROP TRIGGER IF EXISTS {prefix}_late_guard ON {table}")
        functions += [f"{prefix}_released_fn", f"{prefix}_late_fn"]
    editor.execute(
        "DROP TRIGGER IF EXISTS diag_crit_delivery_status_guard "
        "ON diagnostics_criticalvaluedelivery"
    )
    functions.append("diag_crit_delivery_status_fn")
    for fn in functions:
        editor.execute(f"DROP FUNCTION IF EXISTS {fn}()")


def _sqlite_uninstall(editor):
    with editor.connection.cursor() as cursor:
        cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'diag_%'"
        )
        for (name,) in cursor.fetchall():
            editor.execute(f'DROP TRIGGER IF EXISTS "{name}"')


def install(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        _pg_install(schema_editor)
    else:
        _sqlite_install(schema_editor)


def uninstall(apps, schema_editor):
    if schema_editor.connection.vendor == "postgresql":
        _pg_uninstall(schema_editor)
    else:
        _sqlite_uninstall(schema_editor)


class Migration(migrations.Migration):
    dependencies = [("diagnostics", "0001_initial")]
    operations = [migrations.RunPython(install, uninstall)]
