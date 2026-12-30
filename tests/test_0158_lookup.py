"""A write with no preview is let through only when the engine says its table doesn't exist: an error
while looking it up (a stopped warehouse, a lost sign-in) or a name without a schema isn't proof."""

from __future__ import annotations

import pytest

from bricksentry import Config
from bricksentry import hook as H
from bricksentry.backends.base import Backend

CFG = Config.from_dict({"backend": {"type": "duckdb"}, "sandbox_schema": "sandbox",
                        "tables": {"sales.orders": {"keys": ["order_id"]}}})


class Lookup:
    """Just enough backend for the no-preview path: columns() raises the given error."""

    table_missing = Backend.table_missing

    def __init__(self, error):
        self.error = error

    def columns(self, table):
        raise self.error

    def table_exists(self, table):
        return Backend.table_exists(self, table)


def decide(sql, error):
    ev = {"tool_name": "mcp__databricks__execute_sql", "tool_input": {"statement": sql}, "cwd": "/tmp/x"}
    return H.decide(ev, load_config=lambda cwd: CFG, make_backend=lambda c: Lookup(error))


@pytest.mark.parametrize("error", [
    RuntimeError("Warehouse 1234 is stopped"),
    RuntimeError("Warehouse abc not found"),
    PermissionError("403 Forbidden"),
    TimeoutError("timed out"),
    RuntimeError("Invalid access token"),
])
def test_an_error_looking_up_the_table_does_not_allow_the_write(error):
    assert decide("DELETE FROM sales.customers WHERE id < 90", error).kind == "deny"


@pytest.mark.parametrize("error", [
    RuntimeError("[TABLE_OR_VIEW_NOT_FOUND] The table or view `main`.`sales`.`fresh` cannot be found."),
    RuntimeError("Catalog Error: Table with name fresh does not exist!"),
    RuntimeError("[SCHEMA_NOT_FOUND] The schema `main`.`newschema` cannot be found."),
])
def test_a_table_the_engine_says_is_missing_is_still_treated_as_new(error):
    assert decide("INSERT INTO sales.fresh VALUES (1)", error).kind is None


def test_a_table_name_without_a_schema_is_not_treated_as_new():
    err = RuntimeError("[TABLE_OR_VIEW_NOT_FOUND] The table or view `orders` cannot be found.")
    d = decide("DELETE FROM orders WHERE order_id < 90", err)
    assert d.kind == "deny" and "schema" in d.reason
