"""模块 09 双引擎不可变、审批校验、DSL 与 HL7 状态约束触发器。"""

from __future__ import annotations

from django.db import migrations

APPROVER_ROLES = (
    "sys_admin", "sec_auditor", "ops_director", "privacy_officer",
    "data_manager", "compliance_officer", "compliance", "dpo",
)
ROLE_SQL = "(" + ",".join("'" + r + "'" for r in APPROVER_ROLES) + ")"

DSL_TOKENS = (
    "select ", "union ", "insert ", "delete ", "drop ", "alter ", "truncate ",
    "sqlite_master", "pg_catalog", ";", "--", "<script", "javascript:", "os.system",
    '"field":"name"', '"field": "name"', '"field":"mrn"', '"field": "mrn"',
    '"field":"id_card"', '"field": "id_card"', '"field":"phone"', '"field": "phone"',
    '"field":"address"', '"field": "address"',
)


def _sqlite_trigger(editor, name, timing, operation, table, condition):
    editor.execute(f"DROP TRIGGER IF EXISTS {name}")
    editor.execute(
        f"CREATE TRIGGER {name} {timing} {operation} ON {table} "
        f"WHEN {condition} BEGIN SELECT RAISE(ABORT, '{name}'); END;"
    )


def _pg_function(editor, fn_name, body):
    editor.execute(
        f"CREATE OR REPLACE FUNCTION {fn_name}() RETURNS trigger LANGUAGE plpgsql AS $$ "
        f"BEGIN {body} END; $$"
    )


def _pg_trigger(editor, trigger_name, timing_events, table, fn_name):
    editor.execute(f"DROP TRIGGER IF EXISTS {trigger_name} ON {table}")
    editor.execute(
        f"CREATE TRIGGER {trigger_name} {timing_events} ON {table} "
        f"FOR EACH ROW EXECUTE FUNCTION {fn_name}()"
    )


def _dsl_like_sql(pg=False):
    col = "LOWER(NEW.criteria::text)" if pg else "LOWER(CAST(NEW.criteria AS TEXT))"
    mark = "%%" if pg else "%"
    return "(" + " OR ".join(
        f"{col} LIKE '{mark}{token.replace(chr(39), chr(39) * 2)}{mark}'" for token in DSL_TOKENS
    ) + ")"


