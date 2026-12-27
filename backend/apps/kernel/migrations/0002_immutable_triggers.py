"""数据库级硬约束：事实表不可变、JSON 对象、执业证非空白、双时态防重叠。"""

from __future__ import annotations

from django.db import migrations


FACT_TABLES = (
    (
        "kernel_event_log",
        "trg_event_log_immutable",
        "payload_json",
        "id = NEW.id OR (stream_type = NEW.stream_type "
        "AND stream_id = NEW.stream_id AND seq = NEW.seq)",
    ),
    (
        "kernel_audit_log",
        "trg_audit_immutable",
        "detail_json",
        "id = NEW.id OR (chain_id = NEW.chain_id AND seq = NEW.seq)",
    ),
)
REASON = "immutable_table_mutation_forbidden"
JSON_REASON = "json_object_required"
LICENSE_REASON = "license_required"
OVERLAP_REASON = "bitemporal_interval_overlap"
CLINICAL_ROLES_SQL = (
    "('outpatient_doc', 'inpatient_doc', 'nurse', 'pharmacist')"
)
SQLITE_TRIGGERS = [
    "trg_event_log_immutable_update",
    "trg_event_log_immutable_delete",
    "trg_event_log_immutable_insert",
    "trg_event_log_json_object",
    "trg_audit_immutable_update",
    "trg_audit_immutable_delete",
    "trg_audit_immutable_insert",
    "trg_audit_json_object",
    "trg_staff_license_not_blank_insert",
    "trg_staff_license_not_blank_update",
    "trg_kernel_state_bt_no_overlap",
    "trg_kernel_state_bt_no_overlap_update",
]


def _install_triggers(apps, schema_editor) -> None:
    vendor = schema_editor.connection.vendor
    if vendor == "sqlite":
        _install_sqlite(schema_editor)
    elif vendor in {"postgresql", "postgres"}:
        _install_postgres(schema_editor)


def _remove_triggers(apps, schema_editor) -> None:
    vendor = schema_editor.connection.vendor
    if vendor == "sqlite":
        for name in SQLITE_TRIGGERS:
            schema_editor.execute(f"DROP TRIGGER IF EXISTS {name};")
    elif vendor in {"postgresql", "postgres"}:
        for table, prefix, _json_col, _dup in FACT_TABLES:
            schema_editor.execute(f"DROP TRIGGER IF EXISTS {prefix}_insert ON {table};")
            schema_editor.execute(f"DROP TRIGGER IF EXISTS {prefix} ON {table};")
        schema_editor.execute("DROP FUNCTION IF EXISTS kernel_reject_mutation();")
        schema_editor.execute("DROP FUNCTION IF EXISTS kernel_reject_fact_insert();")
        schema_editor.execute(
            "ALTER TABLE kernel_event_log DROP CONSTRAINT IF EXISTS kernel_event_payload_object;"
        )
        schema_editor.execute(
            "ALTER TABLE kernel_audit_log DROP CONSTRAINT IF EXISTS kernel_audit_detail_object;"
        )
        schema_editor.execute(
            "ALTER TABLE kernel_staff_user DROP CONSTRAINT IF EXISTS kernel_staff_license_not_blank;"
        )
        schema_editor.execute(
            "ALTER TABLE kernel_state_bt DROP CONSTRAINT IF EXISTS kernel_state_bt_no_overlap;"
        )


