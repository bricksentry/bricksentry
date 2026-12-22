"""The Claude Code / Cursor / Codex plugin in plugins/bricksentry stays in step with the package."""

import filecmp
import json
from pathlib import Path

from bricksentry import __version__

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugins" / "bricksentry"
MANIFESTS = [PLUGIN / d / "plugin.json" for d in (".claude-plugin", ".cursor-plugin", ".codex-plugin")]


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
    for m in MANIFESTS:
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


def test_codex_manifest_and_marketplace():
    d = _json(PLUGIN / ".codex-plugin" / "plugin.json")
    assert d["skills"] == "./skills/" and d["mcpServers"] == "./.mcp.json"
    ui = d["interface"]
    for f in ("displayName", "shortDescription", "developerName", "category"):
        assert ui[f], f
    assert len(ui["defaultPrompt"]) <= 3 and all(len(x) <= 128 for x in ui["defaultPrompt"])
    assert ui["websiteURL"].startswith("https://")
    m = _json(ROOT / ".agents" / "plugins" / "marketplace.json")
    (entry,) = m["plugins"]
    assert entry["name"] == "bricksentry" and entry["category"]
    assert entry["source"]["source"] == "local"
    assert (ROOT / entry["source"]["path"]).resolve() == PLUGIN.resolve()


def test_icon_is_bundled_and_referenced():
    icon = PLUGIN / "assets" / "icon.png"
    assert icon.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    refs = [
        _json(PLUGIN / ".claude-plugin" / "plugin.json")["icon"],
        _json(PLUGIN / ".cursor-plugin" / "plugin.json")["logo"],
        _json(PLUGIN / ".codex-plugin" / "plugin.json")["interface"]["logo"],
        _json(PLUGIN / ".codex-plugin" / "plugin.json")["interface"]["composerIcon"],
    ]
    assert all((PLUGIN / r).resolve() == icon.resolve() for r in refs)


def test_plugin_keeps_secrets_and_extras_out():
    text = "".join(p.read_text() for p in PLUGIN.rglob("*") if p.is_file() and p.suffix != ".png")
    for bad in ("dapi", "token\":", "hooks.slack.com"):
        assert bad not in text
    # No executables, agents or commands: the plugin adds a skill, the MCP server and one
    # PreToolUse hook (the bricksentry release itself, pinned), nothing else.
    for d in ("bin", "agents", "commands"):
        assert not (PLUGIN / d).exists()
    assert sorted(p.name for p in (PLUGIN / "hooks").iterdir()) == ["hooks.json"]


SKILL_PLUGIN = ROOT / "plugins" / "bricksentry-skill"


def test_skill_only_plugin_for_the_claude_directory():
    # Anthropic's directory takes local MCP servers only from Verified organizations, so
    # it lists this skill-only plugin; the full plugin stays in our own marketplace.
    # After editing skills/, run: cp -r skills plugins/bricksentry-skill/
    cmp = filecmp.dircmp(ROOT / "skills", SKILL_PLUGIN / "skills")

    def same(c: filecmp.dircmp) -> bool:
        return not (c.left_only or c.right_only or c.diff_files) and all(same(s) for s in c.subdirs.values())

    assert same(cmp), "plugins/bricksentry-skill/skills differs from skills/"
    d = _json(SKILL_PLUGIN / ".claude-plugin" / "plugin.json")
    assert d["version"] == __version__ and d["license"] == "Apache-2.0"
    assert (SKILL_PLUGIN / d["icon"]).read_bytes()[:4] == b"\x89PNG"
    # The directory refuses text that tells Claude or the user to add a server the plugin
    # doesn't declare: name the full plugin, never its install commands.
    readme = (SKILL_PLUGIN / "README.md").read_text()
    for bad in ("/plugin install", "marketplace add", "bricksentry mcp", "claude mcp add"):
        assert bad not in readme, bad
    # skill only: nothing that runs
    for name in (".mcp.json", "mcp.json", "hooks", "commands", "agents", "bin", "scripts"):
        assert not (SKILL_PLUGIN / name).exists(), name


def test_hook_is_pinned_to_the_release():
    d = _json(PLUGIN / "hooks" / "hooks.json")
    (entry,) = d["hooks"]["PreToolUse"]
    (h,) = entry["hooks"]
    assert h["type"] == "command" and h["command"] == "uvx"
    assert f"bricksentry[databricks]=={__version__}" in h["args"]
    assert h["args"][-3:] == ["bricksentry", "hook", "pre-tool-use"]
    import re

    for tool in ("Bash", "Write", "Edit", "mcp__databricks__execute_sql", "mcp__plugin_bricksentry_bricksentry__x"):
        assert re.search(entry["matcher"], tool), tool
    for tool in ("Read", "Grep", "WebFetch", "BashOutput"):
        assert not re.search(entry["matcher"], tool), tool


def test_skill_plugin_pins_every_install_to_the_release():
    # The directory reviewed the skill plugin with a pinned release: every `uvx --from`,
    # `pip install` or `%pip install` of bricksentry in it names this exact version.
    import re

    specs = []
    for f in SKILL_PLUGIN.rglob("*.md"):
        specs += re.findall(r'"(bricksentry\[[^\]]*\][^"]*)"', f.read_text())
    assert specs, "no install lines found"
    assert all(s.endswith(f"=={__version__}") for s in specs), specs