def _sqlite_install(editor):
    _sqlite_trigger(editor, "ir_imm_exportapproval_u", "BEFORE", "UPDATE",
                    "ir_exportapproval", "1")
    _sqlite_trigger(editor, "ir_imm_exportapproval_d", "BEFORE", "DELETE",
                    "ir_exportapproval", "1")
    approval_cond = (
        "EXISTS (SELECT 1 FROM ir_exportrequest r WHERE r.id = NEW.export_id "
        "AND (r.applicant_id = NEW.approver_id "
        "OR r.status NOT IN ('REQUESTED','FIRST_APPROVED'))) "
        "OR EXISTS (SELECT 1 FROM ir_exportapproval a WHERE a.export_id = NEW.export_id "
        "AND a.decision = 'REJECT') "
        f"OR NEW.approver_role IS NULL OR NEW.approver_role = '' "
        f"OR NEW.approver_role NOT IN {ROLE_SQL} "
        "OR julianday(NEW.reauth_at) IS NULL "
        "OR julianday(NEW.reauth_at) < julianday('now') - (15.0 / 1440.0)"
    )
    _sqlite_trigger(editor, "ir_exportapproval_validate_i", "BEFORE", "INSERT",
                    "ir_exportapproval", approval_cond)
    cv_imm = (
        "(OLD.active = 1 OR EXISTS (SELECT 1 FROM ir_researchcohort c "
        "WHERE c.id = OLD.cohort_id AND c.status IN ('ACTIVE','ARCHIVED'))) AND "
        "(NEW.criteria IS NOT OLD.criteria OR NEW.version_no IS NOT OLD.version_no "
        "OR NEW.criteria_schema_version IS NOT OLD.criteria_schema_version "
        "OR NEW.source_text_digest IS NOT OLD.source_text_digest)"
    )
    _sqlite_trigger(editor, "ir_cv_immutable_u", "BEFORE", "UPDATE",
                    "ir_cohortversion", cv_imm)
    _sqlite_trigger(editor, "ir_cv_dsl_insert_i", "BEFORE", "INSERT",
                    "ir_cohortversion", _dsl_like_sql(False))
    _sqlite_trigger(editor, "ir_cv_dsl_update_u", "BEFORE", "UPDATE",
                    "ir_cohortversion", _dsl_like_sql(False))
    _sqlite_trigger(editor, "ir_artifact_unexpired_delete_d", "BEFORE", "DELETE",
                    "ir_exportartifact",
                    "OLD.purged_at IS NULL OR OLD.storage_ref IS NOT NULL")

    for table, prefix in (
        ("ir_fhiroperationlog", "ir_imm_fhiroperationlog"),
        ("ir_hl7acklog", "ir_imm_hl7acklog"),
    ):
        _sqlite_trigger(editor, f"{prefix}_u", "BEFORE", "UPDATE", table, "1")
        _sqlite_trigger(editor, f"{prefix}_d", "BEFORE", "DELETE", table, "1")

    inbox_raw = (
        "NEW.raw_sha256 IS NOT OLD.raw_sha256 "
        "OR NEW.raw_payload IS NOT OLD.raw_payload "
        "OR NEW.dedupe_key IS NOT OLD.dedupe_key"
    )
    _sqlite_trigger(editor, "ir_hl7inbox_raw_immutable_u", "BEFORE", "UPDATE",
                    "ir_hl7inbox", inbox_raw)
    inbox_cond = (
        "(NEW.processed_at IS NOT NULL AND NEW.processed_at < NEW.received_at) "
        "OR (NEW.status IN ('APPLIED','REJECTED') "
        "AND (NEW.ack_code IS NULL OR NEW.ack_code = '')) "
        "OR (NEW.status = 'APPLIED' AND NOT EXISTS ("
        "SELECT 1 FROM ir_hl7mapping m WHERE m.inbox_id = NEW.id "
        "AND m.outcome IN ('APPLIED','IGNORED')))"
    )
    _sqlite_trigger(editor, "ir_hl7inbox_validate_i", "BEFORE", "INSERT",
                    "ir_hl7inbox", inbox_cond)
    _sqlite_trigger(editor, "ir_hl7inbox_validate_u", "BEFORE", "UPDATE",
                    "ir_hl7inbox", inbox_cond)
    parse_imm = (
        "EXISTS (SELECT 1 FROM ir_hl7inbox i WHERE i.id = OLD.inbox_id "
        "AND i.status = 'APPLIED')"
    )
    _sqlite_trigger(editor, "ir_hl7parseresult_immutable_u", "BEFORE", "UPDATE",
                    "ir_hl7parseresult", parse_imm)
    _sqlite_trigger(editor, "ir_hl7parseresult_immutable_d", "BEFORE", "DELETE",
                    "ir_hl7parseresult", parse_imm)


