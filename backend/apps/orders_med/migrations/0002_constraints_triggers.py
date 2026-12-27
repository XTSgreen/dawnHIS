"""模块 05 双引擎不可变、库存守恒与安全门禁触发器。"""

from django.db import migrations

IMMUTABLE_TABLES = (
    "orders_med_inventoryledger",
    "orders_med_skintestsignature",
    "orders_med_medicationadministration",
    "orders_med_medadmineventlink",
    "orders_med_recallnoticereceipt",
    "orders_med_ordersafetysnapshot",
    "orders_med_orderdiscontinue",
    "orders_med_planpausehistory",
    "orders_med_overrideconsumption",
    "orders_med_overrideauthevidence",
    "orders_med_skintestgateevidence",
    "orders_med_retrospectiveadminreview",
    "orders_med_recallinventoryaction",
    "orders_med_drugrecallbatchscope",
    "orders_med_returnreceipt",
)


def _sqlite(editor, name, timing, operation, table, condition):
    editor.execute(f"DROP TRIGGER IF EXISTS {name}")
    editor.execute(
        f"CREATE TRIGGER {name} {timing} {operation} ON {table} "
        f"WHEN {condition} BEGIN SELECT RAISE(ABORT, '{name}'); END;"
    )


def _pg(editor, name, table, operation, condition):
    fn = f"{name}_fn"
    editor.execute(
        f"CREATE OR REPLACE FUNCTION {fn}() RETURNS trigger LANGUAGE plpgsql AS $$ "
        f"BEGIN IF {condition} THEN RAISE EXCEPTION '{name}' USING ERRCODE = '23514'; "
        "END IF; RETURN CASE WHEN TG_OP = 'DELETE' THEN OLD ELSE NEW END; END; $$"
    )
    editor.execute(f"DROP TRIGGER IF EXISTS {name} ON {table}")
    editor.execute(
        f"CREATE TRIGGER {name} BEFORE {operation} ON {table} "
        f"FOR EACH ROW EXECUTE FUNCTION {fn}()"
    )


def _ne(pg, prefix="NEW", old="OLD", col="x"):
    return f"{prefix}.{col} IS DISTINCT FROM {old}.{col}" if pg else f"{prefix}.{col} IS NOT {old}.{col}"


def _neq(pg, col):
    return f"NEW.{col} IS DISTINCT FROM OLD.{col}" if pg else f"NEW.{col} IS NOT OLD.{col}"


