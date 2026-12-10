"""0.1.43: findings from the 0.1.42 enterprise validation round.

- safe_to_ship no longer says "proceed" on a preview that went stale (too old, the target
  had a data change, or a table the statement reads changed). F1.
- was_previewed reads the preview ledger, so it holds across processes and restarts. F5.
- A sampled diff says its counts are the sample's, with a scaled estimate. F4.
- The undo plan warns when VACUUM ran after the version it restores to. F6.
- The hook says why it couldn't confirm the workspace or the table version. F7.
"""

from __future__ import annotations

import json
import time

import pytest
from test_0114 import HISTORY, FakeDelta
from test_0114 import sentry as fake_sentry

from bricksentry import Config, Sentry, agent_tools, ledger
from bricksentry.diff import diff_tables
from bricksentry.history import vacuum_warning

UPDATE = "UPDATE sales.orders SET amount = amount + 1 WHERE order_id <= 5"


@pytest.fixture
def config():
    """No downstream lineage, so a small UPDATE previews as pass."""
    return Config.from_dict({"sandbox_schema": "sandbox", "tables": {"sales.orders": {"keys": ["order_id"]}}})


@pytest.fixture
def sentry(backend, config):
    return Sentry(config, backend=backend)


def _rewrite_entry(**changes):
    """Edit the newest ledger entry, as if the preview had run against a versioned table."""
    p = ledger.path()
    lines = p.read_text().splitlines()
    d = json.loads(lines[-1])
    d.update(changes)
    lines[-1] = json.dumps(d)
    p.write_text("\n".join(lines) + "\n")


def _preview(sentry):
    out = sentry.preview_write(UPDATE, "sales.orders")
    assert out["verdict"] in ("pass", "warn")
    return out["id"]


def _gate(sentry, aid):
    agent_tools.set_sentry(sentry)
    try:
        return agent_tools.safe_to_ship(aid)
    finally:
        agent_tools.set_sentry(None)


def test_fresh_preview_still_proceeds(sentry):
    aid = _preview(sentry)
    gate = _gate(sentry, aid)
    assert gate["safe_to_ship"] is True and "stale" not in gate
    assert gate["next_step"].startswith("Proceed: run exactly the statement you previewed")


def test_target_data_change_makes_the_preview_stale(sentry, backend, monkeypatch):
    aid = _preview(sentry)
    _rewrite_entry(base_version=5)
    monkeypatch.setattr(backend, "current_version", lambda t: 8, raising=False)
    monkeypatch.setattr(backend, "data_unchanged_between", lambda t, a, b: False, raising=False)
    gate = _gate(sentry, aid)
    assert gate["safe_to_ship"] is False
    assert gate["stale"] == "sales.orders changed since the preview (version 5 -> 8)"
    assert gate["next_step"].startswith("Do not run the write: sales.orders changed since the preview")
    assert gate["verdict"] in ("pass", "warn")  # the stored verdict is kept, as a record


def test_maintenance_only_commits_keep_the_preview(sentry, backend, monkeypatch):
    aid = _preview(sentry)
    _rewrite_entry(base_version=5)
    monkeypatch.setattr(backend, "current_version", lambda t: 7, raising=False)
    monkeypatch.setattr(backend, "data_unchanged_between", lambda t, a, b: (a, b) == (5, 7), raising=False)
    assert _gate(sentry, aid)["safe_to_ship"] is True


def test_unreadable_version_is_not_safe(sentry, backend, monkeypatch):
    aid = _preview(sentry)
    _rewrite_entry(base_version=5)

    def boom(t):
        raise RuntimeError("warehouse stopped")

    monkeypatch.setattr(backend, "current_version", boom, raising=False)
    gate = _gate(sentry, aid)
    assert gate["safe_to_ship"] is False and gate["stale"].startswith("couldn't confirm sales.orders is unchanged")


def test_old_preview_is_stale(sentry):
    aid = _preview(sentry)
    _rewrite_entry(ts=time.time() - 31 * 60)
    gate = _gate(sentry, aid)
    assert gate["safe_to_ship"] is False
    assert gate["stale"].startswith("the preview is 31 minutes old, past the 30-minute limit")


def test_age_limit_follows_the_hook_setting(sentry):
    sentry.config.hook = {"max_age_minutes": 120}
    aid = _preview(sentry)
    _rewrite_entry(ts=time.time() - 31 * 60)
    assert _gate(sentry, aid)["safe_to_ship"] is True


def test_version_check_can_be_turned_off(sentry, backend, monkeypatch):
    sentry.config.hook = {"check_version": False}
    aid = _preview(sentry)
    _rewrite_entry(base_version=5)
    monkeypatch.setattr(backend, "current_version", lambda t: 8, raising=False)
    assert _gate(sentry, aid)["safe_to_ship"] is True


def test_changed_source_makes_the_preview_stale(sentry, monkeypatch):
    aid = _preview(sentry)
    _rewrite_entry(sources={"complete": True, "objects": {"sales.rates": {"kind": "table", "version": 3}}})
    from bricksentry import sources

    monkeypatch.setattr(sources, "check", lambda b, rec, call: ("deny", "source table sales.rates changed since the preview (version 3 -> 4)"))
    gate = _gate(sentry, aid)
    assert gate["safe_to_ship"] is False and gate["stale"].startswith("source table sales.rates changed")


