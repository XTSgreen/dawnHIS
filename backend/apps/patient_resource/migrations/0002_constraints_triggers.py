from django.db import migrations

PREFIX = "patient_resource_"
IMMUTABLE = (
    "patientalias", "queuecalllog", "bedoccupancyhistory", "dischargerecord", "greenchannelusage", "queuepolicy",
)
SCOPES = "'registration','lab','imaging','pharmacy','bed_reserve'"
LIVE_ENCOUNTER = "'PLANNED','ARRIVED','IN_PROGRESS','ACTIVE','REGISTERED','IN_CONSULTATION'"
TERMINAL_ENCOUNTER = "'CLOSED','DISCHARGED','CANCELLED'"
FROZEN_APPROVAL = (
    "'APPROVED','ACTIVE','CONSUMED','EXPIRED','REVOKED','REJECTED','CANCELLED'"
)


def table(name):
    return PREFIX + name


def same_patient(column):
    return f"NOT EXISTS (SELECT 1 FROM {table('encounter')} e WHERE e.id = r.{column} AND e.patient_id = r.patient_id)"


def usage_condition(pg):
    """Usage 必须在授权 ACTIVE、原有效期内、scope 内且关联就诊处于活动态。"""
    scope = "g.scope ? NEW.target_type" if pg else "NEW.target_type IN (SELECT value FROM json_each(g.scope))"
    return (
        f"NOT EXISTS (SELECT 1 FROM {table('greenchannelgrant')} g "
        f"JOIN {table('encounter')} e ON e.id = g.encounter_id "
        f"WHERE g.id = NEW.grant_id AND g.status = 'ACTIVE' "
        f"AND NEW.consumed_at >= g.granted_at AND NEW.consumed_at < g.expires_at "
        f"AND e.status NOT IN ({TERMINAL_ENCOUNTER}) AND {scope})"
    )


def consistency(pg):
    clock = "clock_timestamp()" if pg else "strftime('%Y-%m-%d %H:%M:%f','now')"
    json_type = "jsonb_typeof" if pg else "json_type"
    scopes = (
        f"jsonb_typeof(r.scope) IS DISTINCT FROM 'array' OR CASE WHEN jsonb_typeof(r.scope) = 'array' THEN "
        f"jsonb_array_length(r.scope) = 0 OR EXISTS (SELECT 1 FROM jsonb_array_elements(r.scope) s(value) "
        f"WHERE jsonb_typeof(s.value) <> 'string' OR s.value #>> '{{}}' NOT IN ({SCOPES})) ELSE FALSE END"
    ) if pg else (
        f"json_type(r.scope) <> 'array' OR json_array_length(r.scope) = 0 OR "
        f"EXISTS (SELECT 1 FROM json_each(r.scope) s WHERE s.type <> 'text' OR s.value NOT IN ({SCOPES}))"
    )
    live_occupancy = (
        f"NOT EXISTS (SELECT 1 FROM {table('encounter')} e WHERE e.id = r.encounter_id "
        f"AND e.mode IN ('INPATIENT','OBSERVATION','EMERGENCY') AND e.status IN ({LIVE_ENCOUNTER}))"
    )
    return {
        "activebedoccupancy": f"{same_patient('encounter_id')} OR {live_occupancy} OR NOT EXISTS "
        f"(SELECT 1 FROM {table('bed')} b WHERE b.id = r.bed_id AND b.status = r.status)",
        "queueticket": same_patient("encounter_id"),
        "dischargerecall": f"{same_patient('source_encounter_id')} OR (r.new_encounter_id IS NOT NULL "
        f"AND (r.new_encounter_id = r.source_encounter_id OR {same_patient('new_encounter_id')}))",
        "greenchannelapproval": f"{same_patient('encounter_id')} OR r.approved_by = r.requested_by OR ({scopes})",
        "greenchannelgrant": f"({scopes}) OR NOT EXISTS (SELECT 1 FROM {table('greenchannelapproval')} a "
        f"WHERE a.id = r.approval_id AND a.encounter_id = r.encounter_id AND a.scope = r.scope "
        f"AND r.expires_at <= a.valid_until)",
        "greenchannelusage": f"NOT EXISTS (SELECT 1 FROM {table('greenchannelgrant')} g "
        f"JOIN {table('encounter')} e ON e.id = g.encounter_id "
        f"WHERE g.id = r.grant_id AND r.consumed_at >= g.granted_at AND r.consumed_at < g.expires_at "
        f"AND e.status NOT IN ({TERMINAL_ENCOUNTER}) AND "
        + ("g.scope ? r.target_type)" if pg else "r.target_type IN (SELECT value FROM json_each(g.scope)))"),
        "triagerecord": f"{same_patient('encounter_id')} OR {json_type}(r.vitals) <> 'object'",
        "registration": f"{same_patient('encounter_id')} OR NOT EXISTS (SELECT 1 FROM {table('slothold')} h "
        f"WHERE h.id = r.hold_id AND h.slot_id = r.slot_id AND h.patient_id = r.patient_id)",
        "dischargerecord": f"r.discharged_at > {clock}",
        "patientidentifier": f"r.status = 'ACTIVE' AND NOT EXISTS (SELECT 1 FROM {table('patient')} p "
        f"WHERE p.id = r.patient_id AND p.status = 'ACTIVE')",
    }