def _pg_install(editor):
    _pg_function(
        editor, "ir_reject_immutable",
        "RAISE EXCEPTION 'ir_immutable_table_mutation_forbidden' USING ERRCODE = '23514';",
    )
    for table, name in (
        ("ir_exportapproval", "ir_imm_exportapproval"),
        ("ir_fhiroperationlog", "ir_imm_fhiroperationlog"),
        ("ir_hl7acklog", "ir_imm_hl7acklog"),
    ):
        _pg_trigger(editor, name, "BEFORE UPDATE OR DELETE", table,
                    "ir_reject_immutable")

    _pg_function(
        editor, "ir_exportapproval_validate_fn",
        "IF EXISTS (SELECT 1 FROM ir_exportrequest r WHERE r.id = NEW.export_id "
        "AND (r.applicant_id = NEW.approver_id "
        "OR r.status NOT IN ('REQUESTED','FIRST_APPROVED'))) THEN "
        "RAISE EXCEPTION 'ir_export_approval_self_or_state' USING ERRCODE = '23514'; END IF; "
        "IF EXISTS (SELECT 1 FROM ir_exportapproval a WHERE a.export_id = NEW.export_id "
        "AND a.decision = 'REJECT') THEN "
        "RAISE EXCEPTION 'ir_export_approval_after_reject' USING ERRCODE = '23514'; END IF; "
        "IF NEW.approver_role IS NULL OR NEW.approver_role = '' "
        f"OR NEW.approver_role NOT IN {ROLE_SQL} THEN "
        "RAISE EXCEPTION 'ir_export_approval_role' USING ERRCODE = '23514'; END IF; "
        "IF NEW.reauth_at IS NULL OR NEW.reauth_at < (now() - interval '15 minutes') THEN "
        "RAISE EXCEPTION 'ir_export_approval_reauth' USING ERRCODE = '23514'; END IF; "
        "RETURN NEW;",
    )
    _pg_trigger(editor, "ir_exportapproval_validate", "BEFORE INSERT",
                "ir_exportapproval", "ir_exportapproval_validate_fn")

    cv_imm_pg = (
        "IF (OLD.active OR EXISTS (SELECT 1 FROM ir_researchcohort c "
        "WHERE c.id = OLD.cohort_id AND c.status IN ('ACTIVE','ARCHIVED'))) AND "
        "(NEW.criteria IS DISTINCT FROM OLD.criteria "
        "OR NEW.version_no IS DISTINCT FROM OLD.version_no "
        "OR NEW.criteria_schema_version IS DISTINCT FROM OLD.criteria_schema_version "
        "OR NEW.source_text_digest IS DISTINCT FROM OLD.source_text_digest) THEN "
        "RAISE EXCEPTION 'ir_cohortversion_immutable' USING ERRCODE = '23514'; END IF; "
        "RETURN NEW;"
    )
    _pg_function(editor, "ir_cv_immutable_fn", cv_imm_pg)
    _pg_trigger(editor, "ir_cv_immutable", "BEFORE UPDATE", "ir_cohortversion",
                "ir_cv_immutable_fn")
    _pg_function(
        editor, "ir_cv_dsl_fn",
        f"IF {_dsl_like_sql(True)} THEN "
        "RAISE EXCEPTION 'ir_cohortversion_dsl_forbidden' USING ERRCODE = '23514'; "
        "END IF; RETURN NEW;",
    )
    _pg_trigger(editor, "ir_cv_dsl_guard", "BEFORE INSERT OR UPDATE",
                "ir_cohortversion", "ir_cv_dsl_fn")

    _pg_function(
        editor, "ir_artifact_delete_fn",
        "IF OLD.purged_at IS NULL OR OLD.storage_ref IS NOT NULL THEN "
        "RAISE EXCEPTION 'ir_artifact_unexpired_delete_forbidden' USING ERRCODE = '23514'; "
        "END IF; RETURN OLD;",
    )
    _pg_trigger(editor, "ir_artifact_unexpired_delete", "BEFORE DELETE",
                "ir_exportartifact", "ir_artifact_delete_fn")

    _pg_function(
        editor, "ir_hl7inbox_raw_fn",
        "IF NEW.raw_sha256 IS DISTINCT FROM OLD.raw_sha256 "
        "OR NEW.raw_payload IS DISTINCT FROM OLD.raw_payload "
        "OR NEW.dedupe_key IS DISTINCT FROM OLD.dedupe_key THEN "
        "RAISE EXCEPTION 'ir_hl7inbox_raw_immutable' USING ERRCODE = '23514'; END IF; "
        "RETURN NEW;",
    )
    _pg_trigger(editor, "ir_hl7inbox_raw_immutable", "BEFORE UPDATE", "ir_hl7inbox",
                "ir_hl7inbox_raw_fn")
    _pg_function(
        editor, "ir_hl7inbox_validate_fn",
        "IF NEW.processed_at IS NOT NULL AND NEW.processed_at < NEW.received_at THEN "
        "RAISE EXCEPTION 'ir_hl7inbox_processed_before_received' USING ERRCODE = '23514'; "
        "END IF; IF NEW.status IN ('APPLIED','REJECTED') "
        "AND (NEW.ack_code IS NULL OR NEW.ack_code = '') THEN "
        "RAISE EXCEPTION 'ir_hl7inbox_ack_required' USING ERRCODE = '23514'; END IF; "
        "IF NEW.status = 'APPLIED' AND NOT EXISTS (SELECT 1 FROM ir_hl7mapping m "
        "WHERE m.inbox_id = NEW.id AND m.outcome IN ('APPLIED','IGNORED')) THEN "
        "RAISE EXCEPTION 'ir_hl7inbox_applied_mapping_required' USING ERRCODE = '23514'; "
        "END IF; RETURN NEW;",
    )
    _pg_trigger(editor, "ir_hl7inbox_validate", "BEFORE INSERT OR UPDATE",
                "ir_hl7inbox", "ir_hl7inbox_validate_fn")
    _pg_function(
        editor, "ir_hl7parseresult_immutable_fn",
        "IF EXISTS (SELECT 1 FROM ir_hl7inbox i WHERE i.id = OLD.inbox_id "
        "AND i.status = 'APPLIED') THEN "
        "RAISE EXCEPTION 'ir_hl7parseresult_immutable' USING ERRCODE = '23514'; END IF; "
        "IF TG_OP = 'DELETE' THEN RETURN OLD; END IF; RETURN NEW;",
    )
    _pg_trigger(editor, "ir_hl7parseresult_immutable", "BEFORE UPDATE OR DELETE",
                "ir_hl7parseresult", "ir_hl7parseresult_immutable_fn")


