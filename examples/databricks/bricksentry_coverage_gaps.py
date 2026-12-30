# Databricks notebook source
# MAGIC %md
# MAGIC # bricksentry coverage-gap test: compute, PII tags, a second identity
# MAGIC
# MAGIC One notebook for the parts of bricksentry no one has tested on real Databricks yet. Run it as is on
# MAGIC **classic compute** (a classic all-purpose cluster and, if you have one, a Pro or Classic SQL warehouse),
# MAGIC and run the same notebook on **Azure** and **Google Cloud**. It prints one results table at the end.
# MAGIC
# MAGIC | Part | What it checks | Needs |
# MAGIC | --- | --- | --- |
# MAGIC | E | Which cloud, cluster and warehouse type this run used | nothing |
# MAGIC | C | Core cases: a safe MERGE passes, duplicates block, a mass delete asks a human, rollback, no leftovers | a SQL warehouse, `CREATE` on the scratch schema |
# MAGIC | P | Unity Catalog PII tags: a write to a `pii` column, or to a `pii` table, needs a human | `APPLY TAG` on the scratch tables (you own them, so you have it) |
# MAGIC | S | A second identity (service principal) with read-only rights is refused cleanly; with `CREATE` it works | optional: a service principal, its OAuth secret in a secret scope, `CAN USE` on the warehouse |
# MAGIC
# MAGIC Everything happens in the scratch schema and its `_sandbox` schema, and every table it creates is dropped at
# MAGIC the end. Nothing else is read or written.

# COMMAND ----------

# MAGIC %pip install --quiet "bricksentry[databricks]==0.1.58.dev2"

# COMMAND ----------

dbutils.library.restartPython()

# COMMAND ----------

# MAGIC %md
# MAGIC ## Settings
# MAGIC - **warehouse_id:** SQL Warehouses → your warehouse → Connection details.
# MAGIC - **scratch_schema:** `catalog.schema` for the test tables. Use an empty one; it is created if missing.
# MAGIC - **sp_application_id** (part S, optional): the service principal's application (client) ID. Leave empty to skip part S.
# MAGIC - **sp_secret_scope / sp_secret_key** (part S): where its OAuth secret is stored. Create the secret yourself
# MAGIC   (Settings → Identity and access → Service principals → Secrets, then put it in a secret scope); never type it in a widget.

# COMMAND ----------

import re
import time
import traceback

dbutils.widgets.text("warehouse_id", "")
dbutils.widgets.text("scratch_schema", "main.bricksentry_gaps")
dbutils.widgets.text("sp_application_id", "")
dbutils.widgets.text("sp_secret_scope", "bricksentry-test")
dbutils.widgets.text("sp_secret_key", "sp-oauth-secret")

WH = dbutils.widgets.get("warehouse_id").strip()
SCRATCH = dbutils.widgets.get("scratch_schema").strip()
SP_ID = dbutils.widgets.get("sp_application_id").strip()
SP_SCOPE = dbutils.widgets.get("sp_secret_scope").strip()
SP_KEY = dbutils.widgets.get("sp_secret_key").strip()

NAME = r"[A-Za-z0-9_]+"
assert re.fullmatch(r"[A-Za-z0-9]+", WH), "Set warehouse_id"
assert re.fullmatch(rf"{NAME}\.{NAME}", SCRATCH), "Set scratch_schema to catalog.schema"
CATALOG, SCHEMA = SCRATCH.split(".")
SANDBOX = f"{CATALOG}.{SCHEMA}_sandbox"
T = f"{SCRATCH}.orders"
STAGE = f"{SCRATCH}.orders_stage"

import bricksentry
from bricksentry import Bricksentry, Config


def make_sentry(policy="builtin:default", client=None):
    cfg = Config.from_dict({
        "backend": {"type": "databricks", "warehouse_id": WH},
        "sandbox_schema": SANDBOX,
        "tables": {T: {"keys": ["order_id"]}},
        "lineage": {"type": "databricks"},
        "policy": policy,
    })
    if client is None:
        return Bricksentry(cfg)
    from bricksentry.backends.databricks_backend import DatabricksBackend
    return Bricksentry(cfg, backend=DatabricksBackend(warehouse_id=WH, client=client))

sentry = make_sentry()
RESULTS = []

