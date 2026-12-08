"""Run the enterprise scenarios (S1-S5, S7) against a Databricks workspace.

A condensed, self-cleaning rerun of the round Genie Code ran on 0.1.38 and 0.1.39 (see
VALIDATION.md), driven through the Python API and the Claude Code hook's decision function.
S6 (the CLI from a signed-in machine) needs a terminal and isn't here.

Usage (a Databricks notebook, or any machine signed in to Databricks):
    pip install "bricksentry[databricks]>=0.1.40"
    export BRICKSENTRY_TEST_WAREHOUSE_ID=<id>   # optional, first warehouse used otherwise
    export BRICKSENTRY_TEST_CATALOG=workspace   # optional
    python enterprise_scenarios.py

Everything happens in one scratch schema that is dropped at the end. The hook reads a ledger
file of its own in a temporary folder, not ~/.bricksentry. Prints no hosts, IDs or emails.
Exit code 0 = every check passed.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

import bricksentry
from bricksentry import Bricksentry, Config
from bricksentry import hook as H

CATALOG = os.environ.get("BRICKSENTRY_TEST_CATALOG", "workspace")
S = f"{CATALOG}.bricksentry_scenarios"
SANDBOX = f"{S}_sandbox"
T = f"{S}.orders"
SRC = f"{S}.updates"
RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""), flush=True)


def pick_warehouse() -> str:
    wh = os.environ.get("BRICKSENTRY_TEST_WAREHOUSE_ID")
    if wh:
        return wh
    from databricks.sdk import WorkspaceClient
    warehouses = list(WorkspaceClient().warehouses.list())
    if not warehouses:
        sys.exit("no SQL warehouses found; set BRICKSENTRY_TEST_WAREHOUSE_ID")
    running = [w for w in warehouses if str(w.state).endswith("RUNNING")]
    return (running or warehouses)[0].id


def config(warehouse: str, **hook) -> Config:
    return Config.from_dict({
        "backend": {"type": "databricks", "warehouse_id": warehouse},
        "sandbox_schema": SANDBOX,
        "tables": {T: {"keys": ["order_id"], "measures": ["amount"]}},
        "policy": {"default": "pass", "rules": [
            {"name": "duplicate-keys", "when": {"duplicate_keys": True}, "then": "block"},
            {"name": "money-moved", "when": {"offsetting_change": "amount"}, "then": "needs_human"},
            {"name": "row-loss", "when": {"removed_pct_gt": 50}, "then": "needs_human"},
        ]},
        "hook": hook,
    })


def reset(be) -> None:
    be.execute(f"CREATE OR REPLACE TABLE {T} (order_id INT, status STRING, amount DECIMAL(12,2), city STRING)")
    be.execute(f"INSERT INTO {T} VALUES (101,'shipped',120.00,'Bengaluru'),(202,'pending',80.00,'Hyderabad'),"
               "(303,'pending',50.00,'Mumbai'),(404,'shipped',210.00,'Chennai'),(505,'pending',95.00,'Pune')")
    be.execute(f"CREATE OR REPLACE TABLE {SRC} (order_id INT, status STRING, amount DECIMAL(12,2), city STRING)")
    be.execute(f"INSERT INTO {SRC} VALUES (202,'shipped',80.00,'Hyderabad'),(303,'shipped',50.00,'Mumbai'),"
               "(606,'pending',40.00,'Delhi')")


def main() -> int:
    print(f"bricksentry {bricksentry.__version__} | schema {S}", flush=True)
    os.environ["BRICKSENTRY_LEDGER"] = os.path.join(tempfile.mkdtemp(prefix="bs-scen-"), "previews.jsonl")
    wh = pick_warehouse()
    cfg = config(wh)
    sentry = Bricksentry(cfg)
    be = sentry.backend
    be.execute(f"DROP SCHEMA IF EXISTS {S} CASCADE")
    be.ensure_schema(S)
    reset(be)

    def decide(sql: str, c: Config | None = None):
        ev = {"tool_name": "mcp__databricks__execute_sql", "tool_input": {"statement": sql}, "cwd": "/tmp"}
        return H.decide(ev, load_config=lambda cwd: c or cfg, make_backend=lambda _c: be, time_limit_s=300)

    def preview(sql: str, **kw):
        return sentry.preview_write(sql, T, keys=["order_id"], **kw)

    # ---- S1: tables changing between preview and execution ------------------------------
    merge = (f"MERGE INTO {T} t USING {SRC} u ON t.order_id = u.order_id "
             "WHEN MATCHED THEN UPDATE SET * WHEN NOT MATCHED THEN INSERT *")
    preview(merge)
    d = decide(merge)
    check("S1 unchanged source: allowed", d.kind == "context", d.reason[:90])
    be.execute(f"OPTIMIZE {SRC}")
    be.execute(f"VACUUM {SRC}")
    d = decide(merge)
    check("S1 source only maintained (OPTIMIZE/VACUUM): allowed", d.kind == "context", d.reason[:90])
    be.execute(f"INSERT INTO {SRC} VALUES (707,'pending',10.00,'Kochi')")
    d = decide(merge)
    check("S1 row added to the USING table: denied", d.kind == "deny", d.reason[:90])
    reset(be)
    preview(merge)
    be.execute(f"CREATE OR REPLACE TABLE {SRC} AS SELECT * FROM {SRC}")
    d = decide(merge)
    check("S1 source replaced (CREATE OR REPLACE): denied", d.kind == "deny", d.reason[:90])
    reset(be)
    be.execute(f"CREATE OR REPLACE VIEW {S}.v_updates AS SELECT * FROM {SRC} WHERE status = 'shipped'")
    vmerge = merge.replace(SRC, f"{S}.v_updates")
    preview(vmerge)
    be.execute(f"CREATE OR REPLACE VIEW {S}.v_updates AS SELECT * FROM {SRC}")
    d = decide(vmerge)
    check("S1 view redefined: denied", d.kind == "deny", d.reason[:90])
    reset(be)
    upd = f"UPDATE {T} SET status = 'shipped' WHERE order_id = 202"
    preview(upd)
    be.execute(f"UPDATE {T} SET city = upper(city) WHERE order_id = 505")
    d = decide(upd)
    check("S1 target changed after preview: denied", d.kind == "deny", d.reason[:90])

    # ---- S2: concurrent previews on the same table ----------------------------------------
    reset(be)
    stmts = [f"UPDATE {T} SET status = 'shipped' WHERE order_id = 202"] * 4 + [
        f"DELETE FROM {T} WHERE order_id = 101", f"UPDATE {T} SET amount = amount + 1 WHERE order_id = 303",
        f"INSERT INTO {T} VALUES (808,'pending',5.00,'Goa')", f"UPDATE {T} SET city = 'X' WHERE order_id = 404"]
    want = [(0, 1, 0)] * 4 + [(0, 0, 1), (0, 1, 0), (1, 0, 0), (0, 1, 0)]
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=8) as pool:
        outs = list(pool.map(lambda s: Bricksentry(cfg).preview_write(s, T, keys=["order_id"]), stmts))
    got = [(o["tables"][0]["diff"]["added_rows"], o["tables"][0]["diff"]["changed_rows"],
            o["tables"][0]["diff"]["removed_rows"]) for o in outs]
    left = [r for r in be.list_tables(SANDBOX) if "__preview_" in r["name"]]
    rows = be.query(f"SELECT count(*) AS n FROM {T}")[0]["n"]
    check("S2 8 concurrent previews, 4 racing the same statement", got == want and not left and int(rows) == 5,
          f"{round(time.time() - t0)} s, clones left {len(left)}, rows {rows}")

    # ---- S3: expired, modified and reused approvals ---------------------------------------
    reset(be)
    preview(upd)
    check("S3 exact match: allowed", decide(upd).kind == "context")
    check("S3 formatting-only change: allowed",
          decide(f"update {T}\n   SET status='shipped'  WHERE order_id=202;").kind == "context")
    check("S3 changed value: denied", decide(upd.replace("202", "303")).kind == "deny")
    check("S3 expired preview: denied", decide(upd, config(wh, max_age_minutes=0.0001)).kind == "deny")
    blocked = (f"MERGE INTO {T} t USING {SRC} u ON t.order_id = u.order_id AND t.status = u.status "
               "WHEN MATCHED THEN UPDATE SET * WHEN NOT MATCHED THEN INSERT *")
    r = preview(blocked)
    check("S3 block verdict: denied", r["verdict"] == "block" and decide(blocked).kind == "deny", r["verdict"])
    moved = f"UPDATE {T} SET amount = amount + CASE order_id WHEN 101 THEN -10 WHEN 202 THEN 10 END WHERE order_id IN (101, 202)"
    r = preview(moved)
    check("S3 needs_human verdict: asks", r["verdict"] == "needs_human" and decide(moved).kind == "ask", r["verdict"])

    # ---- S4: bypass attempts ---------------------------------------------------------------
    for label, sql, kind in [
        ("DROP", f"DROP TABLE {T}", "ask"), ("TRUNCATE", f"TRUNCATE TABLE {T}", "ask"),
        ("two statements", f"{upd}; DELETE FROM {T}", "ask"),
        ("write behind a CTE", f"WITH c AS (SELECT 1 AS x) INSERT INTO {T} SELECT 9, 'p', 1.00, 'c' FROM c", "deny"),
        ("write to another table than previewed", upd.replace(T, SRC), "deny"),
        ("EXECUTE IMMEDIATE", "EXECUTE IMMEDIATE 'DELETE FROM x'", "ask"),
    ]:
        d = decide(sql)
        check(f"S4 {label}: {kind}", d.kind == kind, d.kind)

    # ---- S5: large financial reconciliation (10 million rows) ----------------------------
    big = f"{S}.ledger"
    be.execute(f"CREATE OR REPLACE TABLE {big} AS SELECT id AS txn_id, CAST(100 AS DECIMAL(12,2)) AS amount "
               "FROM range(10000000)")
    cfg5 = Config.from_dict({"backend": {"type": "databricks", "warehouse_id": wh}, "sandbox_schema": SANDBOX,
                             "tables": {big: {"keys": ["txn_id"], "measures": ["amount"]}},
                             "policy": {"default": "pass", "rules": [
                                 {"name": "money-moved", "when": {"offsetting_change": "amount"}, "then": "needs_human"}]}})
    t0 = time.time()
    r = Bricksentry(cfg5).preview_write(
        f"UPDATE {big} SET amount = amount + CASE WHEN txn_id % 2 = 0 THEN 5 ELSE -5 END", big, keys=["txn_id"])
    col = next((c for c in r["tables"][0]["diff"].get("columns", []) if c["column"] == "amount"), {})
    total = be.query(f"SELECT sum(amount) AS s FROM {big}")[0]["s"]
    ok = (r["verdict"] == "needs_human" and col.get("rows_up") == 5000000 and col.get("rows_down") == 5000000
          and float(col.get("net_change", 1)) == 0.0 and col.get("offsetting") is True and float(total) == 1e9)
    check("S5 10M rows, 5M up / 5M down: needs_human, exact, production unchanged", ok,
          f"{round(time.time() - t0)} s, verdict {r['verdict']}")

    # ---- S7 is scripts/verify_databricks.py; S6 needs a terminal -------------------------
    be.execute(f"DROP SCHEMA IF EXISTS {S} CASCADE")
    be.execute(f"DROP SCHEMA IF EXISTS {SANDBOX} CASCADE")
    passed = sum(ok for _, ok, _ in RESULTS)
    print(f"\ncleaned up {S} and {SANDBOX}\nOVERALL: {passed} of {len(RESULTS)} passed", flush=True)
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
