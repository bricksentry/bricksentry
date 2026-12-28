"""0.1.39: a write is approved only while every table it reads is as it was at the preview."""

import logging
import time

import pytest

from bricksentry import Config, ledger, sources
from bricksentry import hook as H

MCP_SQL = "mcp__databricks__execute_sql"
T = "main.sales.orders"


class Catalog:
    """A fake catalog: tables with an id and a version, views and SQL functions."""

    name = "databricks"

    def __init__(self):
        self.tables = {"main.sales.payments": ("id-p", 3), "main.sales.refunds": ("id-r", 8),
                       "main.ref.fx": ("id-fx", 1), T: ("id-o", 12)}
        self.views = {}
        self.funcs = {}
        self.fail = False

    def _key(self, name):
        n = ledger.norm_table(name)
        for k in list(self.tables) + list(self.views) + list(self.funcs):
            if k == n or k.endswith("." + n):
                return k
        return n

    def table_state(self, t):
        if self.fail:
            raise RuntimeError("warehouse asleep")
        k = self._key(t)
        if k not in self.tables:
            return None
        tid, v = self.tables[k]
        return {"id": tid, "version": v}

    def table_exists(self, t):
        k = self._key(t)
        return k in self.tables or k in self.views

    def current_version(self, t):
        s = self.table_state(t)
        return s and s["version"]

    def view_definitions(self, names):
        if self.fail:
            raise RuntimeError("catalog unavailable")
        out = {}
        for n in names:
            k = self._key(n)
            if k in self.views:
                cat, schema, _ = k.split(".")
                out[n] = (self.views[k], cat, schema)
        return out

    def function_bodies(self, names):
        out = []
        for n in names:
            k = self._key(n)
            if k in self.funcs:
                cat, schema, _ = k.split(".")
                out.append((k, self.funcs[k], "SQL", cat, schema))
        return out

    def identity(self):
        return None


def snap(cat, sql, target=T):
    return sources.snapshot(cat, sql, target, "databricks")


def check(cat, recorded):
    def call(fn):
        try:
            return True, fn()
        except Exception:
            return False, None
    return sources.check(lambda: cat, recorded, call)


# ---- which tables a write reads ------------------------------------------------------------


@pytest.mark.parametrize("sql,expected", [
    ("MERGE INTO main.sales.orders t USING main.sales.payments s ON t.id = s.id "
     "WHEN MATCHED THEN UPDATE SET t.paid = s.amount", {"main.sales.payments"}),
    ("UPDATE main.sales.orders SET status = 'refunded' WHERE id IN (SELECT order_id FROM main.sales.refunds)",
     {"main.sales.refunds"}),
    ("UPDATE main.sales.orders o SET amount = (SELECT rate FROM main.ref.fx f WHERE f.ccy = o.ccy) * amount",
     {"main.ref.fx"}),
    ("INSERT INTO main.sales.orders WITH r AS (SELECT * FROM main.sales.refunds) "
     "SELECT p.* FROM main.sales.payments p JOIN r ON p.id = r.id", {"main.sales.payments", "main.sales.refunds"}),
    ("MERGE INTO main.sales.orders t USING (SELECT p.id, p.amount * f.rate AS amount FROM main.sales.payments p "
     "JOIN main.ref.fx f ON p.ccy = f.ccy) s ON t.id = s.id WHEN MATCHED THEN UPDATE SET t.amount = s.amount",
     {"main.sales.payments", "main.ref.fx"}),
    ("DELETE FROM main.sales.orders WHERE id IN (SELECT id FROM main.sales.orders WHERE amount < 0)", set()),
])
def test_every_source_is_found(sql, expected):
    s = snap(Catalog(), sql)
    assert s["complete"] and set(s["objects"]) == expected
    assert all(r["kind"] == "table" and r["version"] is not None for r in s["objects"].values())


def test_sources_through_views_are_followed():
    cat = Catalog()
    cat.views["main.sales.v_paid"] = "SELECT id, amount FROM payments WHERE status = 'paid'"  # resolves in main.sales
    cat.views["main.sales.v_top"] = "SELECT * FROM main.sales.v_paid WHERE amount > 100"
    s = snap(cat, "MERGE INTO main.sales.orders t USING main.sales.v_top s ON t.id = s.id "
                  "WHEN MATCHED THEN UPDATE SET t.amount = s.amount")
    assert s["complete"]
    assert s["objects"]["main.sales.v_top"]["kind"] == "view"
    assert s["objects"]["main.sales.v_paid"]["kind"] == "view"
    assert s["objects"]["main.sales.payments"] == {"kind": "table", "id": "id-p", "version": 3}


