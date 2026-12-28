"""The Omnigent policy (bricksentry.integrations.omnigent): the hook's decision as an Omnigent response."""

from __future__ import annotations

import time

import pytest

from bricksentry import Config, ledger
from bricksentry import hook as H
from bricksentry.integrations import omnigent as O

SQL = "DELETE FROM sales.orders WHERE order_id < 10"
NO_SOURCES = {"complete": True, "reason": None, "objects": {}}


@pytest.fixture
def policy(backend):
    cfg = Config.from_dict({"backend": {"type": "duckdb"}, "sandbox_schema": "sandbox",
                            "tables": {"sales.orders": {"keys": ["order_id"]}}})

    def decide(event, time_limit_s=10):
        return H.decide(event, load_config=lambda cwd: cfg, make_backend=lambda _c: backend, time_limit_s=time_limit_s)

    return O.safe_writes(project_dir="/tmp/project", on_ask="ask", _decide=decide)


@pytest.fixture
def default_policy(backend):
    cfg = Config.from_dict({"backend": {"type": "duckdb"}, "sandbox_schema": "sandbox",
                            "tables": {"sales.orders": {"keys": ["order_id"]}}})

    def decide(event, time_limit_s=10):
        return H.decide(event, load_config=lambda cwd: cfg, make_backend=lambda _c: backend, time_limit_s=time_limit_s)

    return O.safe_writes(project_dir="/tmp/project", _decide=decide)


def call(name, **arguments):
    return {"type": "tool_call", "target": name, "data": {"name": name, "arguments": arguments},
            "context": {}, "session_state": {}}


def previewed(verdict, sql=SQL):
    ledger.record({"ts": time.time(), "fingerprint": ledger.fingerprint(sql, "sales.orders", "duckdb"),
                   "target": "sales.orders", "verdict": verdict, "base_version": None, "id": "a1",
                   "rules": [], "added": 0, "removed": 9, "changed": 0, "sources": NO_SOURCES})


def test_other_phases_abstain(policy):
    assert policy({"type": "llm_request", "data": {}}) is None
    assert policy({"type": "tool_result", "data": {"result": "ok"}}) is None


def test_a_call_without_sql_abstains(policy):
    assert policy(call("sys_os_shell", command="ls -la")) is None
    assert policy(call("sys_os_read", path="README.md")) is None
    assert policy(call("github__list_issues", repo="x/y")) is None


def test_a_write_without_a_preview_is_denied(policy):
    r = policy(call("mcp__databricks__execute_sql", statement=SQL))
    assert r["result"] == "DENY" and "preview" in r["reason"]


def test_both_mcp_name_forms_are_checked(policy):
    assert policy(call("databricks__execute_sql", statement=SQL))["result"] == "DENY"
    assert policy(call("mcp__databricks__execute_sql", statement=SQL))["result"] == "DENY"


def test_a_shell_sql_write_is_checked(policy):
    r = policy(call("sys_os_shell", command=f'dbsqlcli -e "{SQL}"'))
    assert r["result"] == "DENY"


def test_needs_human_asks(policy):
    previewed("needs_human")
    assert policy(call("mcp__databricks__execute_sql", statement=SQL))["result"] == "ASK"


def test_block_is_denied(policy):
    previewed("block")
    assert policy(call("mcp__databricks__execute_sql", statement=SQL))["result"] == "DENY"


def test_a_passing_preview_abstains(policy):
    previewed("pass")
    assert policy(call("mcp__databricks__execute_sql", statement=SQL)) is None
    assert policy(call("sys_os_shell", command=f'dbsqlcli -e "{SQL}"')) is None


