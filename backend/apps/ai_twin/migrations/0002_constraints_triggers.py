"""模块 08 双引擎（SQLite + PostgreSQL 17）不可变与声明保护触发器。"""

from __future__ import annotations

from django.db import migrations

IMMUTABLE_REASON = "immutable_table_mutation_forbidden"
SLOT_REASON = "immutable_slot_declaration_forbidden"
SIM_REASON = "immutable_simulation_result_forbidden"

TERMINAL_INV = "('SUCCEEDED','REJECTED','TIMED_OUT','FAILED','DEGRADED')"
TERMINAL_RUN = "('SUCCEEDED','FAILED','CANCELED')"

SLOT_CORE_COLUMNS = (
    "slot_key", "slot_version", "mode", "input_schema", "output_schema",
    "data_scope", "evidence_required", "min_confidence", "model_version",
    "prompt_version", "timeout_ms", "cost_budget", "owner", "fallback_mode",
    "whitelist_tags", "created_at",
)

SQLITE_TRIGGER_NAMES = (
    "ai_inv_terminal_update", "ai_inv_terminal_delete",
    "ai_gr_event_no_update", "ai_gr_event_no_delete",
    "ai_transition_no_update", "ai_transition_no_delete",
    "ai_slot_guard_update", "ai_slot_guard_delete",
    "ai_sim_run_terminal_update", "ai_sim_run_terminal_delete",
)


