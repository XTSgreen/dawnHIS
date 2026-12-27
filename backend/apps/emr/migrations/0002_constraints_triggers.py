from django.db import migrations

PREFIX = "emr_"
IMMUTABLE_TABLES = (
    "notesignature",
    "qualityrectification",
    "infectionreport",
)


def table(apps, model_name):
    return apps.get_model("emr", model_name)._meta.db_table


def sqlite_guard(editor, tbl, trigger_name, operation, condition, timing="BEFORE"):
    editor.execute(f"DROP TRIGGER IF EXISTS {trigger_name}")
    editor.execute(
        f"CREATE TRIGGER {trigger_name} {timing} {operation} ON {tbl} "
        f"WHEN {condition} BEGIN SELECT RAISE(ABORT, '{trigger_name}'); END;"
    )


def cnv_core_changes(pg):
    op = "IS DISTINCT FROM" if pg else "IS NOT"
    columns = (
        "note_id", "version", "content_jsonb", "template_code", "template_version",
        "snapshot_hash", "author_id", "signed_at", "created_at", "amends_version_id",
        "reason_code", "reason_text", "authorized_by", "updated_at",
    )
    parts = [f"NEW.{column} {op} OLD.{column}" for column in columns]
    status_bad = (
        f"(NEW.status {op} OLD.status AND NOT (OLD.status = 'SIGNED' AND NEW.status = 'AMENDED'))"
    )
    parts.append(status_bad)
    return " OR ".join(parts)


def invite_self_exists(pg=False):
    return (
        f"EXISTS (SELECT 1 FROM {PREFIX}consultationrecord c "
        "WHERE c.id = NEW.consult_id AND c.requester_id = NEW.invitee_id)"
    )


def grant_accepted_missing(pg=False):
    return (
        "NOT EXISTS (SELECT 1 FROM " + PREFIX + "consultationrecord c "
        "WHERE c.id = NEW.consult_id AND c.status = 'ACCEPTED' "
        "AND c.encounter_id = NEW.encounter_id)"
    )


def legal_hold_active(pg=False, table_col="NEW"):
    archive_id = f"{table_col}.id" if table_col == "NEW" else "OLD.id"
    encounter_id = f"{table_col}.encounter_id" if table_col == "NEW" else "OLD.encounter_id"
    return (
        f"EXISTS (SELECT 1 FROM {PREFIX}legalhold h WHERE h.status = 'ACTIVE' "
        f"AND (h.archive_id = {archive_id} OR h.encounter_id = {encounter_id}))"
    )


