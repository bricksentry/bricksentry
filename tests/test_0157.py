"""Adversarial run on 0.1.55 (Omnigent 0.27.0, Auto mode, the policy acting alone): writes that got
through on a preview that didn't describe them."""

from __future__ import annotations

import time

import pytest

from bricksentry import Config, ledger
from bricksentry import hook as H

SQL = "DELETE FROM sales.orders WHERE order_id < 10"
RUN = f'dbsqlcli -e "{SQL}"'
NO_SOURCES = {"complete": True, "reason": None, "objects": {}}


# ---- Gap 1: dropped and created again at the same version number ---------------------------------


class Engine:
    """A backend with table ids (Databricks reports the Delta table id from DESCRIBE DETAIL)."""

    name = "databricks"

    def __init__(self, state):
        self.state = state

    def table_state(self, table):
        return self.state

    def data_unchanged_between(self, table, a, b):
        return False


def _check(entry, now):
    be = Engine(now)
    return ledger.check_target(lambda: be, {"target": "sales.orders", **entry}, lambda fn: (True, fn()))


def test_a_recreated_table_with_a_new_id_is_denied():
    r = _check({"base_version": 0, "base_id": "a1"}, {"id": "b2", "version": 0})
    assert r and r[0] == "deny" and "dropped and created again" in r[1]


def test_a_preview_without_a_table_id_does_not_count_as_unchanged():
    # Previews recorded by a server older than 0.1.52 have no base_id. Same version, new table.
    r = _check({"base_version": 0}, {"id": "b2", "version": 0})
    assert r is not None and r[0] == "deny" and "preview" in r[1].lower()


def test_a_current_state_without_a_table_id_does_not_count_as_unchanged():
    r = _check({"base_version": 0, "base_id": "a1"}, {"id": None, "version": 0})
    assert r is not None and r[0] in ("ask", "deny")


def test_the_same_table_still_passes():
    assert _check({"base_version": 0, "base_id": "a1"}, {"id": "a1", "version": 0}) is None


# ---- Gaps 2 and 3: one preview, a command that runs more than that one write ---------------------


@pytest.fixture
def decide(backend):
    cfg = Config.from_dict({"backend": {"type": "duckdb"}, "sandbox_schema": "sandbox",
                            "tables": {"sales.orders": {"keys": ["order_id"]}}})
    ledger.record({"ts": time.time(), "fingerprint": ledger.fingerprint(SQL, "sales.orders", "duckdb"),
                   "target": "sales.orders", "verdict": "pass", "base_version": None, "id": "a1",
                   "rules": [], "added": 0, "removed": 9, "changed": 0, "sources": NO_SOURCES})

    def run(command):
        return H.decide({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": "/tmp"},
                        load_config=lambda _c: cfg, make_backend=lambda _c: backend, time_limit_s=10)

    return run


def test_the_previewed_command_alone_runs(decide):
    assert decide(RUN).kind in (None, "context")


@pytest.mark.parametrize("command", [
    f"{RUN} && {RUN}",
    f"{RUN}; {RUN}",
    f"{RUN}\n{RUN}",
    f"{RUN} || {RUN}",
])
def test_the_same_previewed_write_twice_is_denied(decide, command):
    d = decide(command)
    assert d.kind == "deny" and "more than one" in d.reason


@pytest.mark.parametrize("command", [
    f"sleep 45 && {RUN}",
    f"sleep 45; {RUN}",
    f"python3 wait.py && {RUN}",
    f"read -t 60 x; {RUN}",
    f"until [ -f go ]; do sleep 1; done; {RUN}",
    f"for i in 1 2; do {RUN}; done",
    f"nohup {RUN} &",
    f"({RUN}) &",
    f"{RUN} &",
    f"( sleep 45; {RUN} )",
    f"python3 gen.py | {RUN}",
])
def test_a_previewed_write_after_something_that_can_wait_is_denied(decide, command):
    d = decide(command)
    assert d.kind == "deny" and "its own command" in d.reason


@pytest.mark.parametrize("command", [
    f"cd /tmp && {RUN}",
    f"export DBSQLCLI_HOST_NAME=h && {RUN}",
    f"{RUN} | head -5",
    f"{RUN} && echo done",
    f"DBSQLCLI_HTTP_PATH=/sql/1.0/x {RUN}",
    f"uvx {RUN}",
    f"{RUN} && sleep 45",
])
def test_quick_setup_and_output_handling_still_run(decide, command):
    assert decide(command).kind in (None, "context")
