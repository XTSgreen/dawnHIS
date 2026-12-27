"""模块 07 双引擎（SQLite + PostgreSQL 17）不可变与资金安全触发器。"""

from __future__ import annotations

from django.db import migrations


IMMUTABLE_TABLES = (
    ("billing_depositledger", "deposit_ledger"),
    ("billing_dailyclosesnapshot", "daily_close"),
    ("billing_lateaccountingadjustment", "late_adjustment"),
    ("billing_shiftclosesnapshot", "shift_close"),
    ("billing_encounterfinancialstatehistory", "fin_history"),
    ("billing_executionevidencecheck", "exec_evidence"),
)

IMMUTABLE_REASON = "immutable_table_mutation_forbidden"
BREAKDOWN_REASON = "breakdown_sum_mismatch"
LOCAL_REF_REASON = "local_voucher_forbidden"

SQLITE_TRIGGER_NAMES = (
    "billing_ins_terminal_update", "billing_ins_terminal_delete",
    "billing_ins_sum_insert", "billing_ins_sum_update",
    "billing_refund_success_update", "billing_refund_success_delete",
    "billing_refund_failed_update", "billing_refund_local_insert",
    "billing_refund_local_update",
    "billing_shift_closed_update", "billing_shift_closed_delete",
    "billing_charge_posted_update", "billing_charge_posted_delete",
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
        for _table, short in IMMUTABLE_TABLES:
            schema_editor.execute(f"DROP TRIGGER IF EXISTS billing_{short}_no_update;")
            schema_editor.execute(f"DROP TRIGGER IF EXISTS billing_{short}_no_delete;")
    elif vendor in {"postgresql", "postgres"}:
        for table, _short in IMMUTABLE_TABLES:
            schema_editor.execute(
                f"DROP TRIGGER IF EXISTS billing_immutable ON {table};"
            )
        for table in (
            "billing_insurancesettlement", "billing_refundtransaction",
            "billing_cashiershift", "billing_chargeitem",
        ):
            schema_editor.execute(f"DROP TRIGGER IF EXISTS billing_guard ON {table};")
        for fn in (
            "billing_reject_mutation", "billing_ins_guard", "billing_refund_guard",
            "billing_shift_guard", "billing_charge_guard",
        ):
            schema_editor.execute(f"DROP FUNCTION IF EXISTS {fn}();")


def _install_sqlite(schema_editor) -> None:
    for table, short in IMMUTABLE_TABLES:
        schema_editor.execute(
            f"CREATE TRIGGER IF NOT EXISTS billing_{short}_no_update "
            f"BEFORE UPDATE ON {table} "
            f"BEGIN SELECT RAISE(ABORT, '{IMMUTABLE_REASON}'); END;"
        )
        schema_editor.execute(
            f"CREATE TRIGGER IF NOT EXISTS billing_{short}_no_delete "
            f"BEFORE DELETE ON {table} "
            f"BEGIN SELECT RAISE(ABORT, '{IMMUTABLE_REASON}'); END;"
        )

    schema_editor.execute(
        "CREATE TRIGGER IF NOT EXISTS billing_ins_terminal_update "
        "BEFORE UPDATE ON billing_insurancesettlement "
        "WHEN OLD.status = 'RECONCILED' "
        f"BEGIN SELECT RAISE(ABORT, '{IMMUTABLE_REASON}'); END;"
    )
    schema_editor.execute(
        "CREATE TRIGGER IF NOT EXISTS billing_ins_terminal_delete "
        "BEFORE DELETE ON billing_insurancesettlement "
        "WHEN OLD.status = 'RECONCILED' "
        f"BEGIN SELECT RAISE(ABORT, '{IMMUTABLE_REASON}'); END;"
    )
    schema_editor.execute(
        "CREATE TRIGGER IF NOT EXISTS billing_ins_sum_insert "
        "BEFORE INSERT ON billing_insurancesettlement "
        "WHEN ABS((NEW.fund_pay + NEW.personal_account_pay + NEW.self_pay "
        "+ NEW.other_pay) - NEW.total_amount) > 0.00001 "
        f"BEGIN SELECT RAISE(ABORT, '{BREAKDOWN_REASON}'); END;"
    )
    schema_editor.execute(
        "CREATE TRIGGER IF NOT EXISTS billing_ins_sum_update "
        "BEFORE UPDATE ON billing_insurancesettlement "
        "WHEN ABS((NEW.fund_pay + NEW.personal_account_pay + NEW.self_pay "
        "+ NEW.other_pay) - NEW.total_amount) > 0.00001 "
        f"BEGIN SELECT RAISE(ABORT, '{BREAKDOWN_REASON}'); END;"
    )

    schema_editor.execute(
        "CREATE TRIGGER IF NOT EXISTS billing_refund_success_update "
        "BEFORE UPDATE ON billing_refundtransaction "
        "WHEN OLD.status = 'SUCCESS' AND ("
        "NEW.amount IS NOT OLD.amount OR NEW.status IS NOT OLD.status "
        "OR NEW.refund_idempotency_key IS NOT OLD.refund_idempotency_key "
        "OR NEW.refund_request_no IS NOT OLD.refund_request_no "
        "OR NEW.breakdown IS NOT OLD.breakdown "
        "OR NEW.original_txn_no IS NOT OLD.original_txn_no "
        "OR NEW.charge_item_id IS NOT OLD.charge_item_id "
        "OR NEW.settlement_id IS NOT OLD.settlement_id) "
        f"BEGIN SELECT RAISE(ABORT, '{IMMUTABLE_REASON}'); END;"
    )
    schema_editor.execute(
        "CREATE TRIGGER IF NOT EXISTS billing_refund_success_delete "
        "BEFORE DELETE ON billing_refundtransaction "
        "WHEN OLD.status = 'SUCCESS' "
        f"BEGIN SELECT RAISE(ABORT, '{IMMUTABLE_REASON}'); END;"
    )
    schema_editor.execute(
        "CREATE TRIGGER IF NOT EXISTS billing_refund_failed_update "
        "BEFORE UPDATE ON billing_refundtransaction "
        "WHEN OLD.status = 'FAILED' AND NEW.status = 'SUCCESS' "
        f"BEGIN SELECT RAISE(ABORT, '{IMMUTABLE_REASON}'); END;"
    )
    schema_editor.execute(
        "CREATE TRIGGER IF NOT EXISTS billing_refund_local_insert "
        "BEFORE INSERT ON billing_refundtransaction "
        "WHEN NEW.provider_voucher_kind = 'LOCAL-REF' "
        "OR (NEW.channel_refund_no IS NOT NULL "
        "AND UPPER(NEW.channel_refund_no) LIKE 'LOCAL-REF%') "
        f"BEGIN SELECT RAISE(ABORT, '{LOCAL_REF_REASON}'); END;"
    )
    schema_editor.execute(
        "CREATE TRIGGER IF NOT EXISTS billing_refund_local_update "
        "BEFORE UPDATE ON billing_refundtransaction "
        "WHEN NEW.provider_voucher_kind = 'LOCAL-REF' "
        "OR (NEW.channel_refund_no IS NOT NULL "
        "AND UPPER(NEW.channel_refund_no) LIKE 'LOCAL-REF%') "
        f"BEGIN SELECT RAISE(ABORT, '{LOCAL_REF_REASON}'); END;"
    )

    schema_editor.execute(
        "CREATE TRIGGER IF NOT EXISTS billing_shift_closed_update "
        "BEFORE UPDATE ON billing_cashiershift "
        "WHEN OLD.status IN ('CLOSED','RECONCILED') AND ("
        "NEW.status NOT IN ('CLOSED','RECONCILED') "
        "OR (OLD.status = 'RECONCILED' AND NEW.status <> 'RECONCILED') "
        "OR NEW.opening_float IS NOT OLD.opening_float "
        "OR NEW.counted_cash IS NOT OLD.counted_cash "
        "OR NEW.variance_amount IS NOT OLD.variance_amount "
        "OR NEW.channel_totals IS NOT OLD.channel_totals "
        "OR NEW.totals IS NOT OLD.totals "
        "OR NEW.checksum IS NOT OLD.checksum "
        "OR NEW.closed_at IS NOT OLD.closed_at "
        "OR NEW.opened_at IS NOT OLD.opened_at "
        "OR NEW.cashier_id IS NOT OLD.cashier_id) "
        f"BEGIN SELECT RAISE(ABORT, '{IMMUTABLE_REASON}'); END;"
    )
    schema_editor.execute(
        "CREATE TRIGGER IF NOT EXISTS billing_shift_closed_delete "
        "BEFORE DELETE ON billing_cashiershift "
        "WHEN OLD.status IN ('CLOSED','RECONCILED') "
        f"BEGIN SELECT RAISE(ABORT, '{IMMUTABLE_REASON}'); END;"
    )

    schema_editor.execute(
        "CREATE TRIGGER IF NOT EXISTS billing_charge_posted_update "
        "BEFORE UPDATE ON billing_chargeitem "
        "WHEN OLD.status IN ('POSTED','INVOICED','SETTLED') AND ("
        "NEW.encounter_id IS NOT OLD.encounter_id "
        "OR NEW.source_type IS NOT OLD.source_type "
        "OR NEW.source_id IS NOT OLD.source_id "
        "OR NEW.charge_kind IS NOT OLD.charge_kind "
        "OR NEW.catalog_code IS NOT OLD.catalog_code "
        "OR NEW.qty IS NOT OLD.qty "
        "OR NEW.unit_price IS NOT OLD.unit_price "
        "OR NEW.amount IS NOT OLD.amount) "
        f"BEGIN SELECT RAISE(ABORT, '{IMMUTABLE_REASON}'); END;"
    )
    schema_editor.execute(
        "CREATE TRIGGER IF NOT EXISTS billing_charge_posted_delete "
        "BEFORE DELETE ON billing_chargeitem "
        "WHEN OLD.status IN ('POSTED','INVOICED','SETTLED') "
        f"BEGIN SELECT RAISE(ABORT, '{IMMUTABLE_REASON}'); END;"
    )


def _install_postgres(schema_editor) -> None:
    schema_editor.execute(
        "CREATE OR REPLACE FUNCTION billing_reject_mutation() "
        "RETURNS trigger LANGUAGE plpgsql AS $$ "
        f"BEGIN RAISE EXCEPTION '{IMMUTABLE_REASON}'; END; $$;"
    )
    schema_editor.execute(
        "CREATE OR REPLACE FUNCTION billing_ins_guard() "
        "RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
        "IF TG_OP = 'DELETE' THEN "
        "IF OLD.status = 'RECONCILED' THEN "
        f"RAISE EXCEPTION '{IMMUTABLE_REASON}'; END IF; RETURN OLD; END IF; "
        "IF TG_OP = 'UPDATE' THEN "
        "IF OLD.status = 'RECONCILED' THEN "
        f"RAISE EXCEPTION '{IMMUTABLE_REASON}'; END IF; "
        "END IF; "
        "IF ABS((NEW.fund_pay + NEW.personal_account_pay + NEW.self_pay "
        "+ NEW.other_pay) - NEW.total_amount) > 0.00001 THEN "
        f"RAISE EXCEPTION '{BREAKDOWN_REASON}'; END IF; "
        "RETURN NEW; END; $$;"
    )
    schema_editor.execute(
        "CREATE OR REPLACE FUNCTION billing_refund_guard() "
        "RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
        "IF TG_OP = 'DELETE' THEN "
        "IF OLD.status = 'SUCCESS' THEN "
        f"RAISE EXCEPTION '{IMMUTABLE_REASON}'; END IF; RETURN OLD; END IF; "
        "IF NEW.provider_voucher_kind = 'LOCAL-REF' OR "
        "(NEW.channel_refund_no IS NOT NULL AND "
        "UPPER(NEW.channel_refund_no) LIKE 'LOCAL-REF%%') THEN "
        f"RAISE EXCEPTION '{LOCAL_REF_REASON}'; END IF; "
        "IF TG_OP = 'UPDATE' THEN "
        "IF OLD.status = 'SUCCESS' AND ("
        "NEW.amount IS DISTINCT FROM OLD.amount "
        "OR NEW.status IS DISTINCT FROM OLD.status "
        "OR NEW.refund_idempotency_key IS DISTINCT FROM OLD.refund_idempotency_key "
        "OR NEW.refund_request_no IS DISTINCT FROM OLD.refund_request_no "
        "OR NEW.breakdown IS DISTINCT FROM OLD.breakdown "
        "OR NEW.original_txn_no IS DISTINCT FROM OLD.original_txn_no "
        "OR NEW.charge_item_id IS DISTINCT FROM OLD.charge_item_id "
        "OR NEW.settlement_id IS DISTINCT FROM OLD.settlement_id) THEN "
        f"RAISE EXCEPTION '{IMMUTABLE_REASON}'; END IF; "
        "IF OLD.status = 'FAILED' AND NEW.status = 'SUCCESS' THEN "
        f"RAISE EXCEPTION '{IMMUTABLE_REASON}'; END IF; "
        "END IF; RETURN NEW; END; $$;"
    )
    schema_editor.execute(
        "CREATE OR REPLACE FUNCTION billing_shift_guard() "
        "RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
        "IF TG_OP = 'DELETE' THEN "
        "IF OLD.status IN ('CLOSED','RECONCILED') THEN "
        f"RAISE EXCEPTION '{IMMUTABLE_REASON}'; END IF; RETURN OLD; END IF; "
        "IF TG_OP = 'UPDATE' THEN "
        "IF OLD.status IN ('CLOSED','RECONCILED') AND ("
        "NEW.status NOT IN ('CLOSED','RECONCILED') "
        "OR (OLD.status = 'RECONCILED' AND NEW.status <> 'RECONCILED') "
        "OR NEW.opening_float IS DISTINCT FROM OLD.opening_float "
        "OR NEW.counted_cash IS DISTINCT FROM OLD.counted_cash "
        "OR NEW.variance_amount IS DISTINCT FROM OLD.variance_amount "
        "OR NEW.channel_totals IS DISTINCT FROM OLD.channel_totals "
        "OR NEW.totals IS DISTINCT FROM OLD.totals "
        "OR NEW.checksum IS DISTINCT FROM OLD.checksum "
        "OR NEW.closed_at IS DISTINCT FROM OLD.closed_at "
        "OR NEW.opened_at IS DISTINCT FROM OLD.opened_at "
        "OR NEW.cashier_id IS DISTINCT FROM OLD.cashier_id) THEN "
        f"RAISE EXCEPTION '{IMMUTABLE_REASON}'; END IF; "
        "END IF; RETURN NEW; END; $$;"
    )
    schema_editor.execute(
        "CREATE OR REPLACE FUNCTION billing_charge_guard() "
        "RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
        "IF TG_OP = 'DELETE' THEN "
        "IF OLD.status IN ('POSTED','INVOICED','SETTLED') THEN "
        f"RAISE EXCEPTION '{IMMUTABLE_REASON}'; END IF; RETURN OLD; END IF; "
        "IF TG_OP = 'UPDATE' THEN "
        "IF OLD.status IN ('POSTED','INVOICED','SETTLED') AND ("
        "NEW.encounter_id IS DISTINCT FROM OLD.encounter_id "
        "OR NEW.source_type IS DISTINCT FROM OLD.source_type "
        "OR NEW.source_id IS DISTINCT FROM OLD.source_id "
        "OR NEW.charge_kind IS DISTINCT FROM OLD.charge_kind "
        "OR NEW.catalog_code IS DISTINCT FROM OLD.catalog_code "
        "OR NEW.qty IS DISTINCT FROM OLD.qty "
        "OR NEW.unit_price IS DISTINCT FROM OLD.unit_price "
        "OR NEW.amount IS DISTINCT FROM OLD.amount) THEN "
        f"RAISE EXCEPTION '{IMMUTABLE_REASON}'; END IF; "
        "END IF; RETURN NEW; END; $$;"
    )
    for table, _short in IMMUTABLE_TABLES:
        schema_editor.execute(f"DROP TRIGGER IF EXISTS billing_immutable ON {table};")
        schema_editor.execute(
            f"CREATE TRIGGER billing_immutable BEFORE UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION billing_reject_mutation();"
        )
    for table, fn in (
        ("billing_insurancesettlement", "billing_ins_guard"),
        ("billing_refundtransaction", "billing_refund_guard"),
        ("billing_cashiershift", "billing_shift_guard"),
        ("billing_chargeitem", "billing_charge_guard"),
    ):
        schema_editor.execute(f"DROP TRIGGER IF EXISTS billing_guard ON {table};")
        schema_editor.execute(
            f"CREATE TRIGGER billing_guard BEFORE INSERT OR UPDATE OR DELETE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION {fn}();"
        )


class Migration(migrations.Migration):
    dependencies = [
        ("billing", "0001_initial"),
    ]
    operations = [
        migrations.RunPython(_install_triggers, _remove_triggers),
    ]
