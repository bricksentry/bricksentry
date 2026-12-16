# Databricks notebook source
# MAGIC %md
# MAGIC # bricksentry pre-release check: duplicate-key pairing
# MAGIC Checks the change that pairs duplicate keys only where copies exist (from the 10-billion-row outside test).
# MAGIC It builds two scratch tables, runs a full diff and a 1% sampled diff with a duplicate key outside the sample,
# MAGIC runs the validation battery, and drops everything it created. Production tables are not touched.
# MAGIC
# MAGIC Kept as the record of the check run before 0.1.42; installs 0.1.42 (edit the `%pip` line for another version).
# MAGIC From 0.1.45 the sample is salted per run, so rows chosen with the unsalted predicate are no longer guaranteed
# MAGIC to fall outside it. Widgets: `work_catalog`, `warehouse_id` (empty: first running one),
# MAGIC `rows` (size of the scratch table).

# COMMAND ----------

# ruff: noqa: E402, F821
dbutils.widgets.text("work_catalog", "workspace")
dbutils.widgets.text("warehouse_id", "")
dbutils.widgets.text("rows", "2000000")

# COMMAND ----------

# MAGIC %pip install --quiet "bricksentry[databricks]==0.1.42"

# COMMAND ----------

dbutils.library.restartPython()

# COMMAND ----------

import inspect
import re
import time

from databricks.sdk import WorkspaceClient

import bricksentry
from bricksentry import diff as diff_mod
from bricksentry.backends.base import make_backend
from bricksentry.diff import diff_tables
from bricksentry.validation import print_results, run_validation

WORK = dbutils.widgets.get("work_catalog").strip()
ROWS = int(dbutils.widgets.get("rows").strip() or "2000000")
if not re.fullmatch(r"[A-Za-z0-9_]+", WORK):
    raise ValueError(f"work_catalog must be a plain name; got {WORK!r}")
WAREHOUSE_ID = dbutils.widgets.get("warehouse_id").strip()
if not WAREHOUSE_ID:
    whs = list(WorkspaceClient().warehouses.list())
    running = [x for x in whs if str(x.state).endswith("RUNNING")]
    WAREHOUSE_ID = (running or whs)[0].id

print("bricksentry", bricksentry.__version__, "| new pairing code:", "__bs_dk" in inspect.getsource(diff_mod))
backend = make_backend({"type": "databricks", "warehouse_id": WAREHOUSE_ID, "timeout_s": 1800})
S = f"{WORK}.bricksentry_dup_check"
backend.execute(f"CREATE SCHEMA IF NOT EXISTS {S}")
results = []

def check(name, ok, detail):
    results.append((name, ok))
    print(("PASS  " if ok else "FAIL  ") + name + " :: " + detail)

# COMMAND ----------

backend.execute(f"""CREATE OR REPLACE TABLE {S}.base AS
  SELECT id, CAST(id % 97 AS INT) AS a, md5(CAST(id AS STRING)) AS t, CAST(id * 1.5 AS DECIMAL(18,2)) AS amt
  FROM range(1, {ROWS + 1})""")
# one extra copy of id 100, ids 1..10 changed, the last id removed, one new id
backend.execute(f"""CREATE OR REPLACE TABLE {S}.cand AS
  SELECT id, CASE WHEN id <= 10 THEN a + 1 ELSE a END AS a, t, amt FROM {S}.base WHERE id < {ROWS}
  UNION ALL SELECT * FROM {S}.base WHERE id = 100
  UNION ALL SELECT {ROWS * 10}, 1, 'x', 1.00""")

t = time.time()
d = diff_tables(backend, f"{S}.base", f"{S}.cand", keys=["id"])
got = (d.added_rows, d.removed_rows, d.changed_rows, d.duplicate_keys_base, d.duplicate_keys_candidate)
check("full diff with one duplicate key", got == (2, 1, 10, 0, 1),
      f"added/removed/changed/dup_base/dup_cand = {got}, unchanged {d.unchanged_rows:,}, {time.time() - t:.0f} s")

# COMMAND ----------

# A duplicate on a key outside a 1% sample: the sample guard must notice and compare every row.
pred = backend.sample_predicate(["id"], 1.0)
outside = backend.scalar(f"SELECT id FROM {S}.base WHERE NOT ({pred}) ORDER BY id LIMIT 1")
backend.execute(f"CREATE OR REPLACE TABLE {S}.cand2 AS SELECT * FROM {S}.base UNION ALL "
                f"SELECT * FROM {S}.base WHERE id = {int(outside)}")
t = time.time()
d2 = diff_tables(backend, f"{S}.base", f"{S}.cand2", keys=["id"], sample_pct=1.0)
got2 = (d2.added_rows, d2.removed_rows, d2.changed_rows, d2.duplicate_keys_candidate, d2.sampled_pct)
check("duplicate outside a 1% sample, caught by the sample guard",
      got2 == (1, 0, 0, 1, None) and bool(d2.sample_note),
      f"key {outside}: added/removed/changed/dup_cand/sampled_pct = {got2}, {time.time() - t:.0f} s; note: {d2.sample_note}")

# COMMAND ----------

t = time.time()
battery = run_validation(backend, scratch=f"{WORK}.bricksentry_dup_check_battery")
print_results(battery)
passed = sum(1 for r in battery if r.passed)
failed = sum(1 for r in battery if r.passed is False)
check("validation battery", failed == 0, f"{passed} of {len(battery)}, {time.time() - t:.0f} s")

# COMMAND ----------

backend.execute(f"DROP SCHEMA IF EXISTS {S} CASCADE")
backend.execute(f"DROP SCHEMA IF EXISTS {WORK}.bricksentry_dup_check_battery CASCADE")
print("OVERALL:", "ALL PASS" if all(ok for _, ok in results) else "FAILURES", f"({sum(ok for _, ok in results)} of {len(results)})")