def _condition(pg, kind):
    if kind == "true":
        return "TRUE" if pg else "1"
    if kind == "skin_created":
        return _neq(pg, "created_at")
    if kind == "skin_completed":
        cols = (
            "result", "drug_code", "patient_id", "plan_id", "order_id", "completed_at",
            "valid_until", "created_at", "test_type", "executed_at",
        )
        changed = " OR ".join(_neq(pg, col) for col in cols)
        return (
            f"(OLD.status = 'COMPLETED' AND ({changed} OR NEW.status NOT IN ('COMPLETED','EXPIRED')))"
        )
    if kind == "skin_delete":
        return "OLD.status IN ('COMPLETED','EXPIRED')"
    if kind == "skin_owner":
        return (
            "NOT EXISTS (SELECT 1 FROM orders_med_clinicalorder o "
            "JOIN orders_med_orderexecutionplan p ON p.order_id = o.id "
            "WHERE o.id = NEW.order_id AND p.id = NEW.plan_id "
            "AND o.drug_code = NEW.drug_code AND o.encounter_id = NEW.encounter_id "
            "AND o.patient_id = NEW.patient_id)"
        )
    if kind == "skin_two_sigs":
        return (
            "NEW.status = 'COMPLETED' AND (SELECT COUNT(DISTINCT s.signer_id) "
            "FROM orders_med_skintestsignature s WHERE s.skin_test_id = NEW.id) < 2"
        )
    if kind == "approval_terminal":
        return "OLD.status IN ('CONSUMED','EXPIRED','REVOKED')"
    if kind == "approval_transition":
        return (
            "(OLD.status = 'ISSUED' AND NEW.status NOT IN ('ISSUED','CONSUMED','EXPIRED','REVOKED'))"
        )
    if kind == "approval_binding":
        cols = (
            "approver_id", "requester_id", "order_id", "plan_id", "patient_id", "encounter_id",
            "override_type", "dose", "drug_code", "action_hash", "token_hash", "approval_no",
            "issued_at", "expires_at", "session_hash", "auth_nonce", "reason_code",
        )
        return " OR ".join(_neq(pg, col) for col in cols)
    if kind == "batch_conservation":
        return "NEW.on_hand < NEW.reserved OR NEW.reserved < 0 OR NEW.on_hand < 0"
    if kind == "return_cumulative":
        return (
            "NEW.status NOT IN ('CANCELLED','REJECTED') AND ("
            "COALESCE((SELECT SUM(CASE WHEN r.status = 'REQUESTED' THEN r.requested_qty "
            "ELSE COALESCE(r.received_qty, 0) END) FROM orders_med_dispensereturn r "
            "WHERE r.dispense_line_id = NEW.dispense_line_id AND r.id <> NEW.id "
            "AND r.status NOT IN ('CANCELLED','REJECTED')), 0) + "
            "CASE WHEN NEW.status = 'REQUESTED' THEN NEW.requested_qty "
            "ELSE COALESCE(NEW.received_qty, 0) END) > "
            "COALESCE((SELECT l.qty FROM orders_med_pharmacydispenseline l "
            "WHERE l.id = NEW.dispense_line_id), 0)"
        )
    if kind == "return_binding":
        return (
            "NOT EXISTS (SELECT 1 FROM orders_med_pharmacydispenseline l "
            "WHERE l.id = NEW.dispense_line_id AND l.batch_id = NEW.batch_id "
            "AND l.warehouse_id = NEW.warehouse_id AND l.drug_code = NEW.drug_code "
            "AND l.dispense_id = NEW.dispense_id)"
        )
    if kind == "return_immutable_binding":
        return (
            "NEW.dispense_line_id IS DISTINCT FROM OLD.dispense_line_id "
            "OR NEW.dispense_id IS DISTINCT FROM OLD.dispense_id "
            "OR NEW.batch_id IS DISTINCT FROM OLD.batch_id "
            "OR NEW.warehouse_id IS DISTINCT FROM OLD.warehouse_id "
            "OR NEW.drug_code IS DISTINCT FROM OLD.drug_code "
        ).replace("IS DISTINCT FROM", "IS DISTINCT FROM" if pg else "IS NOT")
    if kind == "recall_core":
        cols = ("recall_no", "drug_code", "batch_id", "recall_level", "reason_code",
                "issued_at", "coverage_total")
        changed = " OR ".join(_neq(pg, col) for col in cols)
        return f"OLD.status <> 'DRAFT' AND ({changed})"
    if kind == "recall_terminal":
        return "OLD.status IN ('CLOSED','CANCELLED') AND NEW.status <> OLD.status"
    if kind == "order_core":
        cols = ("drug_code", "dose", "dose_unit", "route", "freq_code", "encounter_id",
                "patient_id", "order_no", "created_by")
        changed = " OR ".join(_neq(pg, col) for col in cols)
        return f"OLD.status <> 'DRAFT' AND ({changed})"
    if kind == "mar_text_nonempty":
        return (
            "length(trim(COALESCE(NEW.patient_no, ''))) = 0 "
            "OR length(trim(COALESCE(NEW.batch_no, ''))) = 0 "
            "OR length(trim(COALESCE(NEW.route, ''))) = 0"
        )
    return "1" if not pg else "TRUE"