SCHEDULE_GUARD = (
    "OLD.status IN ('PUBLISHED','CLOSED') AND (NEW.status NOT IN ('PUBLISHED','CLOSED') OR "
    "(OLD.status = 'CLOSED' AND NEW.status <> 'CLOSED') OR NEW.doctor_id <> OLD.doctor_id OR "
    "NEW.department_code <> OLD.department_code OR NEW.start_at <> OLD.start_at OR NEW.end_at <> OLD.end_at)"
)
ARCHIVE_GUARD = (
    f"NOT EXISTS (SELECT 1 FROM {table('bedoccupancyhistory')} h WHERE h.occupancy_id = OLD.id "
    "AND h.patient_id = OLD.patient_id AND h.encounter_id = OLD.encounter_id AND h.bed_id = OLD.bed_id "
    "AND h.from_status = OLD.status AND h.to_status IN ('RELEASED','CANCELLED'))"
)


def guards(pg=False):
    def different(column):
        op = "IS DISTINCT FROM" if pg else "IS NOT"
        return f"NEW.{column} {op} OLD.{column}"

    approval_frozen = (
        f"OLD.status IN ({FROZEN_APPROVAL}) AND ("
        + " OR ".join(different(name) for name in (
            "scope", "encounter_id", "patient_id", "requested_by", "approved_by",
        )) + ")"
    )
    grant_frozen = "(" + " OR ".join(different(name) for name in (
        "scope", "approval_id", "encounter_id",
    )) + ")"
    return (
        ("doctorschedule", "schedule_update", "UPDATE", SCHEDULE_GUARD),
        ("doctorschedule", "schedule_delete", "DELETE", "OLD.status IN ('PUBLISHED','CLOSED')"),
        ("activebedoccupancy", "archive_required", "DELETE", ARCHIVE_GUARD),
        ("encounter", "encounter_owner", "UPDATE", "OLD.patient_id <> NEW.patient_id"),
        ("encounter", "encounter_terminal", "UPDATE",
         "OLD.status IN ('CLOSED','DISCHARGED','CANCELLED') AND NEW.status <> OLD.status"),
        ("encounter", "encounter_discharge_record", "UPDATE",
         f"NEW.status = 'DISCHARGED' AND OLD.status <> 'DISCHARGED' AND NOT EXISTS "
         f"(SELECT 1 FROM {table('dischargerecord')} d WHERE d.encounter_id = NEW.id)"),
        ("encounter", "encounter_terminal_bed", "UPDATE",
         f"NEW.status IN ({TERMINAL_ENCOUNTER}) AND EXISTS (SELECT 1 FROM {table('activebedoccupancy')} o "
         f"WHERE o.encounter_id = OLD.id)"),
        ("encounter", "encounter_terminal_ticket", "UPDATE",
         f"NEW.status IN ({TERMINAL_ENCOUNTER}) AND EXISTS (SELECT 1 FROM {table('queueticket')} t "
         f"WHERE t.encounter_id = OLD.id AND t.status IN ('CALLED','IN_CONSULTATION'))"),
        ("bed", "bed_parent_status", "UPDATE",
         f"EXISTS (SELECT 1 FROM {table('activebedoccupancy')} o "
         f"WHERE o.bed_id = OLD.id AND o.status <> NEW.status)"),
        ("greenchannelapproval", "approval_frozen", "UPDATE", approval_frozen),
        ("greenchannelgrant", "grant_frozen", "UPDATE", grant_frozen),
        ("greenchannelusage", "usage_insert_guard", "INSERT", usage_condition(pg)),
        ("patient", "mrn_permanent", "UPDATE", "OLD.mrn <> NEW.mrn OR (OLD.status = 'MERGED_REDIRECT' AND NEW.status <> OLD.status)"),
        ("patient", "mrn_nonreusable", "DELETE", "TRUE"),
    )