def test_an_error_asks_never_allows():
    def broken(event, time_limit_s=10):
        raise RuntimeError("warehouse asleep")

    r = O.safe_writes(project_dir="/tmp/project", on_ask="ask", _decide=broken)(
        call("mcp__databricks__execute_sql", statement=SQL))
    assert r["result"] == "ASK" and "warehouse asleep" in r["reason"]
    # a malformed event is not an error that allows either
    assert O.safe_writes(on_ask="ask", _decide=broken)(
        {"type": "tool_call", "data": None, "target": "x"})["result"] == "ASK"
    # by default an error is denied
    r = O.safe_writes(project_dir="/tmp/project", _decide=broken)(call("mcp__databricks__execute_sql", statement=SQL))
    assert r["result"] == "DENY" and "warehouse asleep" in r["reason"] and "person" in r["reason"]


def test_omnigent_file_tools_guard_the_ledger_and_config(policy, tmp_path, monkeypatch):
    led = str(ledger.path())
    r = policy(call("sys_os_write", path=led, content="{}"))
    assert r["result"] == "DENY" and "ledger" in r["reason"]
    r = policy(call("sys_os_edit", path="/tmp/project/bricksentry.yml", edits=[{"oldText": "a", "newText": "b"}]))
    assert r["result"] == "DENY" and "bricksentry.yml" in r["reason"]
    r = policy(call("edit", path="notes.py", edits=[{"oldText": "x", "newText": f"open('{led}', 'w')"}]))
    assert r["result"] == "DENY"


def test_tool_name_mapping():
    assert O.to_hook_event("sys_os_shell", {"command": "ls"}, "/p") == {
        "tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": "/p"}
    assert O.to_hook_event("dbsql__run_query", {"q": 1}, None)["tool_name"] == "mcp__dbsql__run_query"
    assert O.to_hook_event("Write", {"file_path": "a"}, None)["tool_name"] == "Write"


def test_registry_names_the_factory():
    (entry,) = O.POLICY_REGISTRY
    assert entry["handler"] == "bricksentry.integrations.omnigent.safe_writes" and entry["kind"] == "factory"
    assert "project_dir" in entry["params_schema"]["properties"]