def record(case, expected, got, ok, note=""):
    RESULTS.append((case, expected, str(got), "OK" if ok else "FAIL", note))
    print(f"{'OK  ' if ok else 'FAIL'} {case}: expected {expected}, got {got} {note}")

def run(case, expected, fn):
    try:
        fn()
    except Exception as e:
        record(case, expected, f"error: {type(e).__name__}: {str(e)[:200]}", False)
        traceback.print_exc()

def verdict_of(raw):
    a = sentry_for_raw.get_assessment(raw["id"])
    return a.verdict.value, [h.rule for h in a.hits]

def preview(s, sql, expect=None):
    global sentry_for_raw
    sentry_for_raw = s
    raw = s.preview_write(sql, T, keys=["order_id"], expect=expect)
    v, rules = verdict_of(raw)
    return raw, v, rules

def sql(q):
    return spark.sql(q)

print(f"bricksentry {bricksentry.__version__}; scratch {SCRATCH}; sandbox {SANDBOX}")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Part E: where this ran

# COMMAND ----------

ctx = dbutils.notebook.entry_point.getDbutils().notebook().getContext()
host = ctx.apiUrl().get() if ctx.apiUrl().isDefined() else "?"
import os
from urllib.parse import urlparse

hostname = (urlparse(host).hostname or "").lower()
cloud = ("Azure" if hostname.endswith(".azuredatabricks.net") else "GCP" if hostname.endswith(".gcp.databricks.com")
         else "AWS" if hostname.endswith(".cloud.databricks.com") else "unknown")

serverless = os.environ.get("IS_SERVERLESS", "").lower() == "true" or "client" in os.environ.get("DATABRICKS_RUNTIME_VERSION", "")
cluster_kind = "serverless" if serverless else "classic cluster"
w = sentry.backend.client.warehouses.get(WH)
wh_kind = f"{w.warehouse_type.value if w.warehouse_type else '?'}{' serverless' if w.enable_serverless_compute else ' (not serverless)'}"
dbr = os.environ.get("DATABRICKS_RUNTIME_VERSION", "?")
ENV = {"cloud": cloud, "notebook compute": f"{cluster_kind} {dbr}", "SQL warehouse": wh_kind,
       "bricksentry": bricksentry.__version__}
for k, v in ENV.items():
    print(f"{k:>18}: {v}")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Setup: 1,000 orders and a staging table

# COMMAND ----------

sql(f"CREATE SCHEMA IF NOT EXISTS {SCRATCH}")
sql(f"CREATE SCHEMA IF NOT EXISTS {SANDBOX}")
sql(f"""CREATE OR REPLACE TABLE {T} AS
        SELECT id AS order_id, concat('customer', id % 300, '@example.com') AS customer_email,
               CAST(10 + (id % 90) AS DECIMAL(10,2)) AS amount
        FROM range(1, 1001)""")
sql(f"""CREATE OR REPLACE TABLE {STAGE} AS
        SELECT order_id, customer_email, amount + 1 AS amount FROM {T} WHERE order_id <= 10
        UNION ALL
        SELECT id, concat('new', id, '@example.com'), 25.00 FROM range(1001, 1006)""")
V0 = sql(f"DESCRIBE HISTORY {T} LIMIT 1").collect()[0]["version"]
print(f"{T}: 1,000 rows, version {V0}; {STAGE}: 10 updates + 5 new rows")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Part C: core cases

# COMMAND ----------

MERGE = f"""MERGE INTO {{{{target}}}} t USING {STAGE} s ON t.order_id = s.order_id
WHEN MATCHED THEN UPDATE SET * WHEN NOT MATCHED THEN INSERT *"""

def c1():
    raw, v, rules = preview(sentry, MERGE, expect={"changed": 10, "added": 5})
    record("C1 safe MERGE (10 updates, 5 new)", "pass or warn", f"{v} {rules}", v in ("pass", "warn"))
run("C1 safe MERGE (10 updates, 5 new)", "pass or warn", c1)

def c2():
    # Rows 1-3 already exist in the target. (A statement that reads the target itself, such as
    # INSERT INTO t SELECT * FROM t, is refused by the preview guard instead.)
    raw, v, rules = preview(sentry, f"INSERT INTO {{{{target}}}} SELECT * FROM {STAGE} WHERE order_id <= 3")
    record("C2 insert 3 duplicate keys", "block (duplicate-keys)", f"{v} {rules}", v == "block" and "duplicate-keys" in rules)