def _install_triggers(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    if vendor == "sqlite":
        _install_sqlite(schema_editor)
    elif vendor in {"postgresql", "postgres"}:
        _install_postgres(schema_editor)


def _remove_triggers(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    if vendor == "sqlite":
        for name in SQLITE_TRIGGER_NAMES:
            schema_editor.execute(f"DROP TRIGGER IF EXISTS {name};")
    elif vendor in {"postgresql", "postgres"}:
        for table in (
            "ai_invocation_log", "ai_guardrail_event", "ai_circuit_transition",
            "ai_plugin_slot", "ai_simulation_run",
        ):
            schema_editor.execute(f"DROP TRIGGER IF EXISTS ai_guard ON {table};")
        for fn in (
            "ai_reject_mutation", "ai_inv_guard", "ai_slot_guard", "ai_sim_run_guard",
        ):
            schema_editor.execute(f"DROP FUNCTION IF EXISTS {fn}();")


def _install_sqlite(schema_editor) -> None:
    schema_editor.execute(
        "CREATE TRIGGER IF NOT EXISTS ai_inv_terminal_update "
        "BEFORE UPDATE ON ai_invocation_log "
        f"WHEN OLD.status IN {TERMINAL_INV} "
        f"BEGIN SELECT RAISE(ABORT, '{IMMUTABLE_REASON}'); END;"
    )
    schema_editor.execute(
        "CREATE TRIGGER IF NOT EXISTS ai_inv_terminal_delete "
        "BEFORE DELETE ON ai_invocation_log "
        f"WHEN OLD.status IN {TERMINAL_INV} "
        f"BEGIN SELECT RAISE(ABORT, '{IMMUTABLE_REASON}'); END;"
    )
    for table, prefix in (
        ("ai_guardrail_event", "ai_gr_event"),
        ("ai_circuit_transition", "ai_transition"),
    ):
        schema_editor.execute(
            f"CREATE TRIGGER IF NOT EXISTS {prefix}_no_update "
            f"BEFORE UPDATE ON {table} "
            f"BEGIN SELECT RAISE(ABORT, '{IMMUTABLE_REASON}'); END;"
        )
        schema_editor.execute(
            f"CREATE TRIGGER IF NOT EXISTS {prefix}_no_delete "
            f"BEFORE DELETE ON {table} "
            f"BEGIN SELECT RAISE(ABORT, '{IMMUTABLE_REASON}'); END;"
        )

    changes = " OR ".join(
        f"NEW.{col} IS NOT OLD.{col}" for col in SLOT_CORE_COLUMNS
    )
    schema_editor.execute(
        "CREATE TRIGGER IF NOT EXISTS ai_slot_guard_update "
        "BEFORE UPDATE ON ai_plugin_slot "
        f"WHEN {changes} "
        f"BEGIN SELECT RAISE(ABORT, '{SLOT_REASON}'); END;"
    )
    schema_editor.execute(
        "CREATE TRIGGER IF NOT EXISTS ai_slot_guard_delete "
        "BEFORE DELETE ON ai_plugin_slot "
        f"BEGIN SELECT RAISE(ABORT, '{SLOT_REASON}'); END;"
    )

    sim_changes = (
        "NEW.status IS NOT OLD.status "
        "OR NEW.metrics IS NOT OLD.metrics "
        "OR NEW.baseline_metrics IS NOT OLD.baseline_metrics "
        "OR NEW.delta IS NOT OLD.delta "
        "OR NEW.result_digest IS NOT OLD.result_digest"
    )
    schema_editor.execute(
        "CREATE TRIGGER IF NOT EXISTS ai_sim_run_terminal_update "
        "BEFORE UPDATE ON ai_simulation_run "
        f"WHEN OLD.status IN {TERMINAL_RUN} AND ({sim_changes}) "
        f"BEGIN SELECT RAISE(ABORT, '{SIM_REASON}'); END;"
    )
    schema_editor.execute(
        "CREATE TRIGGER IF NOT EXISTS ai_sim_run_terminal_delete "
        "BEFORE DELETE ON ai_simulation_run "
        f"WHEN OLD.status IN {TERMINAL_RUN} "
        f"BEGIN SELECT RAISE(ABORT, '{SIM_REASON}'); END;"
    )


def _install_postgres(schema_editor) -> None:
    schema_editor.execute(
        "CREATE OR REPLACE FUNCTION ai_reject_mutation() "
        "RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
        f"RAISE EXCEPTION '{IMMUTABLE_REASON}'; END; $$;"
    )
    schema_editor.execute(
        "CREATE OR REPLACE FUNCTION ai_inv_guard() "
        "RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
        "IF TG_OP = 'DELETE' THEN "
        f"IF OLD.status IN {TERMINAL_INV} THEN "
        f"RAISE EXCEPTION '{IMMUTABLE_REASON}'; END IF; RETURN OLD; END IF; "
        "IF TG_OP = 'UPDATE' THEN "
        f"IF OLD.status IN {TERMINAL_INV} THEN "
        f"RAISE EXCEPTION '{IMMUTABLE_REASON}'; END IF; "
        "END IF; RETURN NEW; END; $$;"
    )
    slot_changes = " OR ".join(
        f"NEW.{col} IS DISTINCT FROM OLD.{col}" for col in SLOT_CORE_COLUMNS
    )
    schema_editor.execute(
        "CREATE OR REPLACE FUNCTION ai_slot_guard() "
        "RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
        "IF TG_OP = 'DELETE' THEN "
        f"RAISE EXCEPTION '{SLOT_REASON}'; END IF; "
        "IF TG_OP = 'UPDATE' AND (" + slot_changes + ") THEN "
        f"RAISE EXCEPTION '{SLOT_REASON}'; END IF; "
        "RETURN NEW; END; $$;"
    )
    sim_changes = (
        "NEW.status IS DISTINCT FROM OLD.status "
        "OR NEW.metrics IS DISTINCT FROM OLD.metrics "
        "OR NEW.baseline_metrics IS DISTINCT FROM OLD.baseline_metrics "
        "OR NEW.delta IS DISTINCT FROM OLD.delta "
        "OR NEW.result_digest IS DISTINCT FROM OLD.result_digest"
    )
    schema_editor.execute(
        "CREATE OR REPLACE FUNCTION ai_sim_run_guard() "
        "RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
        "IF TG_OP = 'DELETE' THEN "
        f"IF OLD.status IN {TERMINAL_RUN} THEN "
        f"RAISE EXCEPTION '{SIM_REASON}'; END IF; RETURN OLD; END IF; "
        "IF TG_OP = 'UPDATE' THEN "
        f"IF OLD.status IN {TERMINAL_RUN} AND ({sim_changes}) THEN "
        f"RAISE EXCEPTION '{SIM_REASON}'; END IF; "
        "END IF; RETURN NEW; END; $$;"
    )
    for table in ("ai_guardrail_event", "ai_circuit_transition"):
        schema_editor.execute(f"DROP TRIGGER IF EXISTS ai_guard ON {table};")
        schema_editor.execute(
            f"CREATE TRIGGER ai_guard BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION ai_reject_mutation();"
        )
    for table, fn in (
        ("ai_invocation_log", "ai_inv_guard"),
        ("ai_plugin_slot", "ai_slot_guard"),
        ("ai_simulation_run", "ai_sim_run_guard"),
    ):
        schema_editor.execute(f"DROP TRIGGER IF EXISTS ai_guard ON {table};")
        schema_editor.execute(
            f"CREATE TRIGGER ai_guard BEFORE INSERT OR UPDATE OR DELETE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION {fn}();"
        )


class Migration(migrations.Migration):
    dependencies = [
        ("ai_twin", "0001_initial"),
    ]
    operations = [
        migrations.RunPython(_install_triggers, _remove_triggers),
    ]
