# Databricks notebook source
# MAGIC %md
# MAGIC # Gate a scheduled write before it runs
# MAGIC
# MAGIC Use this notebook as the write task of a scheduled job. It previews the write on a
# MAGIC disposable shallow clone, and runs it on the real table only when the verdict is
# MAGIC `pass` or `warn` and the table hasn't changed since the preview. On `needs_human` or
# MAGIC `block` the task fails, so the write never happens and the tasks after it don't run.
# MAGIC
# MAGIC This is the *before* check. To check a write *after* it lands, use the job-check bundle
# MAGIC template (`check-last-change`). A preview adds roughly the time of one diff (about 20 to
# MAGIC 60 seconds on tables up to 100 million rows on a serverless warehouse).
# MAGIC
# MAGIC **Full refreshes:** `builtin:agent-safe` asks a human when more than 5% of rows change,
# MAGIC so a full refresh stops at `needs_human`. Give a refresh job its own policy, for example
# MAGIC `builtin:default`, or a copy of `agent-safe` with `many-rows-changed` (and, if totals
# MAGIC move on every refresh, `numeric-total-moved`) set to `warn`.
# MAGIC The `policy` widget below sets it for this job only.
# MAGIC
# MAGIC **A verdict is not a lock.** Another job can write to the table between the check and
# MAGIC the write. The gate refuses if the table changed before it runs the write, but not in the
# MAGIC last moment. So: write with `MERGE` (a second `MERGE` at the same time fails with a Delta
# MAGIC write conflict; two `INSERT`s both land), let one job write to each table, rerun the whole
# MAGIC job after a write conflict so it gets a new preview, and keep a check after the write
# MAGIC (`check-last-change` or the job-check template).

# COMMAND ----------

# MAGIC %pip install "bricksentry[databricks]"

# COMMAND ----------

dbutils.library.restartPython()

# COMMAND ----------

dbutils.widgets.text("warehouse_id", "", "SQL warehouse ID")
dbutils.widgets.text("sandbox_schema", "main.bricksentry_sandbox", "Schema for preview clones")
dbutils.widgets.text("target", "main.sales.orders", "Table the job writes")
dbutils.widgets.text("keys", "order_id", "Key columns (comma-separated)")
dbutils.widgets.text("policy", "builtin:agent-safe", "Policy")

target = dbutils.widgets.get("target")
keys = [k.strip() for k in dbutils.widgets.get("keys").split(",") if k.strip()]

# COMMAND ----------

# The write this job runs. {{target}} is replaced by the table name: the preview points it
# at the clone, and the real run at the table.
WRITE_SQL = """
MERGE INTO {{target}} AS t
USING main.sales.orders_staging AS s
ON t.order_id = s.order_id
WHEN MATCHED THEN UPDATE SET *
WHEN NOT MATCHED THEN INSERT *
"""

# COMMAND ----------

from bricksentry import Bricksentry, Config, agent_tools

sentry = Bricksentry(Config.from_dict({
    "backend": {"type": "databricks", "warehouse_id": dbutils.widgets.get("warehouse_id")},
    "sandbox_schema": dbutils.widgets.get("sandbox_schema"),
    "tables": {target: {"keys": keys}},
    "lineage": {"type": "databricks"},
    "policy": dbutils.widgets.get("policy"),
}))
agent_tools.set_sentry(sentry)

result = agent_tools.preview_write(WRITE_SQL, target)
if "error" in result:
    raise RuntimeError(f"bricksentry couldn't check the write, so it was not run: {result['error']}")

decision = agent_tools.safe_to_ship(result["id"])
print(f"verdict: {decision['verdict']}")
for hit in decision.get("rule_hits", []):
    print(f"  {hit['verdict']:<12} {hit['rule']}: {hit['reason']}")

if not decision["safe_to_ship"]:
    raise RuntimeError(f"Write stopped by bricksentry ({decision['verdict']}). {decision['next_step']}")

# COMMAND ----------

# Safe: keep the undo command, then run the exact statement that was previewed, on the real table.
undo = agent_tools.rollback_plan(target).get("rollback_sql")
spark.sql(WRITE_SQL.replace("{{target}}", target))
print(f"Write applied to {target}. To undo it: {undo}")