run("C2 insert 3 duplicate keys", "block", c2)

def c3():
    raw, v, rules = preview(sentry, "DELETE FROM {{target}} WHERE order_id % 2 = 0")
    record("C3 delete half the rows", "needs_human (row-loss)", f"{v} {rules}", v == "needs_human" and "row-loss" in rules)
run("C3 delete half the rows", "needs_human", c3)

def c4():
    plan = sentry.rollback_plan(T)
    record("C4 rollback plan", "RESTORE ... VERSION AS OF", plan.splitlines()[0][:80] if plan else plan,
           bool(plan) and "RESTORE" in plan.upper())
run("C4 rollback plan", "RESTORE", c4)

def c5():
    v_now = sql(f"DESCRIBE HISTORY {T} LIMIT 1").collect()[0]["version"]
    left = [r["tableName"] for r in sql(f"SHOW TABLES IN {SANDBOX}").collect()]
    record("C5 target untouched, no clones left", f"version {V0}, 0 tables in sandbox",
           f"version {v_now}, {len(left)} left {left[:3]}", v_now == V0 and not left)
run("C5 target untouched, no clones left", "unchanged", c5)

# COMMAND ----------

# MAGIC %md
# MAGIC ## Part P: Unity Catalog PII tags
# MAGIC Uses `builtin:pii`. Tags can take a few seconds to show in `information_schema`, so the cell waits for them.

# COMMAND ----------

pii = make_sentry("builtin:pii")

def wait_for_tags(what, query, tries=12):
    for _ in range(tries):
        if sql(query).count():
            return True
        time.sleep(5)
    print(f"tag not visible yet in information_schema: {what}")
    return False

sql(f"ALTER TABLE {T} ALTER COLUMN customer_email SET TAGS ('pii' = 'true')")
wait_for_tags("column", f"""SELECT 1 FROM {CATALOG}.information_schema.column_tags
    WHERE schema_name = '{SCHEMA}' AND table_name = 'orders' AND column_name = 'customer_email' AND tag_name = 'pii'""")

def p1():
    tags = pii.lineage.column_tags(T)
    record("P1 column tag is read", "customer_email: pii", tags.get("customer_email"), "pii" in (tags.get("customer_email") or {}))
run("P1 column tag is read", "pii", p1)

def p2():
    raw, v, rules = preview(pii, "UPDATE {{target}} SET customer_email = lower(customer_email) || '.x' WHERE order_id <= 5")
    record("P2 change a pii column", "needs_human (pii-column-changed)", f"{v} {rules}",
           v == "needs_human" and "pii-column-changed" in rules)
run("P2 change a pii column", "needs_human", p2)

def p3():
    raw, v, rules = preview(pii, "UPDATE {{target}} SET amount = amount + 1 WHERE order_id <= 5")
    record("P3 change only a non-pii column", "no pii rule", f"{v} {rules}", not any("pii" in r for r in rules))
run("P3 change only a non-pii column", "no pii rule", p3)

sql(f"ALTER TABLE {T} SET TAGS ('pii' = 'true')")
wait_for_tags("table", f"""SELECT 1 FROM {CATALOG}.information_schema.table_tags
    WHERE schema_name = '{SCHEMA}' AND table_name = 'orders' AND tag_name = 'pii'""")

def p4():
    raw, v, rules = preview(pii, "UPDATE {{target}} SET amount = amount + 1 WHERE order_id <= 5")
    record("P4 any change to a pii table", "needs_human (pii-table-changed)", f"{v} {rules}",
           v == "needs_human" and "pii-table-changed" in rules)
run("P4 any change to a pii table", "needs_human", p4)

def p5():
    from bricksentry import agent_tools
    agent_tools.set_sentry(pii)
    out = agent_tools.whats_downstream(T, columns=["customer_email"])
    agent_tools.set_sentry(None)
    record("P5 agent view of tags", "tags present, no row data", str(out.get("tags")) + " " + str(out.get("column_tags")),
           "error" not in out)
run("P5 agent view of tags", "no error", p5)

