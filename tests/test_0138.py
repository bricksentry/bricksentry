"""0.1.38: expected vs actual rows, identity-bound previews, the offsetting_change condition."""
import time

import pytest

from bricksentry import Bricksentry, Config, ledger
from bricksentry import hook as H
from bricksentry.assess import _check_expect
from bricksentry.policy import Policy

MCP_SQL = "mcp__databricks__execute_sql"
SQL = "UPDATE sales.orders SET status = 'x' WHERE order_id < 10"


def ev(sql):
    return {"tool_name": MCP_SQL, "tool_input": {"statement": sql}, "cwd": "/tmp"}


# ---- expected vs actual rows -------------------------------------------------------------


def test_expectation_met_adds_nothing(sentry):
    out = sentry.preview_write(SQL, "sales.orders", expect={"changed": 9, "added": 0})
    assert "unexpected-row-count" not in {h["rule"] for h in out["rule_hits"]}
    assert out["preview"]["expected"] == {"changed": 9, "added": 0}
    assert out["preview"]["actual"] == {"changed": 9, "added": 0}


def test_expectation_missed_asks_a_human(sentry):
    out = sentry.preview_write(SQL, "sales.orders", expect={"changed": 2})
    hit = next(h for h in out["rule_hits"] if h["rule"] == "unexpected-row-count")
    assert hit["verdict"] == "needs_human"
    assert "changed: expected 2, got 9" in hit["reason"]
    assert out["verdict"] in ("needs_human", "block")
    assert out["safe_to_ship"] is False


def test_expect_mismatch_verdict_is_configurable(backend):
    cfg = Config.from_dict({"backend": {"type": "duckdb"}, "sandbox_schema": "sandbox", "expect_mismatch": "block",
                            "tables": {"sales.orders": {"keys": ["order_id"]}}})
    out = Bricksentry(cfg, backend=backend).preview_write(SQL, "sales.orders", expect={"changed": 1})
    assert out["verdict"] == "block"


def test_expect_mismatch_setting_is_validated():
    with pytest.raises(ValueError, match="expect_mismatch"):
        Config.from_dict({"expect_mismatch": "maybe"})


@pytest.mark.parametrize("bad", [{"touched": 1}, {"changed": -1}, {"changed": "two"}, ["changed"]])
def test_bad_expectations_are_refused(bad):
    with pytest.raises(ValueError, match="expect"):
        _check_expect(bad)


def test_expectation_forms():
    assert _check_expect(None) is None
    assert _check_expect({"changed_rows": "3", "ADDED": 0}) == {"changed": 3, "added": 0}


def test_expectation_mismatch_is_in_the_ledger(sentry):
    sentry.preview_write(SQL, "sales.orders", expect={"changed": 2})
    assert "unexpected-row-count" in ledger.entries()[-1]["rules"]


# ---- identity-bound previews -------------------------------------------------------------


class Who:
    def __init__(self, workspace="https://a.cloud.databricks.com", user="ana@x.com", fail=False):
        self.w, self.u, self.fail = workspace, user, fail

    def table_exists(self, t):
        return True

    def current_version(self, t):
        return 7

    def identity(self):
        if self.fail:
            raise RuntimeError("no network")
        return {"workspace": self.w, "user": self.u}


def add(identity):
    ledger.record({"ts": time.time(), "fingerprint": ledger.fingerprint(SQL, "sales.orders", "duckdb"),
                   "target": "sales.orders", "verdict": "pass", "base_version": 7, "id": "a1", "rules": [],
                   "added": 0, "removed": 0, "changed": 9, "identity": identity,
                   "sources": {"complete": True, "reason": None, "objects": {}}})


@pytest.fixture
def run(config):
    def _run(be, cfg=None):
        c = cfg or config
        return H.decide(ev(SQL), load_config=lambda cwd: c, make_backend=lambda _c: be, time_limit_s=10)
    return _run


def test_same_workspace_and_user_goes_ahead(run):
    add({"workspace": "https://a.cloud.databricks.com", "user": "ana@x.com"})
    assert run(Who()).kind == "context"


def test_preview_from_another_workspace_is_denied(run):
    add({"workspace": "https://dev.cloud.databricks.com", "user": "ana@x.com"})
    d = run(Who())
    assert d.kind == "deny" and "different workspace" in d.reason


def test_preview_as_another_user_asks(run):
    add({"workspace": "https://a.cloud.databricks.com", "user": "bob@x.com"})
    d = run(Who())
    assert d.kind == "ask" and "bob@x.com" in d.reason