def _install(editor, pg):
    imm_u = "UPDATE" if not pg else "UPDATE OR DELETE"
    for table in IMMUTABLE_TABLES:
        name = f"om_immut_{table.removeprefix('orders_med_')}"
        cond = _condition(pg, "true")
        if pg:
            _pg(editor, name, table, "UPDATE OR DELETE", cond)
        else:
            _sqlite(editor, name + "_u", "BEFORE", "UPDATE", table, cond)
            _sqlite(editor, name + "_d", "BEFORE", "DELETE", table, cond)
    specs = (
        ("skin_created", "orders_med_skintestrecord", "BEFORE", "UPDATE", "UPDATE"),
        ("skin_completed", "orders_med_skintestrecord", "BEFORE", "UPDATE", "UPDATE"),
        ("skin_delete", "orders_med_skintestrecord", "BEFORE", "DELETE", "DELETE"),
        ("skin_owner", "orders_med_skintestrecord", "BEFORE", "INSERT OR UPDATE", "INSERT OR UPDATE"),
        ("skin_two_sigs", "orders_med_skintestrecord", "BEFORE", "INSERT OR UPDATE", "INSERT OR UPDATE"),
        ("approval_terminal", "orders_med_clinicaloverrideapproval", "BEFORE", "UPDATE", "UPDATE"),
        ("approval_delete", "orders_med_clinicaloverrideapproval", "BEFORE", "DELETE", "DELETE"),
        ("approval_transition", "orders_med_clinicaloverrideapproval", "BEFORE", "UPDATE", "UPDATE"),
        ("approval_binding", "orders_med_clinicaloverrideapproval", "BEFORE", "UPDATE", "UPDATE"),
        ("batch_conservation_i", "orders_med_druginventorybatch", "BEFORE", "INSERT", "INSERT"),
        ("batch_conservation_u", "orders_med_druginventorybatch", "BEFORE", "UPDATE", "UPDATE"),
        ("return_cumulative_i", "orders_med_dispensereturn", "BEFORE", "INSERT", "INSERT"),
        ("return_cumulative_u", "orders_med_dispensereturn", "BEFORE", "UPDATE", "UPDATE"),
        ("return_binding_i", "orders_med_dispensereturn", "BEFORE", "INSERT", "INSERT"),
        ("return_binding_u", "orders_med_dispensereturn", "BEFORE", "UPDATE", "UPDATE"),
        ("recall_core_u", "orders_med_drugrecallorder", "BEFORE", "UPDATE", "UPDATE"),
        ("recall_delete", "orders_med_drugrecallorder", "BEFORE", "DELETE", "DELETE"),
        ("recall_terminal_u", "orders_med_drugrecallorder", "BEFORE", "UPDATE", "UPDATE"),
        ("order_core_u", "orders_med_clinicalorder", "BEFORE", "UPDATE", "UPDATE"),
        ("mar_text_nonempty_i", "orders_med_medicationadministration", "BEFORE", "INSERT", "INSERT"),
        ("mar_text_nonempty_u", "orders_med_medicationadministration", "BEFORE", "UPDATE", "UPDATE"),
    )
    for name, table, timing, sqlite_op, pg_op in specs:
        trigger = f"om_{name}"
        kind = name.removesuffix("_i").removesuffix("_u")
        if kind == "approval_delete":
            cond = "1" if not pg else "TRUE"
        elif kind == "recall_delete":
            cond = "OLD.status IS NOT NULL" if not pg else "TRUE"
        else:
            cond = _condition(pg, kind)
        if pg:
            _pg(editor, trigger, table, pg_op, cond)
        else:
            ops = [item.strip() for item in sqlite_op.split(" OR ")]
            for op in ops:
                suffix = ""
                if len(ops) > 1:
                    suffix = "_ins" if op == "INSERT" else "_upd"
                _sqlite(editor, trigger + suffix, timing, op, table, cond)


def _pg_restrict_fks(editor):
    prefix = "orders_med_"
    with editor.connection.cursor() as cursor:
        cursor.execute(
            "SELECT c.conname, t.relname, pg_get_constraintdef(c.oid) FROM pg_constraint c "
            "JOIN pg_class t ON t.oid = c.conrelid JOIN pg_namespace n ON n.oid = t.relnamespace "
            "WHERE c.contype = 'f' AND n.nspname = current_schema() AND left(t.relname, %s) = %s",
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
            f"ADD CONSTRAINT {quote(name)} " + definition
        )


def install(apps, editor):
    if editor.connection.vendor == "postgresql":
        _install(editor, True)
        _pg_restrict_fks(editor)
    else:
        _install(editor, False)


def uninstall(apps, editor):
    with editor.connection.cursor() as cursor:
        if editor.connection.vendor == "sqlite":
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'om_%'"
            )
            for (name,) in cursor.fetchall():
                editor.execute(f'DROP TRIGGER IF EXISTS "{name}"')
            return
        cursor.execute(
            "SELECT t.tgname, c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE NOT t.tgisinternal "
            "AND n.nspname = current_schema() AND t.tgname LIKE 'om_%'"
        )
        rows = list(cursor.fetchall())
        for trigger_name, target in rows:
            editor.execute(f'DROP TRIGGER IF EXISTS "{trigger_name}" ON "{target}"')
        functions = {f"{name}_fn" for name, _target in rows}
        for table in IMMUTABLE_TABLES:
            functions.add(f"om_immut_{table.removeprefix('orders_med_')}_fn")
        for fn in sorted(functions):
            editor.execute(f'DROP FUNCTION IF EXISTS "{fn}"()')


class Migration(migrations.Migration):
    dependencies = [("orders_med", "0001_initial")]
    operations = [migrations.RunPython(install, uninstall)]
