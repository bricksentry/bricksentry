"""The Claude Code / Cursor plugin in plugins/bricksentry stays in step with the package."""

import filecmp
import json
from pathlib import Path

from bricksentry import __version__

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "bricksentry"


def _json(p: Path) -> dict:
    return json.loads(p.read_text())


def test_skill_copy_is_identical():
    # A plugin can't reference files outside its folder, so it carries a copy of the skill.
    # After editing skills/, run: cp -r skills plugins/bricksentry/
    cmp = filecmp.dircmp(ROOT / "skills", PLUGIN / "skills")

    def same(c: filecmp.dircmp) -> bool:
        return not (c.left_only or c.right_only or c.diff_files) and all(same(s) for s in c.subdirs.values())

    assert same(cmp), "plugins/bricksentry/skills differs from skills/: cp -r skills plugins/bricksentry/"


def test_versions_and_pins_match_the_release():
    for m in (PLUGIN / ".claude-plugin" / "plugin.json", PLUGIN / ".cursor-plugin" / "plugin.json"):
        d = _json(m)
        assert d["name"] == "bricksentry" and d["version"] == __version__, m
        assert d["license"] == "Apache-2.0"
    claude, cursor = _json(PLUGIN / ".mcp.json"), _json(PLUGIN / "mcp.json")
    assert claude == cursor
    server = claude["mcpServers"]["bricksentry"]
    assert server["command"] == "uvx"
    assert f"bricksentry[databricks,mcp]=={__version__}" in server["args"]
    assert server["args"][-2:] == ["bricksentry", "mcp"]


def test_marketplaces_point_at_the_plugin():
    for m in (ROOT / ".claude-plugin" / "marketplace.json", ROOT / ".cursor-plugin" / "marketplace.json"):
        d = _json(m)
        assert d["name"] == "bricksentry" and d["owner"]["name"]
        (entry,) = d["plugins"]
        assert entry["name"] == "bricksentry"
        assert (ROOT / entry["source"]).resolve() == PLUGIN.resolve()


def test_plugin_keeps_secrets_and_extras_out():
    text = "".join(p.read_text() for p in PLUGIN.rglob("*") if p.is_file())
    for bad in ("dapi", "token\":", "hooks.slack.com"):
        assert bad not in text
    # No executables or hooks: the plugin only adds a skill and the MCP server.
    for d in ("bin", "hooks", "agents", "commands"):
        assert not (PLUGIN / d).exists()
