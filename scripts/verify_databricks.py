"""Reproduce the bricksentry verification battery on any Databricks workspace.

Independently verifies the published results for the six preview_write cases
(duplicate keys, offsetting money moves, expect-count mismatches) plus the
"production never touched" guarantee. Creates and drops everything inside one
scratch schema; never reads or writes any other table.

Usage:
    pip install "bricksentry[databricks]>=0.1.39"
    export BRICKSENTRY_TEST_WAREHOUSE_ID=<id>   # optional, first warehouse used otherwise
    export BRICKSENTRY_TEST_CATALOG=workspace   # optional
    python verify_databricks.py

Exit code 0 = every check passed, 1 = at least one failed.
Prints no warehouse IDs, hosts, emails or tokens.
"""

from __future__ import annotations

import os
import sys
import time

import bricksentry
from bricksentry import Bricksentry, Config, TableSpec

CATALOG = os.environ.get("BRICKSENTRY_TEST_CATALOG", "workspace")
SCHEMA = f"{CATALOG}.bricksentry_repro"

ORDERS_ROWS = [
    (101, "shipped", 120.00, "Bengaluru"),
    (202, "pending", 80.00, "Hyderabad"),
    (303, "pending", 50.00, "Mumbai"),
    (404, "shipped", 210.00, "Chennai"),
    (505, "pending", 95.00, "Pune"),
]
UPDATES_ROWS = [
    (202, "shipped", 80.00, "Hyderabad"),
    (303, "shipped", 50.00, "Mumbai"),
    (606, "pending", 40.00, "Delhi"),
]


def pick_warehouse() -> str:
    """Warehouse ID from the environment, else the first warehouse on the account."""
    wh = os.environ.get("BRICKSENTRY_TEST_WAREHOUSE_ID")
    if wh:
        return wh
    from databricks.sdk import WorkspaceClient
    warehouses = list(WorkspaceClient().warehouses.list())
    if not warehouses:
        sys.exit("no SQL warehouses found; set BRICKSENTRY_TEST_WAREHOUSE_ID")
    running = [w for w in warehouses if w.state == "RUNNING"]
    return (running or warehouses)[0].id


def setup(backend) -> None:
    backend.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
    backend.ensure_schema(SCHEMA)
    backend.execute(
        f"CREATE OR REPLACE TABLE {SCHEMA}.orders "
        "(order_id INT, status STRING, amount DECIMAL(12,2), city STRING)"
    )
    backend.execute(
        f"CREATE OR REPLACE TABLE {SCHEMA}.updates "
        "(order_id INT, status STRING, amount DECIMAL(12,2), city STRING)"
    )
    for r in ORDERS_ROWS:
        backend.execute(f"INSERT INTO {SCHEMA}.orders VALUES ({r[0]},'{r[1]}',{r[2]},'{r[3]}')")
    for r in UPDATES_ROWS:
        backend.execute(f"INSERT INTO {SCHEMA}.updates VALUES ({r[0]},'{r[1]}',{r[2]},'{r[3]}')")


def build_sentry() -> Bricksentry:
    cfg = Config(
        backend={"type": "databricks", "warehouse_id": pick_warehouse()},
        sandbox_schema=f"{SCHEMA}_sandbox",
        tables={f"{SCHEMA}.orders": TableSpec(name=f"{SCHEMA}.orders", keys=["order_id"])},
        policy={
            "default": "pass",
            "rules": [
                {"name": "duplicate-keys", "when": {"duplicate_keys": True}, "then": "block"},
                {"name": "money-moved", "when": {"offsetting_change": "amount"}, "then": "needs_human"},
            ],
        },
    )
    return Bricksentry(cfg)


def amount_col(diff: dict) -> dict:
    return next((c for c in diff.get("columns", []) if c["column"] == "amount"), {})


