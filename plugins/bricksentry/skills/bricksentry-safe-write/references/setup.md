# Reaching bricksentry

Use whichever is available. Check for MCP tools named `preview_write` and `safe_to_ship` first.

## 1. MCP tools (Claude Code, Cursor, Copilot, Codex, Agent Bricks)

If the bricksentry MCP server is connected, call its tools directly: `whats_downstream`,
`rollback_plan`, `preview_write`, `assess_change`, `explain_diff`, `safe_to_ship`.

A server started with `--read-only` (the default in the Databricks App template) leaves out
`preview_write`. Then you can plan and assess, but you can't preview a write: ask the user to
preview it, or to connect a server that allows previews.

Not connected? Don't set up a server yourself. Use the Python API or the command line below,
or tell the user that the bricksentry plugin (from the bricksentry repository) bundles the MCP
server with this skill; its setup is in the bricksentry docs.

## 2. Python in a Databricks notebook (Genie Code)

Install once per session, then restart Python in the next cell:

```python
%pip install "bricksentry[databricks]==0.1.58.dev2"
dbutils.library.restartPython()
```

Then:

```python
from bricksentry import Config, Bricksentry, agent_tools

sentry = Bricksentry(Config.from_dict({
    "backend": {"type": "databricks", "warehouse_id": "<sql-warehouse-id>"},
    "sandbox_schema": "<catalog>.bricksentry_sandbox",    # clones go here, then are dropped
    "tables": {"<catalog>.<schema>.<table>": {"keys": ["<key column>"]}},
    "lineage": {"type": "databricks"},
    "policy": "builtin:agent-safe",
}))
agent_tools.set_sentry(sentry)

agent_tools.whats_downstream("<catalog>.<schema>.<table>")
plan = agent_tools.rollback_plan("<catalog>.<schema>.<table>")
result = agent_tools.preview_write(
    "UPDATE {{target}} SET status = 'shipped' WHERE order_id = 42",
    "<catalog>.<schema>.<table>",
)
decision = agent_tools.safe_to_ship(result["id"])   # follow decision["next_step"]
```

Ask the user for the warehouse ID, the sandbox schema and the table's key columns if you don't
know them. Don't guess keys: a wrong key makes every row look changed. If the workspace already
has a `bricksentry.yml`, use `Config.load("<path>")` instead.

## 3. The command line

Run the release this skill was written for, pinned, with [uv](https://docs.astral.sh/uv/):
`uvx --from "bricksentry[databricks]==0.1.58.dev2" bricksentry <command>`, or install it once with
`pip install "bricksentry[databricks]==0.1.58.dev2"`. The commands below are shown without the prefix.

```bash
bricksentry impact main.sales.orders
bricksentry rollback main.sales.orders
bricksentry preview main.sales.orders \
  --sql "UPDATE {{target}} SET status = 'shipped' WHERE order_id = 42" \
  --format json --fail-on needs_human
bricksentry check-last-change main.sales.orders     # after a pipeline has already written
```

Exit codes: 0 below `--fail-on`, 1 at or above it, 2 for errors (treat 2 as "couldn't check",
never as safe).