def sqlite_guard(editor, name, trigger, operation, condition, timing="BEFORE"):
    editor.execute(f"DROP TRIGGER IF EXISTS pr_{trigger}_{operation.lower()}")
    editor.execute(f"CREATE TRIGGER pr_{trigger}_{operation.lower()} {timing} {operation} ON {table(name)} "
                   f"WHEN {condition} BEGIN SELECT RAISE(ABORT, 'pr_{trigger}'); END;")


def sqlite_install(apps, editor):
    for name in IMMUTABLE:
        for operation in ("UPDATE", "DELETE"):
            sqlite_guard(editor, name, f"{name}_immutable", operation, "TRUE")
    for name, trigger, operation, condition in guards(False):
        sqlite_guard(editor, name, trigger, operation, condition)
    overlaps = (
        "NEW.status IN ('PUBLISHED','CLOSED') AND EXISTS "
        f"(SELECT 1 FROM {table('doctorschedule')} s WHERE s.doctor_id = NEW.doctor_id "
        "AND s.id <> NEW.id AND s.status IN ('PUBLISHED','CLOSED') AND "
        "NEW.start_at < s.end_at AND s.start_at < NEW.end_at)"
    )
    for operation in ("INSERT", "UPDATE"):
        sqlite_guard(editor, "doctorschedule", "schedule_overlap", operation, overlaps)
    for name, predicate in consistency(False).items():
        for operation in ("INSERT", "UPDATE"):
            condition = f"EXISTS (SELECT 1 FROM {table(name)} r WHERE r.id = NEW.id AND ({predicate}))"
            if name == "activebedoccupancy" and operation == "UPDATE":
                transient = (
                    "OLD.status = 'RESERVED' AND NEW.status = 'OCCUPIED' AND "
                    "NEW.version = OLD.version + 1 AND "
                    "OLD.bed_id = NEW.bed_id AND OLD.patient_id = NEW.patient_id "
                    "AND OLD.encounter_id = NEW.encounter_id AND "
                    f"EXISTS (SELECT 1 FROM {table('encounter')} e WHERE e.id = NEW.encounter_id "
                    f"AND e.patient_id = NEW.patient_id AND e.mode IN ('INPATIENT','OBSERVATION','EMERGENCY') "
                    f"AND e.status IN ({LIVE_ENCOUNTER})) AND "
                    f"EXISTS (SELECT 1 FROM {table('bed')} b WHERE b.id = NEW.bed_id AND b.status = 'RESERVED')"
                )
                condition = f"({condition}) AND NOT ({transient})"
            sqlite_guard(editor, name, f"{name}_consistent", operation, condition, "AFTER")
    active_count = (
        f"(SELECT count(*) FROM {table('registration')} b WHERE b.slot_id = NEW.id "
        "AND b.status IN ('HELD','BOOKED')) + "
        f"(SELECT count(*) FROM {table('slothold')} h WHERE h.slot_id = NEW.id AND h.status = 'ACTIVE')"
    )
    slot_sum = (
        f"(SELECT coalesce(sum(s.capacity), 0) FROM {table('scheduleslot')} s "
        "WHERE s.schedule_id = NEW.schedule_id AND s.id <> NEW.id) + NEW.capacity"
    )
    for operation in ("INSERT", "UPDATE"):
        sqlite_guard(editor, "scheduleslot", "slot_bounds", operation,
                     "NEW.used < 0 OR NEW.capacity < 0 OR NEW.used > NEW.capacity")
        sqlite_guard(editor, "scheduleslot", "slot_usage_count", operation,
                     f"NEW.used <> {active_count}")
        sqlite_guard(editor, "scheduleslot", "slot_capacity", operation,
                     f"{slot_sum} > coalesce((SELECT capacity FROM {table('doctorschedule')} "
                     "WHERE id = NEW.schedule_id), -1)")
    schedule_sum = (
        f"(SELECT coalesce(sum(s.capacity), 0) FROM {table('scheduleslot')} s "
        "WHERE s.schedule_id = NEW.id)"
    )
    for operation in ("INSERT", "UPDATE"):
        sqlite_guard(editor, "doctorschedule", "schedule_capacity", operation,
                     f"{schedule_sum} > NEW.capacity")
    sqlite_guard(editor, "patient", "identifier_canonical", "UPDATE",
                 f"NEW.status = 'MERGED_REDIRECT' AND EXISTS (SELECT 1 FROM {table('patientidentifier')} i "
                 "WHERE i.patient_id = OLD.id AND i.status = 'ACTIVE')")
    for parent, children in restrictive_fks(apps).items():
        condition = " OR ".join(f"EXISTS (SELECT 1 FROM {child} WHERE {column} = OLD.id)" for child, column in children)
        sqlite_guard(editor, parent.removeprefix(PREFIX), f"{parent}_restrict", "DELETE", condition)