def main() -> int:
    print(f"bricksentry {bricksentry.__version__} | catalog {CATALOG} | schema {SCHEMA}")
    sentry = build_sentry()
    backend = sentry.backend
    t0 = time.time()
    setup(backend)
    print(f"setup done in {time.time() - t0:.0f}s (a stopped warehouse auto-starts; first preview can take ~1 min)\n")

    cases = [
        ("a) MERGE on id+status -> block, 3 added, duplicate-keys", {},
         f"MERGE INTO {SCHEMA}.orders o USING {SCHEMA}.updates u "
         "ON o.order_id = u.order_id AND o.status = u.status "
         "WHEN MATCHED THEN UPDATE SET * WHEN NOT MATCHED THEN INSERT *",
         {"verdict": "block", "rules": ["duplicate-keys"], "added": 3}),
        ("b) MERGE on id only -> pass, 1 added, 2 changed", {},
         f"MERGE INTO {SCHEMA}.orders o USING {SCHEMA}.updates u ON o.order_id = u.order_id "
         "WHEN MATCHED THEN UPDATE SET * WHEN NOT MATCHED THEN INSERT *",
         {"verdict": "pass", "rules": [], "added": 1, "changed": 2}),
        ("c) offsetting amount -> needs_human, money-moved", {},
         f"UPDATE {SCHEMA}.orders SET amount = amount + CASE order_id "
         "WHEN 101 THEN -10 WHEN 202 THEN 10 END WHERE order_id IN (101, 202)",
         {"verdict": "needs_human", "rules": ["money-moved"]}),
        ("d) control upper(city) -> pass", {},
         f"UPDATE {SCHEMA}.orders SET city = upper(city) WHERE order_id IN (101, 202)",
         {"verdict": "pass", "rules": [], "changed": 2}),
        ("e) expect 2 got 3 -> needs_human, unexpected-row-count", {"changed": 2},
         f"UPDATE {SCHEMA}.orders SET status = 'shipped' WHERE status = 'pending'",
         {"verdict": "needs_human", "rules": ["unexpected-row-count"], "changed": 3}),
        ("f) expect 2 got 2 -> pass", {"changed": 2},
         f"UPDATE {SCHEMA}.orders SET status = 'shipped' WHERE order_id IN (202, 303)",
         {"verdict": "pass", "rules": [], "changed": 2}),
    ]

    all_ok = True
    for label, expect_kw, sql, want in cases:
        r = sentry.preview_write(
            sql, f"{SCHEMA}.orders", keys=["order_id"],
            expect=expect_kw if expect_kw else None,
        )
        d = r["tables"][0]["diff"] if r.get("tables") else {}
        fails = []
        for name, target in want.items():
            if name == "verdict":
                got = r.get("verdict")
            elif name == "rules":
                got = [h["rule"] for h in r.get("rule_hits", [])]
            elif name == "added":
                got = d.get("added_rows")
            elif name == "changed":
                got = d.get("changed_rows")
            else:
                got = "<unknown check>"
            if got != target:
                fails.append(f"{name}: expected {target!r}, got {got!r}")
        # case c extras: exact offsetting stats on the amount column
        if label.startswith("c)") and not fails:
            col = amount_col(d)
            stats = {k: col.get(k) for k in
                     ("rows_up", "rows_down", "sum_increase", "sum_decrease", "net_change", "offsetting")}
            want_stats = {"rows_up": 1, "rows_down": 1, "sum_increase": 10.0, "sum_decrease": 10.0,
                         "net_change": 0.0, "offsetting": True}
            if stats != want_stats:
                fails.append(f"amount stats: expected {want_stats}, got {stats}")
        ok = not fails
        all_ok = all_ok and ok
        print(f"{'PASS' if ok else 'FAIL'}  {label}  (verdict={r.get('verdict')})")
        for f in fails:
            print(f"      - {f}")

    # production untouched?
    rows = backend.query(f"SELECT * FROM {SCHEMA}.orders ORDER BY order_id")
    got_rows = [(int(x["order_id"]), x["status"], float(x["amount"]), x["city"]) for x in rows]
    prod_ok = got_rows == ORDERS_ROWS
    ops = sorted({h.get("operation", "") for h in backend.history(f"{SCHEMA}.orders")})
    all_ok = all_ok and prod_ok
    print(f"\n{'PASS' if prod_ok else 'FAIL'}  production untouched: {len(got_rows)} rows, exact match={prod_ok}")
    print(f"      table history operations: {ops} (no writes after setup)")

    backend.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
    backend.execute(f"DROP SCHEMA IF EXISTS {SCHEMA}_sandbox CASCADE")
    print(f"\ncleaned up {SCHEMA} and {SCHEMA}_sandbox")
    print(f"\nOVERALL: {'ALL PASS' if all_ok else 'FAILURES PRESENT'}")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