def _install_sqlite(schema_editor) -> None:
    for table, prefix, json_col, dup_cond in FACT_TABLES:
        schema_editor.execute(
            f"CREATE TRIGGER IF NOT EXISTS {prefix}_update "
            f"BEFORE UPDATE ON {table} "
            f"BEGIN SELECT RAISE(ABORT, '{REASON}'); END;"
        )
        schema_editor.execute(
            f"CREATE TRIGGER IF NOT EXISTS {prefix}_delete "
            f"BEFORE DELETE ON {table} "
            f"BEGIN SELECT RAISE(ABORT, '{REASON}'); END;"
        )
        schema_editor.execute(
            f"CREATE TRIGGER IF NOT EXISTS {prefix}_insert "
            f"BEFORE INSERT ON {table} "
            f"WHEN EXISTS (SELECT 1 FROM {table} WHERE {dup_cond}) "
            f"BEGIN SELECT RAISE(ABORT, '{REASON}'); END;"
        )
        json_trigger = prefix.replace("_immutable", "_json_object")
        schema_editor.execute(
            f"CREATE TRIGGER IF NOT EXISTS {json_trigger} "
            f"BEFORE INSERT ON {table} "
            f"WHEN COALESCE(json_type(NEW.{json_col}), '') <> 'object' "
            f"BEGIN SELECT RAISE(ABORT, '{JSON_REASON}'); END;"
        )

    schema_editor.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_staff_license_not_blank_insert "
        "BEFORE INSERT ON kernel_staff_user "
        f"WHEN NEW.role IN {CLINICAL_ROLES_SQL} "
        "AND TRIM(COALESCE(NEW.license_no, '')) = '' "
        f"BEGIN SELECT RAISE(ABORT, '{LICENSE_REASON}'); END;"
    )
    schema_editor.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_staff_license_not_blank_update "
        "BEFORE UPDATE OF role, license_no ON kernel_staff_user "
        f"WHEN NEW.role IN {CLINICAL_ROLES_SQL} "
        "AND TRIM(COALESCE(NEW.license_no, '')) = '' "
        f"BEGIN SELECT RAISE(ABORT, '{LICENSE_REASON}'); END;"
    )
    schema_editor.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_kernel_state_bt_no_overlap "
        "BEFORE INSERT ON kernel_state_bt "
        "WHEN EXISTS ("
        "SELECT 1 FROM kernel_state_bt AS b "
        "WHERE b.entity_type = NEW.entity_type "
        "AND b.entity_id = NEW.entity_id "
        "AND (b.valid_to IS NULL "
        "OR julianday(b.valid_to) > julianday(NEW.valid_from)) "
        "AND (NEW.valid_to IS NULL "
        "OR julianday(b.valid_from) < julianday(NEW.valid_to)) "
        "AND (b.tx_to IS NULL "
        "OR julianday(b.tx_to) > julianday(NEW.tx_from)) "
        "AND (NEW.tx_to IS NULL "
        "OR julianday(b.tx_from) < julianday(NEW.tx_to))"
        ") "
        f"BEGIN SELECT RAISE(ABORT, '{OVERLAP_REASON}'); END;"
    )
    schema_editor.execute(
        "CREATE TRIGGER IF NOT EXISTS trg_kernel_state_bt_no_overlap_update "
        "BEFORE UPDATE ON kernel_state_bt "
        "WHEN EXISTS ("
        "SELECT 1 FROM kernel_state_bt AS existing "
        "WHERE existing.entity_type = NEW.entity_type "
        "AND existing.entity_id = NEW.entity_id "
        "AND existing.id <> NEW.id "
        "AND (existing.valid_to IS NULL "
        "OR julianday(existing.valid_to) > julianday(NEW.valid_from)) "
        "AND (NEW.valid_to IS NULL "
        "OR julianday(existing.valid_from) < julianday(NEW.valid_to)) "
        "AND (existing.tx_to IS NULL "
        "OR julianday(existing.tx_to) > julianday(NEW.tx_from)) "
        "AND (NEW.tx_to IS NULL "
        "OR julianday(existing.tx_from) < julianday(NEW.tx_to))"
        ") "
        f"BEGIN SELECT RAISE(ABORT, '{OVERLAP_REASON}'); END;"
    )