def restrictive_fks(apps):
    result = {}
    for model in apps.get_app_config("patient_resource").get_models():
        for field in model._meta.local_fields:
            if field.many_to_one or field.one_to_one:
                parent = field.remote_field.model._meta.db_table
                result.setdefault(parent, []).append((model._meta.db_table, field.column))
    return result


def pg_guard(editor, name, trigger, operation, condition):
    editor.execute(f"CREATE OR REPLACE FUNCTION pr_{trigger}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                   f"IF {condition} THEN RAISE EXCEPTION 'pr_{trigger}' USING ERRCODE = '23514'; END IF; "
                   f"RETURN {'OLD' if operation == 'DELETE' else 'NEW'}; END; $$")
    editor.execute(f"DROP TRIGGER IF EXISTS pr_{trigger} ON {table(name)}")
    editor.execute(f"CREATE TRIGGER pr_{trigger} BEFORE {operation} ON {table(name)} "
                   f"FOR EACH ROW EXECUTE FUNCTION pr_{trigger}()")


def pg_deferred(editor, target, function, relation, predicate, *, operations="INSERT OR UPDATE"):
    editor.execute(f"CREATE OR REPLACE FUNCTION pr_{function}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                   f"IF EXISTS (SELECT 1 FROM {relation} r WHERE ({predicate})) THEN "
                   f"RAISE EXCEPTION 'pr_{function}' USING ERRCODE = '23514'; END IF; RETURN NULL; END; $$")
    editor.execute(f"DROP TRIGGER IF EXISTS pr_{function} ON {table(target)}")
    editor.execute(f"CREATE CONSTRAINT TRIGGER pr_{function} AFTER {operations} ON {table(target)} "
                   "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION "
                   f"pr_{function}()")


