"""Stress findings on 0.1.54: concurrent ledger writers, long shell commands, SQL the hook can't read."""

from __future__ import annotations

import json
import multiprocessing as mp
import time

from bricksentry import hook as H


def _writer(path: str, n: int, wid: int, lost) -> None:
    import os

    os.environ["BRICKSENTRY_LEDGER"] = path
    from bricksentry import ledger as L

    misses = 0
    for i in range(n):
        L.record({"ts": time.time(), "id": f"w{wid}-{i}", "fingerprint": "x", "target": "t"})
        # A preview just recorded must be there for the write that follows it. 8 writers add at
        # most 7 lines in between, far fewer than the 500 a compaction keeps.
        if L.find_by_id(f"w{wid}-{i}") is None:
            misses += 1
    lost[wid] = misses


def test_compaction_never_loses_a_concurrent_preview(tmp_path):
    p = str(tmp_path / "previews.jsonl")
    ctx = mp.get_context("spawn")
    lost = ctx.Manager().dict()
    procs = [ctx.Process(target=_writer, args=(p, 400, w, lost)) for w in range(8)]
    for pr in procs:
        pr.start()
    for pr in procs:
        pr.join(180)
        assert pr.exitcode == 0
    for line in open(p):
        json.loads(line)  # no corrupt line
    assert sum(lost.values()) == 0, f"previews lost right after they were recorded: {dict(lost)}"
    assert not list(tmp_path.glob("*.tmp*"))


def _cfg_decide(event):
    from bricksentry import Config

    cfg = Config.from_dict({"backend": {"type": "duckdb"}, "sandbox_schema": "sandbox",
                            "tables": {"sales.orders": {"keys": ["order_id"]}}})
    return H.decide(event, load_config=lambda cwd: cfg, make_backend=lambda _c: None, time_limit_s=5)


def test_a_very_long_shell_command_is_fast_and_asks():
    cmd = 'dbsqlcli -e "' + " " * 1_000_000 + 'DELETE FROM sales.orders"'
    t = time.perf_counter()
    d = _cfg_decide({"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": None})
    assert time.perf_counter() - t < 2.0
    assert d.kind == "ask"


def test_long_input_scales_linearly():
    def took(n):
        cmd = 'dbsqlcli -e "' + " " * n + 'DELETE FROM sales.orders"'
        t = time.perf_counter()
        H.sql_from_bash(cmd)
        return time.perf_counter() - t

    took(1000)
    assert took(2_000_000) < 1.0