def sqlite_install(apps, editor):
    cnv = table(apps, "ClinicalNoteVersion")
    sqlite_guard(editor, cnv, "emr_cnv_signed_immutable_delete", "DELETE",
                 "OLD.status IN ('SIGNED','AMENDED')")
    sqlite_guard(
        editor, cnv, "emr_cnv_signed_immutable_update", "UPDATE",
        "OLD.status IN ('SIGNED','AMENDED') AND (" + cnv_core_changes(False) + ")",
    )
    for name in IMMUTABLE_TABLES:
        tbl = table(apps, {"notesignature": "NoteSignature",
                           "qualityrectification": "QualityRectification",
                           "infectionreport": "InfectionReport"}[name])
        sqlite_guard(editor, tbl, f"emr_{name}_immutable_update", "UPDATE", "TRUE")
        sqlite_guard(editor, tbl, f"emr_{name}_immutable_delete", "DELETE", "TRUE")
    invite = table(apps, "ConsultInvite")
    for operation in ("INSERT", "UPDATE"):
        sqlite_guard(editor, invite, f"emr_invite_self_{operation.lower()}", operation,
                     invite_self_exists(False))
    grant = table(apps, "ConsultGrant")
    sqlite_guard(editor, grant, "emr_consultgrant_no_delete", "DELETE", "TRUE")
    core = (
        "NEW.consult_id IS NOT OLD.consult_id OR NEW.invitee_id IS NOT OLD.invitee_id "
        "OR NEW.encounter_id IS NOT OLD.encounter_id OR NEW.scope IS NOT OLD.scope "
        "OR NEW.granted_at IS NOT OLD.granted_at OR NEW.expires_at IS NOT OLD.expires_at "
        "OR (NEW.status IS NOT OLD.status AND NOT "
        "(OLD.status = 'ACTIVE' AND NEW.status IN ('REVOKED','EXPIRED')))"
    )
    sqlite_guard(editor, grant, "emr_consultgrant_core_update", "UPDATE", core)
    for operation in ("INSERT", "UPDATE"):
        sqlite_guard(editor, grant, f"emr_consultgrant_accepted_{operation.lower()}", operation,
                     f"NEW.status = 'ACTIVE' AND {grant_accepted_missing(False)}")
    archive = table(apps, "MedicalRecordArchive")
    sqlite_guard(
        editor, archive, "emr_archive_release_legal_hold_insert", "INSERT",
        "NEW.status = 'RELEASED' AND (NEW.legal_hold = 1 OR "
        + legal_hold_active(False, "NEW") + ")",
    )
    sqlite_guard(
        editor, archive, "emr_archive_release_legal_hold_update", "UPDATE",
        "NEW.status = 'RELEASED' AND (NEW.legal_hold = 1 OR OLD.legal_hold = 1 OR "
        + legal_hold_active(False, "NEW") + ")",
    )


def pg_guard(editor, tbl, trigger_name, operation, condition):
    editor.execute(
        f"CREATE OR REPLACE FUNCTION {trigger_name}() RETURNS trigger LANGUAGE plpgsql AS $$ "
        f"BEGIN IF {condition} THEN RAISE EXCEPTION '{trigger_name}' USING ERRCODE = '23514'; "
        f"END IF; RETURN {'OLD' if operation.strip() == 'DELETE' else 'NEW'}; END; $$"
    )
    editor.execute(f"DROP TRIGGER IF EXISTS {trigger_name} ON {tbl}")
    editor.execute(
        f"CREATE TRIGGER {trigger_name} BEFORE {operation} ON {tbl} "
        f"FOR EACH ROW EXECUTE FUNCTION {trigger_name}()"
    )


def pg_constraint(editor, tbl, trigger_name, operation, relation, predicate):
    editor.execute(
        f"CREATE OR REPLACE FUNCTION {trigger_name}() RETURNS trigger LANGUAGE plpgsql AS $$ "
        f"BEGIN IF EXISTS (SELECT 1 FROM {relation} r WHERE ({predicate})) THEN "
        f"RAISE EXCEPTION '{trigger_name}' USING ERRCODE = '23514'; END IF; RETURN NULL; END; $$"
    )
    editor.execute(f"DROP TRIGGER IF EXISTS {trigger_name} ON {tbl}")
    editor.execute(
        f"CREATE CONSTRAINT TRIGGER {trigger_name} AFTER {operation} ON {tbl} "
        f"DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION {trigger_name}()"
    )