def test_sources_through_sql_functions_are_followed():
    cat = Catalog()
    cat.funcs["main.ref.rate_for"] = "SELECT max(rate) FROM main.ref.fx WHERE ccy = c"
    s = snap(cat, "UPDATE main.sales.orders SET amount = amount * main.ref.rate_for(ccy)")
    assert s["objects"]["main.ref.rate_for"]["kind"] == "function"
    assert s["objects"]["main.ref.fx"]["version"] == 1


@pytest.mark.parametrize("sql", [
    "INSERT INTO main.sales.orders SELECT * FROM read_files('/Volumes/x/y')",
    "MERGE INTO main.sales.orders t USING delta.`/mnt/raw/pay` s ON t.id = s.id WHEN MATCHED THEN DELETE",
    "MERGE INTO main.sales.orders t USING IDENTIFIER('main.sales.' || :src) s ON t.id = s.id WHEN MATCHED THEN DELETE",
])
def test_sources_that_cant_be_pinned_make_the_snapshot_incomplete(sql):
    s = snap(Catalog(), sql)
    assert not s["complete"] and s["reason"].startswith("it reads a ")
    kind, reason = check(Catalog(), s)
    assert kind == "ask" and "couldn't pin every table" in reason and "agent" not in reason


def test_a_catalog_error_makes_the_snapshot_incomplete():
    cat = Catalog()
    cat.fail = True
    s = snap(cat, "MERGE INTO main.sales.orders t USING main.sales.payments s ON t.id = s.id WHEN MATCHED THEN DELETE")
    assert not s["complete"]


def test_a_source_whose_state_cant_be_read_is_marked():
    cat = Catalog()
    del cat.tables["main.sales.payments"]  # e.g. not a Delta table, or no permission to read its history
    s = snap(cat, "MERGE INTO main.sales.orders t USING main.sales.payments s ON t.id = s.id WHEN MATCHED THEN DELETE")
    assert s["objects"]["main.sales.payments"]["unreadable"]
    kind, reason = check(Catalog(), s)
    assert kind == "ask" and "main.sales.payments" in reason


# ---- checking them again before the write --------------------------------------------------

MERGE = ("MERGE INTO main.sales.orders t USING main.sales.payments s ON t.id = s.id "
         "WHEN MATCHED AND s.id IN (SELECT id FROM main.sales.refunds) THEN UPDATE SET t.paid = s.amount")


def test_unchanged_sources_pass():
    cat = Catalog()
    assert check(cat, snap(cat, MERGE)) is None
    cat.tables[T] = ("id-o", 13)  # the target is checked separately, by base_version
    assert check(cat, snap(Catalog(), MERGE)) is None


def test_a_changed_source_is_denied():
    cat = Catalog()
    s = snap(cat, MERGE)
    cat.tables["main.sales.refunds"] = ("id-r", 9)
    kind, reason = check(cat, s)
    assert kind == "deny" and "main.sales.refunds" in reason and "8 -> 9" in reason


def test_a_recreated_source_is_denied_even_at_the_same_version():
    cat = Catalog()
    s = snap(cat, MERGE)
    cat.tables["main.sales.payments"] = ("id-new", 3)
    kind, reason = check(cat, s)
    assert kind == "deny" and "recreated" in reason


def test_a_dropped_source_is_denied():
    cat = Catalog()
    s = snap(cat, MERGE)
    del cat.tables["main.sales.payments"]
    kind, reason = check(cat, s)
    assert kind == "deny" and "can't be found" in reason


def test_a_source_that_cant_be_checked_now_asks():
    cat = Catalog()
    s = snap(cat, MERGE)
    cat.fail = True
    assert check(cat, s)[0] == "ask"


def test_view_changes_are_denied():
    cat = Catalog()
    cat.views["main.sales.v_paid"] = "SELECT id, amount FROM main.sales.payments WHERE status = 'paid'"
    sql = ("MERGE INTO main.sales.orders t USING main.sales.v_paid s ON t.id = s.id "
           "WHEN MATCHED THEN UPDATE SET t.amount = s.amount")
    s = snap(cat, sql)
    assert check(cat, s) is None
    cat.tables["main.sales.payments"] = ("id-p", 4)  # a table under the view
    assert check(cat, s)[0] == "deny"
    cat.tables["main.sales.payments"] = ("id-p", 3)
    cat.views["main.sales.v_paid"] = "SELECT id, amount FROM main.sales.payments"  # redefined
    kind, reason = check(cat, s)
    assert kind == "deny" and "definition of view" in reason
    del cat.views["main.sales.v_paid"]
    assert check(cat, s)[0] == "deny"
    cat.tables["main.sales.v_paid"] = ("id-v", 0)  # replaced by a table of the same name
    kind, reason = check(cat, s)
    assert kind == "deny" and "isn't one now" in reason