def test_was_previewed_survives_a_restart(sentry, config, backend):
    aid = _preview(sentry)
    fresh = Sentry(config, backend=backend)  # another process, or the MCP server restarted
    assert fresh.was_previewed(aid) is True
    gate = _gate(fresh, aid)
    assert gate["next_step"].startswith("Proceed: run exactly the statement you previewed")  # not PR wording


def test_assess_change_is_not_a_preview(sentry, backend):
    backend.execute("CREATE TABLE sales_ci.orders AS SELECT * FROM sales.orders")
    a = sentry.assess(["sales.orders"], candidates={"sales.orders": "sales_ci.orders"})
    assert sentry.was_previewed(a.id) is False
    assert sentry.preview_freshness(a.id) is None
    assert _gate(sentry, a.id)["next_step"].startswith("Proceed: open or merge the pull request")


# --- F4: sampled counts are labelled ------------------------------------------------------

def _changed(backend, every):
    backend.execute(f"CREATE TABLE sales_ci.orders AS SELECT order_id, region, "
                    f"CASE WHEN order_id % {every} = 0 THEN amount + 1 ELSE amount END AS amount, status "
                    "FROM sales.orders")


def test_sampled_counts_say_so_with_an_estimate(backend):
    _changed(backend, 10)  # 100 of 1,000 rows
    d = diff_tables(backend, "sales.orders", "sales_ci.orders", ["order_id"], sample_pct=50)
    assert d.sampled_pct == 50 and d.sample_note is None
    note = next(n for n in d.notes if n.startswith("Row counts are from a 50% key sample"))
    assert f"roughly {d.changed_rows * 2:,} changed" in note and "an estimate" in note


def test_sample_without_guard_and_no_changes_says_so(backend):
    _changed(backend, 997)  # one changed row, very likely outside a 10% sample
    d = diff_tables(backend, "sales.orders", "sales_ci.orders", ["order_id"], sample_pct=10, sample_guard=False)
    if d.changed_rows == 0:
        assert any("changes outside the sample can't be ruled out" in n for n in d.notes)


def test_full_diff_has_no_sample_note(backend):
    _changed(backend, 10)
    d = diff_tables(backend, "sales.orders", "sales_ci.orders", ["order_id"])
    assert d.sampled_pct is None and not any("key sample" in n for n in d.notes)


def test_guard_escalation_keeps_its_own_note(backend):
    _changed(backend, 1000)  # one changed row
    d = diff_tables(backend, "sales.orders", "sales_ci.orders", ["order_id"], sample_pct=1)
    if d.sampled_pct is None:  # the sample missed it and the guard re-ran on all rows
        assert d.changed_rows == 1 and "re-run on all rows" in d.sample_note
        assert not any(n.startswith("Row counts are from a") for n in d.notes)


# --- F6: VACUUM after the restore point --------------------------------------------------

def test_vacuum_warning():
    hist = [{"version": 9, "operation": "VACUUM END"}, {"version": 8, "operation": "VACUUM START"},
            {"version": 7, "operation": "UPDATE"}, {"version": 3, "operation": "VACUUM END"}]
    w = vacuum_warning(hist, 5, "main.s.t")
    assert w.startswith("VACUUM ran on this table after v5 (v9).")
    assert "SELECT COUNT(*) FROM main.s.t VERSION AS OF 5" in w
    assert vacuum_warning(hist, 9) is None
    assert vacuum_warning([{"version": "x", "operation": "VACUUM END"}], 1) is None


def test_check_change_undo_warns_after_vacuum():
    hist = [{"version": 6, "timestamp": "2026-11-12 10:00:00", "operation": "VACUUM END"},
            {"version": 5, "timestamp": "2026-11-12 09:59:00", "operation": "VACUUM START"}] + HISTORY
    a, change = fake_sentry(FakeDelta(hist)).check_change("sales.orders")
    t = a.tables[0]
    assert t.rollback == 'RESTORE TABLE "sales"."orders" TO VERSION AS OF 2'
    assert "VACUUM ran on this table after v2 (v6)" in t.rollback_warning


def test_no_vacuum_no_warning():
    a, _ = fake_sentry().check_change("sales.orders")
    assert a.tables[0].rollback_warning is None


# --- F7: the hook says why it couldn't confirm ---------------------------------------------

def test_hook_ask_names_the_failure(config, backend):
    from bricksentry import hook

    s = Sentry(config, backend=backend)
    s.preview_write(UPDATE, "sales.orders")
    _rewrite_entry(identity={"workspace": "https://a.cloud.databricks.com", "user": "me"})

    class NoAuth:
        def identity(self):
            raise RuntimeError("default auth: cannot configure default credentials")

    ctx = hook.Context(None, load_config=lambda cwd: config, make_backend=lambda cfg: NoAuth())
    d = hook.decide_statement(UPDATE, ctx)
    assert d.kind == "ask"
    assert "cannot configure default credentials" in d.reason
    assert "check that it can sign in here" in d.reason