def pg_install(apps, editor):
    editor.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")
    editor.execute(f"ALTER TABLE {table('doctorschedule')} DROP CONSTRAINT IF EXISTS pr_schedule_overlap")
    editor.execute(f"ALTER TABLE {table('doctorschedule')} ADD CONSTRAINT pr_schedule_overlap "
                   "EXCLUDE USING gist (doctor_id WITH =, tstzrange(start_at, end_at, '[)') WITH &&) "
                   "WHERE (status IN ('PUBLISHED','CLOSED'))")
    pg_guard(editor, IMMUTABLE[0], "immutable", "UPDATE OR DELETE", "TRUE")
    for name in IMMUTABLE[1:]:
        editor.execute(f"DROP TRIGGER IF EXISTS pr_immutable ON {table(name)}")
        editor.execute(f"CREATE TRIGGER pr_immutable BEFORE UPDATE OR DELETE ON {table(name)} "
                       "FOR EACH ROW EXECUTE FUNCTION pr_immutable()")
    for name, trigger, operation, condition in guards(True):
        pg_guard(editor, name, trigger, operation, condition)
    for name, predicate in consistency(True).items():
        pg_deferred(editor, name, f"{name}_consistent", table(name), f"r.id = NEW.id AND ({predicate})")
    occupancy_rule = consistency(True)["activebedoccupancy"]
    pg_deferred(editor, "bed", "bed_consistent", table("activebedoccupancy"),
                f"r.bed_id = NEW.id AND ({occupancy_rule})")
    pg_deferred(editor, "encounter", "encounter_admittable", table("activebedoccupancy"),
                f"r.encounter_id = NEW.id AND ({occupancy_rule})")
    pg_deferred(editor, "patient", "identifier_canonical", table("patientidentifier"),
                f"r.patient_id = NEW.id AND ({consistency(True)['patientidentifier']})")
    for name, column in (("scheduleslot", "id"), ("slothold", "slot_id"), ("registration", "slot_id")):
        pg_deferred(editor, name, f"{name}_count", table("scheduleslot"),
                    f"r.id IN (CASE WHEN TG_OP <> 'INSERT' THEN OLD.{column} END, "
                    f"CASE WHEN TG_OP <> 'DELETE' THEN NEW.{column} END) AND r.used <> "
                    f"(SELECT count(*) FROM {table('registration')} b WHERE b.slot_id = r.id "
                    "AND b.status IN ('HELD','BOOKED')) + "
                    f"(SELECT count(*) FROM {table('slothold')} h WHERE h.slot_id = r.id AND h.status = 'ACTIVE')",
                    operations="INSERT OR UPDATE OR DELETE")
    for name, column in (("doctorschedule", "id"), ("scheduleslot", "schedule_id")):
        pg_deferred(editor, name, f"{name}_capacity", table("doctorschedule"),
                    f"r.id IN (CASE WHEN TG_OP <> 'INSERT' THEN OLD.{column} END, "
                    f"CASE WHEN TG_OP <> 'DELETE' THEN NEW.{column} END) AND r.status IN ('PUBLISHED','CLOSED') "
                    f"AND r.capacity < (SELECT coalesce(sum(s.capacity),0) FROM {table('scheduleslot')} s "
                    "WHERE s.schedule_id = r.id)",
                    operations="INSERT OR UPDATE OR DELETE")

    # Django's default FK action is NO ACTION. Preserve deferred inserts while enforcing RESTRICT deletes.
    with editor.connection.cursor() as cursor:
        cursor.execute("SELECT c.conname, t.relname, pg_get_constraintdef(c.oid) FROM pg_constraint c "
                       "JOIN pg_class t ON t.oid = c.conrelid JOIN pg_namespace n ON n.oid = t.relnamespace "
                       "WHERE c.contype = 'f' AND n.nspname = current_schema() AND left(t.relname, %s) = %s",
                       [len(PREFIX), PREFIX])
        relations = cursor.fetchall()
    for name, target, definition in relations:
        quote = editor.quote_name
        if "ON DELETE" in definition:
            definition = definition.replace("ON DELETE NO ACTION", "ON DELETE RESTRICT")
        else:
            definition = definition.replace(" DEFERRABLE", " ON DELETE RESTRICT DEFERRABLE")
        editor.execute(f"ALTER TABLE {quote(target)} DROP CONSTRAINT {quote(name)}, "
                       f"ADD CONSTRAINT {quote(name)} " + definition)


def install(apps, editor):
    if editor.connection.vendor == "postgresql":
        pg_install(apps, editor)
    else:
        sqlite_install(apps, editor)


def uninstall(apps, editor):
    with editor.connection.cursor() as cursor:
        if editor.connection.vendor == "sqlite":
            cursor.execute("SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name LIKE %s", [PREFIX + "%"])
            for name, in cursor.fetchall():
                editor.execute(f"DROP TRIGGER {editor.quote_name(name)}")
            return
        cursor.execute("SELECT t.tgname, c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
                       "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE NOT t.tgisinternal "
                       "AND n.nspname = current_schema() AND left(c.relname, %s) = %s",
                       [len(PREFIX), PREFIX])
        functions = set()
        for trigger, target in cursor.fetchall():
            editor.execute(f"DROP TRIGGER IF EXISTS {editor.quote_name(trigger)} ON {editor.quote_name(target)}")
            functions.add(trigger)
        for function in sorted(functions):
            editor.execute(f"DROP FUNCTION IF EXISTS {editor.quote_name(function)}()")
    editor.execute(f"ALTER TABLE {table('doctorschedule')} DROP CONSTRAINT IF EXISTS pr_schedule_overlap")


class Migration(migrations.Migration):
    dependencies = [("patient_resource", "0001_initial")]
    operations = [migrations.RunPython(install, uninstall)]