def test_identity_that_cant_be_read_asks(run):
    add({"workspace": "https://a.cloud.databricks.com", "user": "ana@x.com"})
    assert run(Who(fail=True)).kind == "ask"


def test_old_entries_without_identity_still_work(run):
    add(None)
    assert run(Who(workspace="https://elsewhere")).kind == "context"


def test_identity_check_can_be_turned_off(run):
    add({"workspace": "https://dev.cloud.databricks.com", "user": "ana@x.com"})
    cfg = Config.from_dict({"sandbox_schema": "sandbox", "hook": {"check_identity": False}})
    assert run(Who(), cfg=cfg).kind == "context"


def test_databricks_identity_is_cached_and_normalised():
    from bricksentry.backends.databricks_backend import DatabricksBackend

    class Me:
        user_name = "ana@x.com"

    class Client:
        calls = 0

        class config:
            host = "https://A.cloud.databricks.com/"

        class current_user:
            @staticmethod
            def me():
                Client.calls += 1
                return Me()

    b = DatabricksBackend.__new__(DatabricksBackend)
    b.client = Client()
    assert b.identity() == {"workspace": "https://a.cloud.databricks.com", "user": "ana@x.com"}
    b.identity()
    assert Client.calls == 1


# ---- offsetting_change policy condition ----------------------------------------------------


def _money_move(backend):
    backend.execute("CREATE SCHEMA m")
    backend.execute("""CREATE TABLE m.base AS SELECT * FROM (VALUES (101, 120.0), (202, 80.0), (303, 50.0))
                       t(order_id, amount)""")
    backend.execute("""CREATE TABLE m.cand AS SELECT order_id,
        CASE order_id WHEN 101 THEN amount - 10 WHEN 202 THEN amount + 10 ELSE amount END AS amount FROM m.base""")


def test_offsetting_change_rule_fires(backend):
    _money_move(backend)
    pol = {"rules": [{"name": "money-moved", "when": {"offsetting_change": "amount"}, "then": "needs_human"}]}
    cfg = Config.from_dict({"backend": {"type": "duckdb"}, "policy": pol, "tables": {"m.base": {"keys": ["order_id"]}}})
    s = Bricksentry(cfg, backend=backend)
    a = s.assess(["m.base"], candidates={"m.base": "m.cand"})
    hit = next(h for h in a.hits if h.rule == "money-moved")
    assert hit.verdict.value == "needs_human" and "amount moved between rows (1 up, 1 down)" in hit.reason


def test_offsetting_change_is_a_known_condition():
    Policy({"rules": [{"name": "x", "when": {"offsetting_change": True}, "then": "warn"}]})


# ---- surfaces ----------------------------------------------------------------------------


def test_expectation_survives_a_reload(sentry):
    out = sentry.preview_write(SQL, "sales.orders", expect={"changed": 2})
    sentry._assessments.clear()
    a = sentry.get_assessment(out["id"])
    if a is not None:  # only when an assessment store is configured
        assert "unexpected-row-count" in {h.rule for h in a.hits}


def test_cli_preview_takes_expectations(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from bricksentry.cli import main

    db = tmp_path / "t.duckdb"
    import duckdb
    con = duckdb.connect(str(db))
    con.execute("CREATE SCHEMA sales; CREATE TABLE sales.orders AS SELECT i AS order_id, 'ok' AS status FROM range(1, 21) t(i)")
    con.close()
    (tmp_path / "bricksentry.yml").write_text(
        f"backend: {{type: duckdb, database: '{db}'}}\nsandbox_schema: sandbox\ntables:\n  sales.orders: {{keys: [order_id]}}\n")
    monkeypatch.chdir(tmp_path)
    r = CliRunner().invoke(main, ["preview", "sales.orders", "--sql", SQL, "--expect-changed", "2", "--format", "json"])
    assert r.exit_code in (0, 1), r.output
    import json
    out = json.loads(r.output[r.output.index("{"):])
    assert out["preview"]["expected"] == {"changed": 2} and out["preview"]["actual"] == {"changed": 9}
    assert "unexpected-row-count" in {h["rule"] for h in out["rule_hits"]}


def test_agent_tool_passes_expectations(sentry, monkeypatch):
    from bricksentry import agent_tools

    agent_tools.set_sentry(sentry)
    try:
        out = agent_tools.preview_write(SQL, "sales.orders", expect={"changed": 2})
    finally:
        agent_tools.set_sentry(None)
    assert "unexpected-row-count" in {h["rule"] for h in out["rule_hits"]}