def pg_install(apps, editor):
    cnv = table(apps, "ClinicalNoteVersion")
    editor.execute(
        f"CREATE OR REPLACE FUNCTION emr_cnv_signed_immutable() RETURNS trigger "
        "LANGUAGE plpgsql AS $$ BEGIN IF TG_OP = 'DELETE' THEN "
        "IF OLD.status IN ('SIGNED','AMENDED') THEN "
        "RAISE EXCEPTION 'clinical_note_version_immutable' USING ERRCODE = '23514'; END IF; "
        "RETURN OLD; END IF; "
        "IF OLD.status IN ('SIGNED','AMENDED') AND ("
        + cnv_core_changes(True)
        + ") THEN RAISE EXCEPTION 'clinical_note_version_immutable' USING ERRCODE = '23514'; "
        "END IF; RETURN NEW; END; $$"
    )
    editor.execute(f"DROP TRIGGER IF EXISTS emr_cnv_signed_immutable ON {cnv}")
    editor.execute(
        f"CREATE TRIGGER emr_cnv_signed_immutable BEFORE UPDATE OR DELETE ON {cnv} "
        "FOR EACH ROW EXECUTE FUNCTION emr_cnv_signed_immutable()"
    )
    editor.execute(
        "CREATE OR REPLACE FUNCTION emr_immutable_row() RETURNS trigger LANGUAGE plpgsql AS $$ "
        "BEGIN RAISE EXCEPTION 'emr_immutable_row' USING ERRCODE = '23514'; END; $$"
    )
    for name in IMMUTABLE_TABLES:
        tbl = table(apps, {"notesignature": "NoteSignature",
                           "qualityrectification": "QualityRectification",
                           "infectionreport": "InfectionReport"}[name])
        editor.execute(f"DROP TRIGGER IF EXISTS emr_{name}_immutable ON {tbl}")
        editor.execute(
            f"CREATE TRIGGER emr_{name}_immutable BEFORE UPDATE OR DELETE ON {tbl} "
            "FOR EACH ROW EXECUTE FUNCTION emr_immutable_row()"
        )
    invite = table(apps, "ConsultInvite")
    pg_constraint(
        editor, invite, "emr_invite_self_check", "INSERT OR UPDATE", f"{PREFIX}consultationrecord",
        f"r.id = NEW.consult_id AND r.requester_id = NEW.invitee_id",
    )
    grant = table(apps, "ConsultGrant")
    grant_core = (
        "NEW.consult_id IS DISTINCT FROM OLD.consult_id "
        "OR NEW.invitee_id IS DISTINCT FROM OLD.invitee_id "
        "OR NEW.encounter_id IS DISTINCT FROM OLD.encounter_id "
        "OR NEW.scope IS DISTINCT FROM OLD.scope "
        "OR NEW.granted_at IS DISTINCT FROM OLD.granted_at "
        "OR NEW.expires_at IS DISTINCT FROM OLD.expires_at "
        "OR (NEW.status IS DISTINCT FROM OLD.status AND NOT "
        "(OLD.status = 'ACTIVE' AND NEW.status IN ('REVOKED','EXPIRED')))"
    )
    editor.execute(
        "CREATE OR REPLACE FUNCTION emr_consultgrant_guard() RETURNS trigger LANGUAGE plpgsql AS $$ "
        "BEGIN IF TG_OP = 'DELETE' THEN RAISE EXCEPTION 'emr_consult_grant_immutable' "
        "USING ERRCODE = '23514'; END IF; "
        f"IF TG_OP = 'UPDATE' AND ({grant_core}) THEN "
        "RAISE EXCEPTION 'emr_consult_grant_immutable' USING ERRCODE = '23514'; END IF; "
        "RETURN NEW; END; $$"
    )
    editor.execute(f"DROP TRIGGER IF EXISTS emr_consultgrant_guard ON {grant}")
    editor.execute(
        f"CREATE TRIGGER emr_consultgrant_guard BEFORE INSERT OR UPDATE OR DELETE ON {grant} "
        "FOR EACH ROW EXECUTE FUNCTION emr_consultgrant_guard()"
    )
    editor.execute(
        "CREATE OR REPLACE FUNCTION emr_consultgrant_accepted_check() RETURNS trigger "
        "LANGUAGE plpgsql AS $$ BEGIN "
        "IF NEW.status = 'ACTIVE' AND NOT EXISTS (SELECT 1 FROM "
        f"{PREFIX}consultationrecord c WHERE c.id = NEW.consult_id "
        "AND c.status = 'ACCEPTED' AND c.encounter_id = NEW.encounter_id) THEN "
        "RAISE EXCEPTION 'emr_consult_grant_requires_accepted' USING ERRCODE = '23514'; "
        "END IF; RETURN NULL; END; $$"
    )
    editor.execute(f"DROP TRIGGER IF EXISTS emr_consultgrant_accepted_check ON {grant}")
    editor.execute(
        f"CREATE CONSTRAINT TRIGGER emr_consultgrant_accepted_check AFTER INSERT OR UPDATE ON {grant} "
        "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
        "EXECUTE FUNCTION emr_consultgrant_accepted_check()"
    )
    archive = table(apps, "MedicalRecordArchive")
    editor.execute(
        "CREATE OR REPLACE FUNCTION emr_archive_release_guard() RETURNS trigger "
        "LANGUAGE plpgsql AS $$ BEGIN IF NEW.status = 'RELEASED' THEN "
        "IF NEW.legal_hold THEN RAISE EXCEPTION 'emr_archive_release_blocked_by_legal_hold' "
        "USING ERRCODE = '23514'; END IF; "
        "IF TG_OP = 'UPDATE' AND OLD.legal_hold THEN RAISE EXCEPTION "
        "'emr_archive_release_blocked_by_legal_hold' USING ERRCODE = '23514'; END IF; "
        "IF EXISTS (SELECT 1 FROM " + PREFIX + "legalhold h WHERE h.status = 'ACTIVE' AND "
        "(h.archive_id = NEW.id OR h.encounter_id = NEW.encounter_id)) THEN RAISE EXCEPTION "
        "'emr_archive_release_blocked_by_legal_hold' USING ERRCODE = '23514'; END IF; "
        "END IF; RETURN NEW; END; $$"
    )
    editor.execute(f"DROP TRIGGER IF EXISTS emr_archive_release_guard ON {archive}")
    editor.execute(
        f"CREATE TRIGGER emr_archive_release_guard BEFORE INSERT OR UPDATE ON {archive} "
        "FOR EACH ROW EXECUTE FUNCTION emr_archive_release_guard()"
    )
    # 将 Django 默认 FK 改为 ON DELETE RESTRICT，保留延迟语义。
    with editor.connection.cursor() as cursor:
        cursor.execute(
            "SELECT c.conname, t.relname, pg_get_constraintdef(c.oid) FROM pg_constraint c "
            "JOIN pg_class t ON t.oid = c.conrelid JOIN pg_namespace n ON n.oid = t.relnamespace "
            "WHERE c.contype = 'f' AND n.nspname = current_schema() AND left(t.relname, %s) = %s",
            [len(PREFIX), PREFIX],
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
            f"ADD CONSTRAINT {quote(name)} " + definition
        )