def _create_triggers(apps, schema_editor):
    if schema_editor.connection.vendor == "sqlite":
        _sqlite_install(schema_editor)
    elif schema_editor.connection.vendor == "postgresql":
        _pg_install(schema_editor)


def _drop_triggers(apps, schema_editor):
    vendor = schema_editor.connection.vendor
    if vendor == "sqlite":
        names = (
            "ir_imm_exportapproval_u", "ir_imm_exportapproval_d",
            "ir_exportapproval_validate_i", "ir_cv_immutable_u",
            "ir_cv_dsl_insert_i", "ir_cv_dsl_update_u",
            "ir_artifact_unexpired_delete_d", "ir_imm_fhiroperationlog_u",
            "ir_imm_fhiroperationlog_d", "ir_imm_hl7acklog_u",
            "ir_imm_hl7acklog_d", "ir_hl7inbox_raw_immutable_u",
            "ir_hl7inbox_validate_i", "ir_hl7inbox_validate_u",
            "ir_hl7parseresult_immutable_u", "ir_hl7parseresult_immutable_d",
        )
        for name in names:
            schema_editor.execute(f"DROP TRIGGER IF EXISTS {name}")
    elif vendor == "postgresql":
        triggers = (
            ("ir_imm_exportapproval", "ir_exportapproval"),
            ("ir_exportapproval_validate", "ir_exportapproval"),
            ("ir_cv_immutable", "ir_cohortversion"),
            ("ir_cv_dsl_guard", "ir_cohortversion"),
            ("ir_artifact_unexpired_delete", "ir_exportartifact"),
            ("ir_imm_fhiroperationlog", "ir_fhiroperationlog"),
            ("ir_imm_hl7acklog", "ir_hl7acklog"),
            ("ir_hl7inbox_raw_immutable", "ir_hl7inbox"),
            ("ir_hl7inbox_validate", "ir_hl7inbox"),
            ("ir_hl7parseresult_immutable", "ir_hl7parseresult"),
        )
        for name, table in triggers:
            schema_editor.execute(f"DROP TRIGGER IF EXISTS {name} ON {table}")
        for fn in (
            "ir_reject_immutable", "ir_exportapproval_validate_fn",
            "ir_cv_immutable_fn", "ir_cv_dsl_fn", "ir_artifact_delete_fn",
            "ir_hl7inbox_raw_fn", "ir_hl7inbox_validate_fn",
            "ir_hl7parseresult_immutable_fn",
        ):
            schema_editor.execute(f"DROP FUNCTION IF EXISTS {fn}()")


class Migration(migrations.Migration):
    dependencies = [("interop_research", "0001_initial")]

    operations = [migrations.RunPython(_create_triggers, _drop_triggers)]
