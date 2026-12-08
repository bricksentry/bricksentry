# Databricks notebook source
# MAGIC %md
# MAGIC # bricksentry tester kit
# MAGIC
# MAGIC **Run this whole notebook (Run all). It takes about 2–5 minutes and needs no token, no CLI and no settings.**
# MAGIC
# MAGIC It uses the two made-up tables from the *bricksentry tester kit* Marketplace listing, `orders` (5 rows) and `updates` (3 rows), and shows what bricksentry does before a change ships:
# MAGIC
# MAGIC 1. Copies the two shared tables into a schema you can write to (shared tables are read-only)
# MAGIC 2. **Previews a MERGE** of `updates` into `orders` on a disposable clone and prints bricksentry's verdict
# MAGIC 3. **Previews an UPDATE with a wrong expected row count**, which bricksentry should flag
# MAGIC 4. Checks that the real `orders` table didn't change
# MAGIC 5. Drops everything it created (last cell)
# MAGIC
# MAGIC **You need:** this listing installed (Marketplace → bricksentry tester kit → Get instant access), a SQL warehouse you can use (Free Edition's starter warehouse is fine), and `CREATE SCHEMA` in a catalog (the default `workspace` catalog works on Free Edition).
# MAGIC
# MAGIC Paste the output of the **Results** cell into a GitHub issue: [github.com/bricksentry/bricksentry/issues](https://github.com/bricksentry/bricksentry/issues). Docs: [bricksentry.org](https://bricksentry.org)

# COMMAND ----------

# MAGIC %pip install --quiet --upgrade bricksentry[databricks]

# COMMAND ----------

dbutils.library.restartPython()

# COMMAND ----------

# MAGIC %md
# MAGIC ## Settings (optional)
# MAGIC The defaults work if you named the kit's catalog `bricksentry_kit` and can write to the `workspace` catalog. Otherwise change the widgets at the top:
# MAGIC - **kit_catalog:** the catalog the listing created (Catalog → Shares received). Left empty, the notebook finds it.
# MAGIC - **work_catalog:** a catalog where you can create a schema.
# MAGIC - **warehouse_id:** left empty, the notebook picks a running warehouse, or the first one it finds.

# COMMAND ----------

import re

from databricks.sdk import WorkspaceClient

dbutils.widgets.text("kit_catalog", "")
dbutils.widgets.text("work_catalog", "workspace")
dbutils.widgets.text("warehouse_id", "")

w = WorkspaceClient()

KIT = dbutils.widgets.get("kit_catalog").strip()
if not KIT:
    names = [c.name for c in w.catalogs.list()]
    found = [n for n in names if n == "bricksentry_kit"] or [n for n in names if "tester_kit" in n]
    if not found:
        raise RuntimeError("Couldn't find the tester kit catalog. Get the listing first (Marketplace → "
                           "bricksentry tester kit → Get instant access), or set the kit_catalog widget.")
    KIT = found[0]

WORK = dbutils.widgets.get("work_catalog").strip()
for label, value in (("kit_catalog", KIT), ("work_catalog", WORK)):
    if not re.fullmatch(r"[A-Za-z0-9_]+", value):
        raise ValueError(f"Set the '{label}' widget to a plain name (letters, digits, underscores); got {value!r}")

WAREHOUSE_ID = dbutils.widgets.get("warehouse_id").strip()
if not WAREHOUSE_ID:
    warehouses = list(w.warehouses.list())
    if not warehouses:
        raise RuntimeError("No SQL warehouse found. Create one, or set the warehouse_id widget.")
    running = [x for x in warehouses if str(x.state).endswith("RUNNING")]
    WAREHOUSE_ID = (running or warehouses)[0].id

SCHEMA = f"{WORK}.bricksentry_kit_test"
SANDBOX = f"{WORK}.bricksentry_kit_sandbox"
ORDERS = f"{SCHEMA}.orders"
UPDATES = f"{SCHEMA}.updates"
print(f"kit catalog: {KIT}\nwork schema: {SCHEMA}")

