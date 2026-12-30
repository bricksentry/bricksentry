# bricksentry plugin for Claude Code, Codex and Cursor

Checks every write to a Databricks table before it runs. The plugin adds three things to your coding agent:

- **The bricksentry MCP server**: `whats_downstream`, `rollback_plan`, `preview_write`, `assess_change`, `explain_diff` and `safe_to_ship`. `preview_write` runs a write on a disposable shallow clone, diffs it against production, checks Unity Catalog lineage and applies your policy. It never writes to production.
- **The `bricksentry-safe-write` skill**: teaches the agent to use them for every INSERT, MERGE, UPDATE or DELETE on an existing table, to pick the right key, and to follow the verdict (`pass`, `warn`, `needs_human`, `block`) exactly.
- **A hook (Claude Code)** that makes the check mandatory: a SQL write to an existing table runs only if that exact statement was previewed and passed. See [Make the check mandatory](#make-the-check-mandatory).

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

## What the plugin runs and connects to

- **Runs:** `uvx --from "bricksentry[databricks,mcp]==<version>" bricksentry mcp`, which downloads the pinned [bricksentry](https://pypi.org/project/bricksentry/) release and its dependencies from PyPI the first time, then starts the MCP server locally over stdio. The source is this repository (Apache-2.0).
- **Reads:** `bricksentry.yml` and your policy file from the folder your agent runs in, and your Databricks sign-in (a `~/.databrickscfg` profile or `DATABRICKS_*` environment variables) through the Databricks SDK. The plugin never asks for or stores credentials itself.
- **Connects to:** only your own Databricks workspace, to run SQL on the warehouse you configure: table metadata, Unity Catalog lineage and tags, Delta history, and the preview clones in your `sandbox_schema`. If you configure Slack or Teams alerts in `bricksentry.yml`, it posts verdicts to those webhooks. Nothing is sent anywhere else, and there is no telemetry.
- **Writes:** disposable shallow clones in your `sandbox_schema`, dropped after each preview, and saved assessments under `~/.bricksentry/assessments` (unless `assessment_store: false`), plus one audit line per tool call in the server's log (stderr, which your agent app keeps). It never writes to the table being checked.
- **The hook (Claude Code):** runs `uvx --from "bricksentry[databricks]==<version>" bricksentry hook pre-tool-use` before Bash, file-edit and MCP tool calls. It reads the call, your `bricksentry.yml` and the preview ledger; for a matched write it may read the table's current Delta version on your warehouse. It sends nothing anywhere else.
- **The skill** only gives your agent instructions. It runs nothing by itself.

## Make the check mandatory

**In Claude Code, the plugin's hook does this for you.** Before any tool call runs SQL against Databricks (a SQL tool of an MCP server, or the `databricks` / `dbsqlcli` command line), the hook looks for a preview of that exact statement:

| What the hook finds | What happens |
|---|---|
| Not a write, a write to `sandbox_schema`, or a write that creates a new table | Nothing |
| A preview that got `pass` or `warn`, table unchanged since | Nothing; the verdict is added as context |
| A preview that got `needs_human` | Claude Code asks you to approve or refuse |
| A preview that got `block` | Denied, with the rules that fired |
| No preview, a different statement, or a preview over 30 minutes old | Denied: preview this exact statement first |
| The table changed since the preview | Denied: preview again. Maintenance commits that change no rows (`OPTIMIZE`, including Databricks auto-compaction, and `VACUUM`) don't count, on the table or its sources |
| A table the statement reads changed, was recreated or was dropped since the preview (a MERGE source, a join or subquery, and tables inside views and SQL functions) | Denied: preview again |
| A preview made by a bricksentry older than 0.1.39 | Denied: preview again |
| A table the statement reads that the preview couldn't pin down (a table function, a path, a version it couldn't read) | Claude Code asks you |
| The preview ran on another Databricks workspace | Denied: preview it on this one |
| The preview ran as another user | Claude Code asks you |
| DROP, TRUNCATE, ALTER, GRANT, REVOKE, VACUUM, RESTORE | Claude Code asks you |
| SQL it can't read, several statements, or a write in a shell command it can't take apart | Claude Code asks you |

The hook never approves anything Claude Code would otherwise ask about. Formatting doesn't matter (whitespace, comments, keyword case, backticks); any change to a value does. It does nothing in a folder without a `bricksentry.yml`, and you can tune it there:

```yaml
hook:
  enabled: true          # false turns it off for this project
  max_age_minutes: 30    # how long a preview stays valid
  check_version: true    # deny when the table changed since the preview
  check_identity: true   # deny a preview from another workspace, ask for another user
  check_sources: true    # deny when a table the statement reads changed since the preview
  check_governance: true # deny when the target's tags, masks, row filter or owner changed since
  sql_tools: []          # extra regexes for MCP tool names that run SQL
  skip_tools: []         # regexes for MCP tools whose SQL doesn't reach Databricks
```

Each preview is noted in `~/.bricksentry/previews.jsonl` (table names, versions, verdicts and counts, the Delta id and version of every table the statement reads, hashes of the views and functions in between, and on Databricks the workspace and user it ran as; never table values); the hook denies any attempt to edit that file.

**What the ledger is, and isn't:** it guards against an agent skipping the check, not against the person whose computer it is. The hook denies edits through Claude Code's file tools and shell commands that name the file, but anyone (or any program) running as you outside Claude Code can edit it, and an edited verdict would be trusted. Keep it in your home folder with its default permissions (0600), and use the permissions setup in the main README when you need a guarantee.

**One write, right away:** a shell command may run one SQL write, and before it only quick setup (`cd`, `export`, `echo`, `mkdir`, writing a file with `cat > f`). A second write, a repeat of the same write, anything that could wait (`sleep`, a script, a loop) or a write sent to the background is denied. The hook also reads the target's tags, column masks, row filter and owner again and denies when they changed since the preview, since those changes make no new table version.

**What version checks can't do:** they shrink the gap between the preview and the write to the moment between the hook's check and the write itself. A table can still change in that moment; nothing makes the check and the write one transaction. Writers that commit to the same tables all the time (streaming jobs, frequent MERGEs) make a preview go stale quickly, and the hook will ask you to preview again.

**SQL in files and pipes:** a SQL runner given a local file (`dbsqlcli -e update.sql`, `dbsqlcli -e - < update.sql`, `cat update.sql | dbsqlcli -e -`, `databricks api post /api/2.0/sql/statements --json @req.json`) has that file read and checked like SQL written in the command; a file with no write runs without a prompt. SQL piped in from another program (`python gen.py | dbsqlcli -e -`), printed by a subshell (`-e "$(...)"`), or in a file the hook can't read asks.

**What it can't see:** SQL run from a script (`bash update.sh`, `python3 update.py`), a Python file or notebook (`spark.sql`), or SQL hidden in an unusual field of an MCP tool it doesn't recognise (a SQL write in the `statement`, `sql` or `query` field of such a tool asks, naming the tool, so you can add it to `hook.sql_tools` or `hook.skip_tools`). For a guarantee, also give the agent's Databricks identity no write access to production tables, as the main README describes under "Agents can't write to production".

**Codex and Cursor** don't run this hook. There, and as a second line in Claude Code, add this to your project's `CLAUDE.md` or `AGENTS.md` (or Cursor rules):

> Before any INSERT, MERGE, UPDATE or DELETE on an existing table, use the bricksentry-safe-write skill.

## More

- Docs: https://bricksentry.org/docs/agents
- Source, issues and changelog: https://github.com/bricksentry/bricksentry
- License: Apache-2.0