def test_module_imports_nothing_from_omnigent():
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(O))
    names = [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    names += [n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
    assert not any(n.startswith("omnigent") for n in names)


# ---- every Omnigent tool family that can run a command or write a file (0.1.54) ----

SHELL_WRITE = f'dbsqlcli -e "{SQL}"'


@pytest.mark.parametrize("name", ["sys_watch_set", "mcp__omnigent__sys_watch_set"])
def test_the_session_watcher_runs_a_shell_command(policy, name):
    assert policy(call(name, command=SHELL_WRITE))["result"] == "DENY"


def test_a_command_typed_into_a_terminal_is_checked(policy):
    # A whole command that runs SQL, sent with Enter: the same as the shell tool.
    assert policy(call("sys_terminal_send", terminal="bash", session="s1", text=SHELL_WRITE))["result"] == "DENY"
    assert policy(call("sys_terminal_send", terminal="bash", session="s1", text=SHELL_WRITE,
                       keys="Enter"))["result"] == "DENY"


def test_bare_sql_typed_into_a_terminal_asks(policy):
    # The terminal may be a SQL shell, and typed text may be only part of a statement: a person decides.
    r = policy(call("sys_terminal_send", terminal="sql", session="s1", text=SQL))
    assert r["result"] == "ASK"
    r = policy(call("sys_terminal_send", terminal="bash", session="s1", text="dbsqlcli -e \"DELETE FROM", keys=""))
    assert r["result"] == "ASK"


def test_terminal_calls_without_sql_abstain(policy):
    assert policy(call("sys_terminal_send", terminal="bash", session="s1", text="ls -la")) is None
    assert policy(call("sys_terminal_send", terminal="bash", session="s1", keys="C-c")) is None
    assert policy(call("sys_terminal_launch", terminal="bash", session="s1")) is None
    assert policy(call("sys_terminal_read", terminal="bash", session="s1")) is None


def _patch(*files, body="+x"):
    lines = ["*** Begin Patch"]
    for f in files:
        lines += [f"*** Update File: {f}", "@@", "-a", body]
    return "\n".join(lines + ["*** End Patch"])


@pytest.mark.parametrize("key", ["input", "patch", "command"])
def test_apply_patch_cannot_touch_the_ledger_or_config(policy, key):
    led = str(ledger.path())
    r = policy(call("apply_patch", **{key: _patch("/tmp/project/bricksentry.yml")}))
    assert r["result"] == "DENY" and "bricksentry.yml" in r["reason"]
    r = policy(call("apply_patch", **{key: _patch(led)}))
    assert r["result"] == "DENY" and "ledger" in r["reason"]
    # every file the patch names is checked, not only the first
    r = policy(call("apply_patch", **{key: _patch("src/app.py", "/tmp/project/bricksentry.yml")}))
    assert r["result"] == "DENY"
    # an Add File header too
    r = policy(call("apply_patch", **{key: "*** Begin Patch\n*** Add File: bricksentry.yml\n+enabled: false\n"
                                             "*** End Patch"}))
    assert r["result"] == "DENY"


def test_apply_patch_added_lines_naming_the_ledger_are_denied(policy):
    r = policy(call("apply_patch", input=_patch("tools/x.py", body=f"+open('{ledger.path()}', 'a')")))
    assert r["result"] == "DENY" and "ledger" in r["reason"]


def test_apply_patch_as_raw_text_and_as_changes(policy):
    assert policy({"type": "tool_call", "target": "apply_patch",
                   "data": {"name": "apply_patch", "arguments": _patch("bricksentry.yml")}})["result"] == "DENY"
    r = policy(call("apply_patch", changes=[{"path": "/tmp/project/bricksentry.yml", "kind": "update"}]))
    assert r["result"] == "DENY"
    r = policy(call("apply_patch", changes={"/tmp/project/bricksentry.yml": {"update": {}}}))
    assert r["result"] == "DENY"


def test_an_ordinary_patch_abstains(policy):
    assert policy(call("apply_patch", input=_patch("src/app.py"))) is None


def test_acp_write_text_file_guards_the_ledger_and_config(policy):
    r = policy(call("write_text_file", path=str(ledger.path()), content="{}"))
    assert r["result"] == "DENY" and "ledger" in r["reason"]
    r = policy(call("write_text_file", path="/tmp/project/bricksentry.yml", content="enabled: false"))
    assert r["result"] == "DENY"
    r = policy(call("write_text_file", path="notes.py", content=f"open('{ledger.path()}', 'w')"))
    assert r["result"] == "DENY"
    assert policy(call("write_text_file", path="notes.md", content="hello")) is None


def test_single_edit_form_of_sys_os_edit(policy):
    led = str(ledger.path())
    r = policy(call("sys_os_edit", path="notes.py", oldText="x", newText=f"open('{led}', 'w')"))
    assert r["result"] == "DENY"
    r = policy(call("sys_os_edit", path="/tmp/project/bricksentry.yml", oldText="a", newText="b"))
    assert r["result"] == "DENY"
    assert policy(call("sys_os_edit", path="notes.py", oldText="a", newText="b")) is None


@pytest.mark.parametrize("name,args", [
    ("write_file", {"path": "/tmp/project/bricksentry.yml", "content": "enabled: false"}),           # Hermes
    ("developer__write", {"path": "/tmp/project/bricksentry.yml", "content": "enabled: false"}),     # Goose
    ("developer__edit", {"path": "/tmp/project/bricksentry.yml", "old_str": "a", "new_str": "b"}),
    ("developer__text_editor", {"command": "write", "path": "/tmp/project/bricksentry.yml",
                                "file_text": "enabled: false"}),
    ("edit", {"filePath": "/tmp/project/bricksentry.yml", "oldString": "a", "newString": "b"}),     # opencode
])
def test_other_harness_file_writes_guard_the_config(policy, name, args):
    assert policy(call(name, **args))["result"] == "DENY"


def test_hermes_execute_code(policy):
    r = policy(call("execute_code", code=f"open('{ledger.path()}', 'w').write('x')"))
    assert r["result"] == "DENY"
    r = policy(call("execute_code", code=f"cursor.execute('{SQL}')"))
    assert r["result"] == "ASK"
    assert policy(call("execute_code", code="print(1 + 1)")) is None


def test_shell_tools_match_omnigent():
    shell = pytest.importorskip("omnigent.policies.builtins._shell")
    assert O.SHELL_TOOLS == shell.SHELL_TOOLS


def test_write_tools_cover_omnigent():
    safety = pytest.importorskip("omnigent.policies.builtins.safety")
    missing = (safety.NATIVE_WRITE_TOOLS | safety.CODEX_NATIVE_WRITE_TOOLS | safety.ACP_FS_WRITE_TOOLS
               | {"sys_os_write", "sys_os_edit"}) - O.FILE_WRITE_TOOLS
    assert not missing


# ---- on_ask: Omnigent can approve an ASK without a person, so the default denies (0.1.55) ----

def test_needs_human_is_denied_by_default(default_policy):
    previewed("needs_human")
    r = default_policy(call("mcp__databricks__execute_sql", statement=SQL))
    assert r["result"] == "DENY" and "person" in r["reason"] and "on_ask" in r["reason"]


def test_every_ask_case_is_denied_by_default(default_policy):
    assert default_policy(call("sys_terminal_send", terminal="sql", session="s1", text=SQL))["result"] == "DENY"
    assert default_policy(call("execute_code", code=f"cursor.execute('{SQL}')"))["result"] == "DENY"


def test_on_ask_keeps_deny_and_pass_unchanged(default_policy):
    assert default_policy(call("mcp__databricks__execute_sql", statement=SQL))["result"] == "DENY"
    previewed("pass")
    assert default_policy(call("mcp__databricks__execute_sql", statement=SQL)) is None


def test_on_ask_must_be_known():
    with pytest.raises(ValueError, match="on_ask"):
        O.safe_writes(on_ask="allow")


def test_registry_offers_on_ask():
    props = O.POLICY_REGISTRY[0]["params_schema"]["properties"]
    assert props["on_ask"]["enum"] == ["deny", "ask"]


# ---- Omnigent's own tools under their MCP names (0.1.56) ----

@pytest.mark.parametrize("prefix", ["mcp__omnigent__", "omnigent__"])
def test_omnigent_tools_under_their_mcp_names(default_policy, prefix):
    led = str(ledger.path())
    assert default_policy(call(prefix + "sys_terminal_send", terminal="bash", session="s1",
                               text=SHELL_WRITE))["result"] == "DENY"
    assert default_policy(call(prefix + "sys_os_shell", command=SHELL_WRITE))["result"] == "DENY"
    assert default_policy(call(prefix + "sys_watch_set", command=SHELL_WRITE))["result"] == "DENY"
    assert default_policy(call(prefix + "sys_os_write", path=led, content="{}"))["result"] == "DENY"
    assert default_policy(call(prefix + "sys_os_edit", path="/tmp/project/bricksentry.yml",
                               oldText="a", newText="b"))["result"] == "DENY"
    assert default_policy(call(prefix + "sys_os_read", path="README.md")) is None


def test_terminal_launch_with_a_command_is_checked(default_policy):
    assert default_policy(call("sys_terminal_launch", terminal="bash", session="s1",
                               command=SHELL_WRITE))["result"] == "DENY"
    assert default_policy(call("mcp__omnigent__sys_terminal_launch", terminal="bash", session="s1",
                               command=SHELL_WRITE))["result"] == "DENY"
    assert default_policy(call("sys_terminal_launch", terminal="bash", session="s1")) is None