def _install_postgres(schema_editor) -> None:
    schema_editor.execute(
        "CREATE OR REPLACE FUNCTION kernel_reject_mutation() "
        "RETURNS trigger LANGUAGE plpgsql AS $$ "
        f"BEGIN RAISE EXCEPTION '{REASON}'; END; $$;"
    )
    schema_editor.execute(
        "CREATE OR REPLACE FUNCTION kernel_reject_fact_insert() "
        "RETURNS trigger LANGUAGE plpgsql AS $$ "
        "BEGIN "
        "IF TG_TABLE_NAME = 'kernel_event_log' THEN "
        "IF EXISTS (SELECT 1 FROM kernel_event_log WHERE id = NEW.id) "
        "OR EXISTS (SELECT 1 FROM kernel_event_log "
        "WHERE stream_type = NEW.stream_type "
        "AND stream_id = NEW.stream_id AND seq = NEW.seq) THEN "
        f"RAISE EXCEPTION '{REASON}'; END IF; "
        "ELSIF TG_TABLE_NAME = 'kernel_audit_log' THEN "
        "IF EXISTS (SELECT 1 FROM kernel_audit_log WHERE id = NEW.id) "
        "OR EXISTS (SELECT 1 FROM kernel_audit_log "
        "WHERE chain_id = NEW.chain_id AND seq = NEW.seq) THEN "
        f"RAISE EXCEPTION '{REASON}'; END IF; "
        "END IF; RETURN NEW; END; $$;"
    )
    for table, prefix, _json_col, _dup in FACT_TABLES:
        schema_editor.execute(f"DROP TRIGGER IF EXISTS {prefix} ON {table};")
        schema_editor.execute(
            f"CREATE TRIGGER {prefix} "
            f"BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION kernel_reject_mutation();"
        )
        schema_editor.execute(f"DROP TRIGGER IF EXISTS {prefix}_insert ON {table};")
        schema_editor.execute(
            f"CREATE TRIGGER {prefix}_insert "
            f"BEFORE INSERT ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION kernel_reject_fact_insert();"
        )
    schema_editor.execute(
        "ALTER TABLE kernel_event_log "
        "DROP CONSTRAINT IF EXISTS kernel_event_payload_object;"
    )
    schema_editor.execute(
        "ALTER TABLE kernel_event_log ADD CONSTRAINT kernel_event_payload_object "
        "CHECK (jsonb_typeof(payload_json) = 'object');"
    )
    schema_editor.execute(
        "ALTER TABLE kernel_audit_log "
        "DROP CONSTRAINT IF EXISTS kernel_audit_detail_object;"
    )
    schema_editor.execute(
        "ALTER TABLE kernel_audit_log ADD CONSTRAINT kernel_audit_detail_object "
        "CHECK (jsonb_typeof(detail_json) = 'object');"
    )
    schema_editor.execute(
        "ALTER TABLE kernel_staff_user "
        "DROP CONSTRAINT IF EXISTS kernel_staff_license_not_blank;"
    )
    schema_editor.execute(
        "ALTER TABLE kernel_staff_user ADD CONSTRAINT kernel_staff_license_not_blank "
        f"CHECK (role NOT IN {CLINICAL_ROLES_SQL} "
        "OR TRIM(COALESCE(license_no, '')) <> '');"
    )
    schema_editor.execute("CREATE EXTENSION IF NOT EXISTS btree_gist;")
    schema_editor.execute(
        "ALTER TABLE kernel_state_bt "
        "DROP CONSTRAINT IF EXISTS kernel_state_bt_no_overlap;"
    )
    schema_editor.execute(
        "ALTER TABLE kernel_state_bt ADD CONSTRAINT kernel_state_bt_no_overlap "
        "EXCLUDE USING gist ("
        "entity_type WITH =, "
        "entity_id WITH =, "
        "tstzrange(valid_from, COALESCE(valid_to, 'infinity'::timestamptz), '[)') WITH &&, "
        "tstzrange(tx_from, COALESCE(tx_to, 'infinity'::timestamptz), '[)') WITH &&"
        ");"
    )


class Migration(migrations.Migration):

    dependencies = [
        ("kernel", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(_install_triggers, _remove_triggers),
    ]