def test_function_changes_are_denied():
    cat = Catalog()
    cat.funcs["main.ref.rate_for"] = "SELECT max(rate) FROM main.ref.fx WHERE ccy = c"
    s = snap(cat, "UPDATE main.sales.orders SET amount = amount * main.ref.rate_for(ccy)")
    assert check(cat, s) is None
    cat.funcs["main.ref.rate_for"] = "SELECT min(rate) FROM main.ref.fx WHERE ccy = c"
    assert check(cat, s)[0] == "deny"


# ---- the hook ------------------------------------------------------------------------------


@pytest.fixture
def dbx():
    return Config.from_dict({"sandbox_schema": "main.sandbox", "tables": {T: {"keys": ["id"]}}})


def add(sql, sources_rec, base_version=12):
    e = {"ts": time.time(), "fingerprint": ledger.fingerprint(sql, T, "databricks"), "target": T,
         "verdict": "pass", "base_version": base_version, "base_id": "id-o", "id": "a1", "rules": [], "added": 0,
         "removed": 0,
         "changed": 1, "identity": None}
    if sources_rec is not None:
        e["sources"] = sources_rec
    ledger.record(e)


def decide(cfg, cat, sql):
    return H.decide({"tool_name": MCP_SQL, "tool_input": {"statement": sql}, "cwd": "/tmp"},
                    load_config=lambda cwd: cfg, make_backend=lambda c: cat, time_limit_s=10)


def test_hook_approves_unchanged_sources_and_denies_changed_ones(dbx):
    cat = Catalog()
    add(MERGE, snap(cat, MERGE))
    d = decide(dbx, cat, MERGE)
    assert d.kind == "context" and "2 source tables unchanged" in d.reason
    cat.tables["main.sales.payments"] = ("id-p", 4)
    d = decide(dbx, cat, MERGE)
    assert d.kind == "deny" and "main.sales.payments changed since the preview (version 3 -> 4)" in d.reason


def test_hook_denies_previews_from_before_0139(dbx):
    add(MERGE, None)
    d = decide(dbx, Catalog(), MERGE)
    assert d.kind == "deny" and "older than 0.1.39" in d.reason


def test_hook_asks_when_the_preview_couldnt_pin_the_sources(dbx):
    add(MERGE, {"complete": False, "reason": "a source changed while the preview ran", "objects": {}})
    d = decide(dbx, Catalog(), MERGE)
    assert d.kind == "ask" and "changed while the preview ran" in d.reason


def test_source_checks_can_be_turned_off(dbx):
    cfg = Config.from_dict({"sandbox_schema": "main.sandbox", "hook": {"check_sources": False}})
    add(MERGE, None)
    assert decide(cfg, Catalog(), MERGE).kind == "context"


def test_target_drift_is_still_denied(dbx):
    cat = Catalog()
    add(MERGE, snap(cat, MERGE))
    cat.tables[T] = ("id-o", 13)
    d = decide(dbx, cat, MERGE)
    assert d.kind == "deny" and "12 -> 13" in d.reason


# ---- preview_write records the snapshot ----------------------------------------------------


def test_preview_write_records_sources(sentry, backend):
    backend.execute("CREATE TABLE sales.payments AS SELECT order_id, 1.0 AS amount FROM sales.orders LIMIT 3")
    sentry.preview_write("UPDATE sales.orders SET status = 'paid' WHERE order_id IN "
                         "(SELECT order_id FROM sales.payments)", "sales.orders")
    (e,) = ledger.entries()
    rec = e["sources"]
    assert rec["complete"] and set(rec["objects"]) == {"sales.payments"}
    # DuckDB has no table versions, so the source can't be pinned: the hook asks a person
    assert rec["objects"]["sales.payments"]["unreadable"]


def test_a_source_changing_during_the_preview_is_caught(sentry, monkeypatch):
    calls = iter([{"complete": True, "reason": None, "objects": {"s.x": {"kind": "table", "id": None, "version": 1}}},
                  {"complete": True, "reason": None, "objects": {"s.x": {"kind": "table", "id": None, "version": 2}}}])
    monkeypatch.setattr(sentry, "_sources", lambda sql, target: next(calls))
    sentry.preview_write("UPDATE sales.orders SET status = 'x' WHERE order_id < 3", "sales.orders")
    (e,) = ledger.entries()
    assert not e["sources"]["complete"] and "changed while the preview ran" in e["sources"]["reason"]