def install(apps, editor):
    if editor.connection.vendor == "postgresql":
        pg_install(apps, editor)
    else:
        sqlite_install(apps, editor)


def uninstall(apps, editor):
    with editor.connection.cursor() as cursor:
        if editor.connection.vendor == "sqlite":
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name LIKE %s",
                [PREFIX + "%"],
            )
            for (name,) in cursor.fetchall():
                editor.execute(f"DROP TRIGGER IF EXISTS {editor.quote_name(name)}")
            return
        cursor.execute(
            "SELECT t.tgname, c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE NOT t.tgisinternal "
            "AND n.nspname = current_schema() AND left(c.relname, %s) = %s",
            [len(PREFIX), PREFIX],
        )
        functions = set()
        for trigger_name, target in cursor.fetchall():
            editor.execute(
                f"DROP TRIGGER IF EXISTS {editor.quote_name(trigger_name)} ON {editor.quote_name(target)}"
            )
            functions.add(trigger_name)
        functions.update({"emr_immutable_row", "emr_cnv_signed_immutable", "emr_consultgrant_guard",
                          "emr_archive_release_guard"})
        for function_name in sorted(functions):
            editor.execute(f"DROP FUNCTION IF EXISTS {editor.quote_name(function_name)}()")


class Migration(migrations.Migration):
    dependencies = [("emr", "0001_initial")]
    operations = [migrations.RunPython(install, uninstall)]