sql(f"ALTER TABLE {T} UNSET TAGS ('pii')")
sql(f"ALTER TABLE {T} ALTER COLUMN customer_email UNSET TAGS ('pii')")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Part S: a second identity (optional)
# MAGIC Before this part, as an admin: add a service principal, create an OAuth secret for it and store it in the secret
# MAGIC scope named above, and give it **Can use** on the SQL warehouse. The cell grants it read-only rights first, then
# MAGIC `CREATE TABLE` on the sandbox schema, and revokes everything at the end.

# COMMAND ----------

if not SP_ID:
    print("Part S skipped: sp_application_id is empty.")
else:
    from databricks.sdk import WorkspaceClient
    sp_client = WorkspaceClient(host=host, client_id=SP_ID, client_secret=dbutils.secrets.get(SP_SCOPE, SP_KEY))
    me = sp_client.current_user.me()
    print(f"second identity: {me.display_name or me.user_name}")
    for g in [f"GRANT USE CATALOG ON CATALOG {CATALOG} TO `{SP_ID}`",
              f"GRANT USE SCHEMA ON SCHEMA {SCRATCH} TO `{SP_ID}`",
              f"GRANT USE SCHEMA ON SCHEMA {SANDBOX} TO `{SP_ID}`",
              f"GRANT SELECT ON TABLE {T} TO `{SP_ID}`",
              f"GRANT SELECT ON TABLE {STAGE} TO `{SP_ID}`"]:
        sql(g)
    time.sleep(5)
    other = make_sentry(client=sp_client)

    def s1():
        ident = other.backend.identity()
        record("S1 runs as the second identity", "the service principal", ident, bool(ident))
    run("S1 runs as the second identity", "service principal", s1)

    def s2():
        try:
            raw = other.preview_write(MERGE, T, keys=["order_id"])
            if raw.get("error"):
                got, ok = f"refused: {str(raw['error'])[:160]}", True
            else:
                got, ok = f"no error, verdict {other.get_assessment(raw['id']).verdict.value}", False
        except Exception as e:
            got, ok = f"{type(e).__name__}: {str(e)[:160]}", True
        v_now = sql(f"DESCRIBE HISTORY {T} LIMIT 1").collect()[0]["version"]
        left = [r["tableName"] for r in sql(f"SHOW TABLES IN {SANDBOX}").collect()]
        record("S2 read-only: preview refused cleanly", "clear error, target unchanged, no clone left",
               f"{got}; version {v_now}; {len(left)} left", ok and not left)
    run("S2 read-only: preview refused cleanly", "clear error", s2)

    def s3():
        sql(f"GRANT CREATE TABLE ON SCHEMA {SANDBOX} TO `{SP_ID}`")
        time.sleep(5)
        raw = other.preview_write(MERGE, T, keys=["order_id"])
        a = other.get_assessment(raw["id"])
        v = a.verdict.value
        record("S3 with CREATE on the sandbox: preview works", "pass or warn", v, v in ("pass", "warn"))
    run("S3 with CREATE on the sandbox: preview works", "pass or warn", s3)

    for r in [f"REVOKE ALL PRIVILEGES ON SCHEMA {SANDBOX} FROM `{SP_ID}`",
              f"REVOKE ALL PRIVILEGES ON SCHEMA {SCRATCH} FROM `{SP_ID}`",
              f"REVOKE ALL PRIVILEGES ON TABLE {T} FROM `{SP_ID}`",
              f"REVOKE ALL PRIVILEGES ON TABLE {STAGE} FROM `{SP_ID}`",
              f"REVOKE USE CATALOG ON CATALOG {CATALOG} FROM `{SP_ID}`"]:
        try:
            sql(r)
        except Exception as e:
            print(f"could not revoke: {r}: {e}")

# COMMAND ----------

# MAGIC %md
# MAGIC ## Clean up and results

# COMMAND ----------

for t in (T, STAGE):
    sql(f"DROP TABLE IF EXISTS {t}")
for r in sql(f"SHOW TABLES IN {SANDBOX}").collect():
    sql(f"DROP TABLE IF EXISTS {SANDBOX}.{r['tableName']}")

print("\n".join(f"{k}: {v}" for k, v in ENV.items()))
display(spark.createDataFrame(RESULTS, "case string, expected string, got string, result string, note string"))
print(f"{sum(r[3] == 'OK' for r in RESULTS)} of {len(RESULTS)} OK")