# COMMAND ----------

# MAGIC %md
# MAGIC ## 1. Copy the shared tables

# COMMAND ----------

spark.sql(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}")
spark.sql(f"CREATE OR REPLACE TABLE {ORDERS} AS SELECT * FROM `{KIT}`.bricksentry_demo.orders")
spark.sql(f"CREATE OR REPLACE TABLE {UPDATES} AS SELECT * FROM `{KIT}`.bricksentry_demo.updates")
BEFORE = spark.sql(f"SELECT count(*) AS n, sum(amount) AS total FROM {ORDERS}").collect()[0]
display(spark.table(ORDERS))

# COMMAND ----------

# MAGIC %md
# MAGIC ## 2–4. Preview two changes with bricksentry

# COMMAND ----------

import bricksentry
from bricksentry import Bricksentry, Config

cfg = Config.from_dict({
    "backend": {"type": "databricks", "warehouse_id": WAREHOUSE_ID},
    "sandbox_schema": SANDBOX,
    "tables": {ORDERS: {"keys": ["order_id"], "measures": ["amount"]}},
})
sentry = Bricksentry(cfg)

MERGE = (f"MERGE INTO {ORDERS} t USING {UPDATES} u ON t.order_id = u.order_id "
         "WHEN MATCHED THEN UPDATE SET * WHEN NOT MATCHED THEN INSERT *")
UPDATE = f"UPDATE {ORDERS} SET amount = amount * 1.10"


def summary(result):
    d = result["tables"][0]["diff"]
    rules = [h["rule"] for h in result.get("rule_hits", [])]
    return (f"verdict {result['verdict']}: {d.get('added_rows')} added, {d.get('changed_rows')} changed, "
            f"{d.get('removed_rows')} removed; rules: {', '.join(rules) or 'none'}")


merge_result = sentry.preview_write(MERGE, ORDERS, keys=["order_id"])
update_result = sentry.preview_write(UPDATE, ORDERS, keys=["order_id"], expect={"changed": 1})
AFTER = spark.sql(f"SELECT count(*) AS n, sum(amount) AS total FROM {ORDERS}").collect()[0]

# COMMAND ----------

# MAGIC %md
# MAGIC ## Results
# MAGIC Paste this cell's output into a GitHub issue. It contains no workspace URL, IDs or emails.

# COMMAND ----------

unchanged = (BEFORE["n"], BEFORE["total"]) == (AFTER["n"], AFTER["total"])
checks = [
    ("MERGE preview: 1 added, 2 changed", merge_result["verdict"] in ("pass", "warn")
     and merge_result["tables"][0]["diff"].get("added_rows") == 1
     and merge_result["tables"][0]["diff"].get("changed_rows") == 2),
    ("UPDATE with expect 1: flagged (unexpected-row-count)", update_result["verdict"] == "needs_human"
     and any(h["rule"] == "unexpected-row-count" for h in update_result.get("rule_hits", []))),
    ("real orders table unchanged", unchanged),
]
print(f"bricksentry {bricksentry.__version__}")
print(f"MERGE  : {summary(merge_result)}")
print(f"UPDATE : {summary(update_result)}")
print(f"orders : {AFTER['n']} rows, total {AFTER['total']} (before: {BEFORE['n']} rows, total {BEFORE['total']})")
print()
for name, ok in checks:
    print(f"{'PASS' if ok else 'FAIL'}  {name}")
print("\nOVERALL:", "ALL PASS" if all(ok for _, ok in checks) else "SOMETHING FAILED (please share this output)")
print("Note: on a 5-row table any change trips the size rules, so 'warn' is the expected MERGE verdict.")

# COMMAND ----------

# MAGIC %md
# MAGIC ## 5. Clean up

# COMMAND ----------

spark.sql(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
spark.sql(f"DROP SCHEMA IF EXISTS {SANDBOX} CASCADE")
print(f"dropped {SCHEMA} and {SANDBOX}")
