# bricksentry plugin for Claude Code, Codex and Cursor

Checks every write to a Databricks table before it runs. The plugin adds two things to your coding agent:

- **The bricksentry MCP server**: `whats_downstream`, `rollback_plan`, `preview_write`, `assess_change`, `explain_diff` and `safe_to_ship`. `preview_write` runs a write on a disposable shallow clone, diffs it against production, checks Unity Catalog lineage and applies your policy. It never writes to production.
- **The `bricksentry-safe-write` skill**: teaches the agent to use them for every INSERT, MERGE, UPDATE or DELETE on an existing table, to pick the right key, and to follow the verdict (`pass`, `warn`, `needs_human`, `block`) exactly.

## Install

**Claude Code**

```
/plugin marketplace add bricksentry/bricksentry
/plugin install bricksentry@bricksentry
```

**Codex** (CLI or desktop app)

```
codex plugin marketplace add bricksentry/bricksentry
codex plugin add bricksentry@bricksentry
```

Start a new Codex session afterwards. `codex mcp list` should show `bricksentry`.

**Cursor**: add the marketplace from this repository (`bricksentry/bricksentry`) in Cursor's plugin settings, or copy this folder to `~/.cursor/plugins/local/bricksentry`, then reload the window.

## Set up (once per project)

1. **Install [uv](https://docs.astral.sh/uv/).** The plugin starts the server with `uvx`, which fetches the pinned bricksentry release by itself. If you'd rather use a `pip install "bricksentry[databricks,mcp]"`, change `uvx --from ... bricksentry mcp` in `.mcp.json` (Claude Code and Codex) or `mcp.json` (Cursor) to `bricksentry mcp`.
2. **Sign in to Databricks** the usual way: a profile in `~/.databrickscfg` (`databricks auth login`) or the `DATABRICKS_HOST` and `DATABRICKS_TOKEN` environment variables.
3. **Add a `bricksentry.yml` at the root of your project.** The server reads it from the folder your agent runs in. Create a starter with:

   ```bash
   uvx --from "bricksentry[databricks]" bricksentry init --policy agent-safe
   ```

   Then set `warehouse_id` (or the `DATABRICKS_WAREHOUSE_ID` environment variable), a `sandbox_schema` where clones may be created, and the key columns of the tables your agent will change. Listing those tables in `agent_tables` limits what the agent can check.

**Without a `bricksentry.yml`, the server checks nothing:** every tool answers "No bricksentry.yml found" until you start your agent from the folder that has one (or set `BRICKSENTRY_CONFIG` to its full path).

## If a check is slow or fails

- **The SQL warehouse was stopped.** bricksentry starts it and waits up to 5 minutes, then says so if it still isn't running. Starting it yourself in Databricks first makes the first check faster.
- **Every tool call answers within 10 minutes**, even when the warehouse is busy; a call that runs out of time decides nothing. Change the limit with the `BRICKSENTRY_TOOL_TIMEOUT` environment variable (seconds). For very large tables, set `sample_pct` in `bricksentry.yml`.
- **Codex:** the plugin gives the server 120 seconds to start and 900 seconds per tool call (Codex's own defaults are 10 and 60).

## Make the check mandatory

The skill loads when a request matches its description, which isn't a guarantee. To make the check a rule, add this line to your project's `CLAUDE.md` or `AGENTS.md` (or Cursor rules):

> Before any INSERT, MERGE, UPDATE or DELETE on an existing table, use the bricksentry-safe-write skill.

## More

- Docs: https://bricksentry.org/docs/agents
- Source, issues and changelog: https://github.com/bricksentry/bricksentry
- License: Apache-2.0