def test_preview_without_sources_still_passes_the_hook(sentry, config, backend):
    sql = "UPDATE sales.orders SET status = 'x' WHERE order_id < 10"
    out = sentry.preview_write(sql, "sales.orders")
    (e,) = ledger.entries()
    assert e["sources"] == {"complete": True, "reason": None, "objects": {}}
    d = H.decide({"tool_name": MCP_SQL, "tool_input": {"statement": sql}, "cwd": "/tmp"},
                 load_config=lambda cwd: config, make_backend=lambda c: backend)
    assert d.kind == {"pass": "context", "warn": "context", "needs_human": "ask", "block": "deny"}[out["verdict"]]


# ---- the scratch-schema note ----------------------------------------------------------------


def test_in_memory_duckdb_doesnt_announce_a_scratch_schema(caplog):
    from bricksentry.backends.duckdb_backend import DuckDBBackend

    b = DuckDBBackend()
    with caplog.at_level(logging.WARNING, logger="bricksentry"):
        assert b.ensure_schema("scratch") is True
    assert "created scratch schema" not in caplog.text


def test_a_file_database_still_announces_it(tmp_path, caplog):
    from bricksentry.backends.duckdb_backend import DuckDBBackend

    b = DuckDBBackend(str(tmp_path / "x.duckdb"))
    with caplog.at_level(logging.WARNING):
        assert b.ensure_schema("scratch") is True
        assert b.ensure_schema("scratch") is False
    assert caplog.text.count("created scratch schema") == 1


# ---- writes the first word doesn't show (found in the 0.1.39 pre-release run) --------------


@pytest.mark.parametrize("sql", [
    "WITH c AS (SELECT 1 AS id) INSERT INTO main.sales.orders SELECT * FROM c",
    "with c as (select 1 as id)\nmerge into main.sales.orders t using c on t.id = c.id when matched then delete",
    "FROM main.sales.payments INSERT INTO main.sales.orders SELECT *",
    "/* hi */ WITH c AS (SELECT 1) INSERT OVERWRITE TABLE main.sales.orders SELECT * FROM c",
])
def test_a_write_behind_a_cte_or_from_is_denied(dbx, sql):
    d = decide(dbx, Catalog(), sql)
    assert d.kind == "deny" and "main.sales.orders" in d.reason and "Put the write first" in d.reason


def test_a_bracketed_write_asks():
    cfg = Config.from_dict({"sandbox_schema": "main.sandbox"})
    assert decide(cfg, Catalog(), "(INSERT INTO main.sales.orders SELECT 1)").kind == "ask"


def test_a_cte_write_to_the_sandbox_is_left_alone(dbx):
    sql = "WITH c AS (SELECT 1 AS id) INSERT INTO main.sandbox.scratch SELECT * FROM c"
    assert decide(dbx, Catalog(), sql).kind is None


@pytest.mark.parametrize("sql", [
    "WITH c AS (SELECT * FROM main.sales.orders) SELECT * FROM c",
    "WITH c AS (SELECT 'UPDATE' AS action, 'DELETE' AS other) SELECT * FROM c",
    "FROM main.sales.orders SELECT status",
])
def test_reads_with_a_cte_are_left_alone(dbx, sql):
    assert decide(dbx, Catalog(), sql).kind is None


@pytest.mark.parametrize("sql,word", [
    ("EXECUTE IMMEDIATE 'DELETE FROM main.sales.orders'", "EXECUTE IMMEDIATE"),
    ("CALL main.ops.cleanup_orders()", "CALL"),
    ("COPY INTO main.sales.orders FROM '/Volumes/x/y' FILEFORMAT = CSV", "COPY INTO"),
])
def test_writes_that_cant_be_previewed_ask(dbx, sql, word):
    d = decide(dbx, Catalog(), sql)
    assert d.kind == "ask" and word in d.reason


def test_a_cte_write_in_a_shell_command_is_denied(dbx):
    cmd = ("databricks api post /api/2.0/sql/statements --json '{\"statement\": "
           "\"WITH c AS (SELECT 1 AS id) INSERT INTO main.sales.orders SELECT * FROM c\", \"warehouse_id\": \"w\"}'")
    d = H.decide({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": "/tmp"},
                 load_config=lambda cwd: dbx, make_backend=lambda c: Catalog(), time_limit_s=10)
    assert d.kind == "deny" and "Put the write first" in d.reason
