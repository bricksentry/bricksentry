"""The bricksentry-safe-write Agent Skill stays valid and in step with the tools it names."""

import re
from pathlib import Path

from click.testing import CliRunner

from bricksentry import agent_tools
from bricksentry.cli import main
from bricksentry.mcp_server import tools

SKILL = Path(__file__).resolve().parents[1] / "skills" / "bricksentry-safe-write"


def _frontmatter(text: str) -> dict[str, str]:
    m = re.match(r"\A---\n(.*?)\n---\n", text, re.S)
    assert m, "SKILL.md must start with YAML frontmatter"
    return dict(line.split(": ", 1) for line in m.group(1).splitlines())


def test_frontmatter_follows_the_agent_skills_spec():
    fm = _frontmatter((SKILL / "SKILL.md").read_text())
    assert fm["name"] == SKILL.name  # the folder name and `name` must match
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", fm["name"]) and len(fm["name"]) <= 64
    assert 0 < len(fm["description"]) <= 1024 and "<" not in fm["description"]


def test_every_tool_the_skill_names_exists():
    text = (SKILL / "SKILL.md").read_text() + (SKILL / "references" / "setup.md").read_text()
    named = set(re.findall(r"`(whats_downstream|rollback_plan|preview_write|assess_change|explain_diff|safe_to_ship)", text))
    real = {t.__name__ for t in tools(False)}
    assert named and named <= real
    assert {"preview_write", "safe_to_ship", "rollback_plan", "whats_downstream"} <= named
    for name in named:
        assert callable(getattr(agent_tools, name))


def test_cli_commands_in_the_skill_exist():
    text = (SKILL / "SKILL.md").read_text() + (SKILL / "references" / "setup.md").read_text()
    cmds = set(re.findall(r"`bricksentry ([a-z][a-z-]+)", text)) | {c for block in re.findall(r"```[a-z]*\n(.*?)```", text, re.S)
                                                          for c in re.findall(r"(?m)^bricksentry ([a-z][a-z-]+)", block)}
    assert {"preview", "rollback", "impact", "check-last-change"} <= cmds
    # Anthropic's directory refuses a plugin whose text tells Claude or the user to start
    # an MCP server the plugin doesn't declare, so the skill never gives the server command.
    assert "mcp" not in cmds and "pip install \"bricksentry[databricks,mcp]\"" not in text
    for cmd in cmds:
        assert CliRunner().invoke(main, [cmd, "--help"]).exit_code == 0, cmd


def test_the_skill_loop_runs(sentry):
    agent_tools.set_sentry(sentry)
    try:
        assert "downstream" in agent_tools.whats_downstream("sales.orders")
        assert agent_tools.rollback_plan("sales.orders")["rollback_sql"]  # RESTORE on Delta; a note on DuckDB
        r = agent_tools.preview_write("UPDATE {{target}} SET status = 'shipped' WHERE order_id = 42", "sales.orders")
        d = agent_tools.safe_to_ship(r["id"])
        assert d["verdict"] in ("pass", "warn", "needs_human", "block") and d["next_step"]
        assert sentry.backend.scalar("SELECT COUNT(*) FROM sales.orders WHERE status = 'shipped' AND order_id = 42") == 0
    finally:
        agent_tools.set_sentry(None)
