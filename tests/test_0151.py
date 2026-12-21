"""0.1.51: the report's column-impact count names each column, so dropped and retyped
columns (which have no row in the value table) are visible. Found in Phani's 0.1.50 run."""

from __future__ import annotations

from bricksentry import Config, Sentry
from bricksentry.report import to_markdown


def test_column_impact_names_dropped_and_value_changed_columns(backend):
    backend.execute("CREATE SCHEMA crm; CREATE SCHEMA crm_ci")
    backend.execute("""CREATE TABLE crm.customers AS SELECT i AS id, (i * 1000)::INT AS amount,
                       'c' || i AS city FROM range(1, 6) t(i)""")
    backend.execute("""CREATE TABLE crm_ci.customers AS SELECT id,
                       CASE WHEN id = 2 THEN 2500 ELSE amount END AS amount FROM crm.customers""")
    sentry = Sentry(Config.from_dict({
        "assessment_store": False,
        "candidate_pattern": "{schema}_ci.{table}",
        "tables": {"crm.customers": {"keys": ["id"]}},
        "lineage": {"type": "static",
                    "column_edges": {"crm.customers.amount": ["mart.c.amount"],
                                     "crm.customers.city": ["mart.c.city"]}},
    }), backend=backend)
    md = to_markdown(sentry.assess(["crm.customers"]))
    assert "Column impact: 2 changed column(s)" in md
    assert "**Changed columns:** `amount` (1 row(s) changed), `city` (dropped)" in md
