# bricksentry

<!-- mcp-name: io.github.bricksentry/bricksentry -->

[![PyPI](https://img.shields.io/pypi/v/bricksentry)](https://pypi.org/project/bricksentry/) [![Python](https://img.shields.io/pypi/pyversions/bricksentry)](https://pypi.org/project/bricksentry/) [![Tests](https://github.com/bricksentry/bricksentry/actions/workflows/ci.yml/badge.svg)](https://github.com/bricksentry/bricksentry/actions/workflows/ci.yml) [![Lint](https://github.com/bricksentry/bricksentry/actions/workflows/lint.yml/badge.svg)](https://github.com/bricksentry/bricksentry/actions/workflows/lint.yml) [![Coverage](https://img.shields.io/badge/coverage-%E2%89%A575%25%20enforced-brightgreen)](https://github.com/bricksentry/bricksentry/actions/workflows/ci.yml) [![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE) [![Status](https://img.shields.io/badge/status-public%20beta-orange)](#project-status-public-beta)

***See what a data change does before it ships.***

A pipeline change or an AI agent's MERGE can look right, pass every test and still quietly duplicate or drop rows. bricksentry checks the data itself before the change reaches production: it compares the rows the change would produce with what's there now, shows what's downstream in Unity Catalog lineage, and gives a verdict from your own policy: **pass**, **warn**, **needs a human**, or **block**.

- **Real data, not a guess.** Agent previews run the statement on a disposable shallow clone; PR checks compare the tables your branch built. Rows added, removed and changed, column by column, exact to the row.
- **Fails closed.** If something can't be verified (a failed diff, a masked column, a table rewritten mid-check), it asks a human. It never treats "couldn't check" as a pass.
- **Agents see counts, never values,** and only for the tables you allow, including tables reached through views and SQL functions.
- **Fits how you work:** a GitHub PR check, a Databricks job task, a CLI, Python, or an MCP server for AI agents (with token auth over the network). Rollback plans come with every verdict.

*Public beta: tested in [ten adversarial rounds](VALIDATION.md) with every finding fixed and published, then on Databricks Premium at 1 billion rows and, by outside testers, at up to 10 billion rows and in independent adversarial reviews of releases 0.1.43 to 0.1.51.*

**[Try it in 30 seconds](#1-try-it-in-30-seconds-on-your-laptop)** · **[Check every change on Databricks](#2-check-every-change-to-your-tables-on-databricks)** · **[Docs: bricksentry.org](https://bricksentry.org)** · **[Validated live: what we tested and found](VALIDATION.md)** · **[LinkedIn](https://www.linkedin.com/company/bricksentry-org/)**

Built by Brahma Reddy, Databricks Champion. Open source under Apache-2.0.

*Why the name?* Bricks plus entry. Your tables and pipelines are the bricks of the lakehouse, and every change to them is an entry. bricksentry checks each entry, reports what it does, and stands guard before it lands.

## Three steps, each on more real data

### 1. Try it in 30 seconds, on your laptop

```bash
uvx --from "bricksentry[duckdb]" bricksentry demo
```

(Or `pip install "bricksentry[duckdb]"` and then `bricksentry demo`. In a Databricks or Jupyter notebook, run `%pip install "bricksentry[duckdb]"` in one cell, then `from bricksentry.demo import run_demo; run_demo()` in the next; on Databricks, add `dbutils.library.restartPython()` after the install.) No Databricks account and nothing leaves your machine: it runs on a 20,000-row revenue table in local DuckDB. An AI agent previews a DELETE on a clone (production untouched), gets its pull request **blocked** for a join that duplicates 40 orders, fixes it, and is routed to the owners of a certified table downstream. Then a nightly pipeline commits a bad MERGE anyway: bricksentry finds it in the table history, skips the OPTIMIZE after it, **blocks** it for 25 duplicate keys, prints the `RESTORE` and applies it.

![bricksentry demo: an agent's change is previewed, blocked, fixed and routed to the owners; then a bad pipeline commit is caught from table history and undone](https://raw.githubusercontent.com/bricksentry/bricksentry/main/docs/images/demo.png)

### 2. Check every change to your tables, on Databricks

```bash
databricks bundle init https://github.com/bricksentry/bricksentry --template-dir templates/job-check
cd bricksentry_check && databricks bundle deploy
databricks bundle run bricksentry_demo     # optional: see a block on a demo table in about 2 minutes
```

One command and a few prompts give you a serverless job that runs after every commit to the tables you pick: the same check as the demo's last step, on your data, with the `RESTORE` that undoes a bad change and an optional Slack alert. The optional demo job writes a known-bad MERGE to a demo table in your scratch schema and checks it, so your first run ends red with a block. [Details below](#check-every-pipeline-run-automatically-asset-bundle).

### 3. Stop bad changes before anything reads them

Put the check inside your pipeline job, right after the task that writes the table: a `block` fails that task and the tasks downstream don't run. Or run it on pull requests with the [GitHub Action](#for-data-engineers-cli-and-ci), and give AI agents the same checks through the [MCP server](#for-ai-agents-the-mcp-server).

## Run it in your Databricks workspace

### What did your last pipeline run do? (10 minutes, read-only)

> **Check-my-table notebook:** in your workspace, go to **Workspace → Import → URL** and paste
> `https://raw.githubusercontent.com/bricksentry/bricksentry/main/examples/databricks/bricksentry_check_my_table.py`

Point the [check-my-table notebook](examples/databricks/bricksentry_check_my_table.py) at a Delta table your pipeline writes to. It finds the latest data change in the table's history (a WRITE, MERGE, UPDATE or DELETE), compares it with the version before, and shows the verdict a reviewer would have seen before that change shipped: rows added, removed and changed, duplicate keys, totals that moved, what depends on the table, and the `RESTORE` command to undo it. Your table is only read; the comparison uses two shallow clones in a scratch schema, dropped at the end.

If it shows you something, please [share what it found](https://github.com/bricksentry/bricksentry/issues/new?template=it_caught_this.yml) (no table names needed). Real results decide what gets built next.

### Check every pipeline run automatically (Asset Bundle)

```bash
databricks bundle init https://github.com/bricksentry/bricksentry --template-dir templates/job-check
cd bricksentry_check && databricks bundle deploy -t prod
```

Answer a few prompts (tables to watch, key columns if they have no primary key, SQL warehouse, scratch schema, whether to add the demo job, policy, optional Slack webhook secret). You get a serverless job with a **table update trigger**: whenever a watched table changes, it checks the change, sends the alert and logs the `RESTORE` that undoes it. To stop downstream tasks when a change is bad, add the same check as a task inside your pipeline job, right after the write (the generated README shows the YAML): with `--since {{job.start_time.iso_datetime}}` it checks everything the run wrote, and a `block` verdict fails the task so the tasks after it don't run.

From the command line, the same check is one command:

```bash
bricksentry check-last-change main.sales.orders                 # newest data change vs the version before
bricksentry check-last-change main.sales.orders --version 42    # a specific version
bricksentry check-last-change main.sales.orders --since 2026-11-11T09:00:00Z --fail-on needs_human
```

Keys come from `bricksentry.yml`, `--key`, or the table's `PRIMARY KEY` constraint. OPTIMIZE and VACUUM commits are skipped because they don't change data. With `--since`, the first and last versions are compared as one change, and every version in between (up to 20) is also checked for duplicate and NULL keys, row count and the totals of measure columns. If one was worse than both ends of the window (more duplicate or NULL keys than before the run, more than 1% fewer rows than either end, or a total more than 5% outside the range of the two ends), the check asks a human (rule `intermediate-versions`), even when the final table is clean. If data changes landed after the version you check, the output warns you right above the `RESTORE`, because restoring would undo them too. Acting on an alert later? Run `check-last-change --version N` again first: it lists anything written since.

### Gate a scheduled write before it runs

`check-last-change` looks at a write after it lands. To stop a scheduled write *before* it touches the table, make the [pre-write gate notebook](examples/databricks/bricksentry_prewrite_gate.py) the job's write task: it previews the statement on a shallow clone, runs it on the real table only on `pass` or `warn` (and only if the table hasn't changed since the preview), and fails the task on `needs_human` or `block`, so the tasks after it don't run. It adds about the time of one diff to the run.

A verdict is not a lock: another job can write between the check and the write. Write with `MERGE` (Delta rejects a second concurrent `MERGE` with a write conflict, but two `INSERT`s both land), let one job write to each table, rerun the whole job after a conflict so it gets a new preview, and keep `check-last-change` after the write.

### Every feature on an HR pipeline

> **HR walkthrough notebook:** Workspace → Import → URL →
> `https://raw.githubusercontent.com/bricksentry/bricksentry/main/examples/databricks/bricksentry_hr_walkthrough.py`

The [HR walkthrough](examples/databricks/bricksentry_hr_walkthrough.py) builds a 200,000-row employee table (tagged pii) feeding a certified pay summary, then shows everything bricksentry does on it: table and column blast radius, two pull requests (one risky, one broken), every rule, an agent's write previewed on a clone with dangerous SQL refused, the PR report, column-level policies, sampling that can't hide a duplicate, lineage from config, alerts and the MCP tools. It removes everything it created at the end. First run on a live workspace by Genie, an AI agent in Databricks, in November 2026.

### Guided tour on demo data

> **Databricks quickstart notebook:** in your workspace, go to **Workspace → Import → URL** and paste
> `https://raw.githubusercontent.com/bricksentry/bricksentry/main/examples/databricks/bricksentry_quickstart.py`

The [quickstart notebook](examples/databricks/bricksentry_quickstart.py) creates a small demo table in a schema you choose and runs the same loop on Databricks: Unity Catalog blast radius, a real `RESTORE` rollback plan, a preview on a shallow clone, a blocked pull request and the fix. Then it checks one of your own tables, read-only, and cleans up after itself.

You need a SQL warehouse, `CREATE TABLE` on the schema you pick, and `SELECT` on `system.access.table_lineage` for the blast radius. A Jupyter copy is in [`bricksentry_quickstart.ipynb`](examples/databricks/bricksentry_quickstart.ipynb).

**The CLI inside a notebook.** In a Databricks notebook, use the Python API (`Bricksentry(Config.from_dict({...}))` or `Bricksentry()` with a `bricksentry.yml`, `bricksentry.agent_tools`, `bricksentry.report.to_markdown`). A `%sh` cell runs a separate shell that doesn't get the notebook's Databricks sign-in, so `bricksentry` commands there fail to authenticate. If you need the CLI there, give that shell its own sign-in first (`DATABRICKS_HOST` and `DATABRICKS_TOKEN`, ideally from a secret scope), or run the CLI from your own computer or a job.

## What it does

Before a change reaches production, bricksentry answers three questions, in a
pull-request comment for humans and in structured JSON for agents:

1. **What does it do to the data?** A key-based data diff: added, removed and changed rows, schema changes, per-column changes, numeric totals, signed changes per numeric column (rows up and down, and by how much, so money moved between rows shows even when the total doesn't move), duplicate keys, and *where* the change is concentrated ("100% of affected rows are region = APAC").
2. **Who gets hurt?** The downstream blast radius from Unity Catalog lineage: tables, jobs, notebooks, Lakeflow pipelines, dashboards and queries, with owners and tags. Down to the column: which columns the change touched, whether they are tagged (for example `pii`), and which downstream columns they feed.
3. **Is it safe, and how do I undo it?** A deterministic policy verdict (`pass` · `warn` · `needs_human` · `block`) and the exact `RESTORE TABLE … VERSION AS OF n` rollback.

For your Databricks workspace:

```bash
pip install "bricksentry[databricks,mcp]"
bricksentry init        # writes bricksentry.yml and policy.yml
```

## Why it exists

AI now writes much of our pipeline code, and checking what that code does to the data hasn't kept up. Code review can't see a silent 3% revenue shift or a join that fans out. The tools that do catch this mostly cover dbt, or need a paid platform. Most Databricks work is PySpark notebooks, Jobs and Lakeflow pipelines, and bricksentry is built for that work:

- **Unity Catalog runtime lineage**, not SQL parsing, so PySpark notebooks and jobs are included.
- **SQL pushdown**: all diffing runs on your SQL warehouse, so no Spark session is needed and calls stay cheap enough for an agent loop.
- **One engine, three faces**: CLI and GitHub Action · Python API · MCP server.

## For AI agents: the MCP server

[![bricksentry/bricksentry MCP server](https://glama.ai/mcp/servers/bricksentry/bricksentry/badges/score.svg)](https://glama.ai/mcp/servers/bricksentry/bricksentry)

The MCP server is listed on [Glama](https://glama.ai/mcp/servers/bricksentry/bricksentry), where you can browse its tools, check their quality score and try the server in the [MCP Inspector](https://glama.ai/mcp/inspector) before installing.

The quickest way to connect an agent is the `bricksentry-mcp` package, which installs bricksentry with its MCP and Databricks extras. With [uv](https://docs.astral.sh/uv/) there is nothing to install first:

```bash
# Claude Code
claude mcp add bricksentry -- uvx bricksentry-mcp --config /full/path/to/bricksentry.yml
```

```json
{
  "mcpServers": {
    "bricksentry": {
      "command": "uvx",
      "args": ["bricksentry-mcp", "--config", "/full/path/to/bricksentry.yml"]
    }
  }
}
```

The JSON works for the Claude desktop app, Cursor and other MCP clients. Use a **full path** to `bricksentry.yml`, because clients start the server from their own working folder. If an app can't find `uvx`, use its full path (`which uvx`). To share the setup through a repo, `claude mcp add -s project ...` writes it to `.mcp.json`; a relative path then works when Claude Code starts from the repo root. No config yet? `uvx --from bricksentry bricksentry init` writes a starter one.

Already installed bricksentry with pip? `pip install "bricksentry[mcp,databricks]"` and run `bricksentry mcp --config /full/path/to/bricksentry.yml` instead. Add `--transport streamable-http` for remote agents. Over HTTP the server listens on 127.0.0.1; to listen on any other address, set `BRICKSENTRY_MCP_TOKEN` and have clients send `Authorization: Bearer <token>` (it refuses to start otherwise). Databricks Apps needs no token, because its sign-in is in front.

bricksentry is listed in the [official MCP Registry](https://registry.modelcontextprotocol.io/v0/servers?search=io.github.bricksentry/bricksentry) as `io.github.bricksentry/bricksentry`.

| Tool | What the agent gets |
|---|---|
| `whats_downstream(table, depth, columns?)` | Downstream assets with owners and tags. Call it *before* editing. Pass the columns you'll change to see the downstream columns they feed and their tags. |
| `rollback_plan(table)` | The restore SQL. Capture it *before* changing anything. |
| `preview_write(sql, target, keys?, expect?)` | Runs one write against a **disposable shallow clone**, never production, and returns the diff plus verdict. `expect` (e.g. `{"changed": 2}`) states the rows the agent means to touch; a different count fires `unexpected-row-count`. |
| `assess_change(tables, candidates?, pr?)` | Diffs prod vs. the candidate built by your change, plus lineage and policy. Returns a verdict and an `id`. |
| `explain_diff(assessment_id or table)` | Plain-English summary. |
| `safe_to_ship(assessment_id)` | `safe_to_ship`, the reasons, and an explicit `next_step` to follow. |

Designed for agents:

- **The verdict never comes from an LLM.** Rules in `policy.yml` decide, so the same change always gets the same answer.
- **Read-only by default.** Only `preview_write` writes, and only to a sandbox clone. It accepts a single INSERT / MERGE / UPDATE / DELETE / CREATE OR REPLACE whose target must be the clone, and it refuses DROP, TRUNCATE, ALTER, GRANT and multiple statements. Comments before the statement are fine, and so are columns named like keywords when quoted (`` `drop` ``). Write the target as its full name (`main.sales.orders`) or `{{target}}`; a table name or `{{target}}` inside a quoted value is left as data. A write wrapped in a CTE (`WITH ... INSERT`) is refused: put the CTE in the statement's `SELECT` instead. To preview a rollback, read the target's own history: `INSERT OVERWRITE {{target}} SELECT * FROM main.sales.orders VERSION AS OF 41` (or `{{target}} VERSION AS OF 41`, or `TIMESTAMP AS OF`). That read stays on the production table, which is only read, and the write goes to the clone.
- **Errors come back as `{"error": ...}`**, so agents can recover instead of crashing.
- **Bounded cost:** hash sampling of keys (`sample_pct`, with a new random salt for every diff so the sample can't be predicted), capped samples, and lineage limited by depth and lookback window. The sample is guarded on the whole table: if the sample shows no change but a full-table checksum differs, or the full tables have new duplicate or NULL keys the sample didn't show, or a row-count change the sample doesn't account for, the diff re-runs on every row. A sample is still a sample: small value changes outside it are estimated, not counted, so use an exact diff where every row matters.
- **Assessments are saved** as JSON (default `~/.bricksentry/assessments`), so `explain_diff` and `safe_to_ship` work from another process or a fresh `Bricksentry`.

### What an agent can learn about your data

bricksentry usually runs with more read access than the agent that calls it, so the tools are built so an agent never sees production *values*:

| Tool | What the agent gets | What it never gets |
|---|---|---|
| `whats_downstream`, `rollback_plan` | Table and column names, owners, tags, versions | Any row data |
| `preview_write`, `assess_change` | Row counts (added, removed, changed), changed columns, schema changes, null counts, duplicate keys, total changes as a percentage (one decimal), the verdict and rule reasons | Example values (before or after), absolute totals, segment values, quoted values in engine errors |
| `explain_diff`, `safe_to_ship` | The same, as text | The same |

The new value is hidden too, because an agent can write `SET note = ssn` and read its own "new" value. Humans keep the detail: the CLI, the Python API and the pull-request report show example values, except in tables or columns tagged `pii`, whose values a report never shows.

**Counts can still leak information.** An agent could preview `DELETE ... WHERE ssn LIKE '1%'` and read the number of removed rows, then narrow it down. No masking stops that, so list the tables agents may use:

```yaml
agent_tables: ["main.sales_dev.*", "main.sales.orders"]   # globs, any case; others are refused
```

The list covers every table an agent touches: the target, every table its statement reads (subqueries, joins, CTEs, `MERGE ... USING`), and any candidate it names. Statements that can't be checked by name are refused: table functions such as `table_changes()` or `read_files()`, `IDENTIFIER(...)`, path-based tables and SQL that doesn't parse. Write full names (`main.sales.orders`) when your patterns have three parts. Sources count too: for an agent to preview `MERGE INTO {{target}} USING main.sales.updates ...`, list `main.sales.updates` (or a pattern covering it) as well; a source left off the list, or written without its catalog, is refused. Views and SQL functions are checked through their definitions: bricksentry reads each view's query and each SQL function's body from Unity Catalog (`system.information_schema`) and holds every table inside them to the list too, recursively. A view or function whose definition can't be read is refused, and so is every agent preview if the catalog can't be read at all. A listed view over an unlisted table counts as the unlisted table. On Databricks, the statement's query plan (`EXPLAIN`, which runs nothing) is a second opinion: an unlisted table in it means refusal, but because plan formats vary on serverless, a plan that can't be read doesn't block anything. Without `agent_tables`, agents can check any table bricksentry can read.

**Metadata is data, not instructions.** Tag names and values and owners reach agents only when short and plain (`pii`, `true`, `finance-team`); longer or free text, which anyone who can tag a table could write, shows as `[text hidden: N chars]`. Policies still see the full tags. Run the MCP server under an identity that can read only what the agent should. Every agent `assess_change` and `preview_write`, refused or not, is logged to `bricksentry.audit` and to `audit.jsonl` in the assessment store (time, actor, tables, verdict, row counts), so a run of small probing previews is visible.

The same tools are plain Python functions in `bricksentry.agent_tools`, so you can use them from LangGraph, the OpenAI Agents SDK or the Databricks Agent Framework without MCP.

To watch the whole loop, run `bricksentry demo` (see the top of this page). `bricksentry demo --report report.md` also writes the pull-request comment a reviewer would see.

### Host it in your workspace (Databricks Apps)

Run the MCP server as a Databricks App so every agent in your workspace can reach it over HTTPS, with no tokens to manage: it runs as the app's service principal, and Unity Catalog grants decide what it can read. [`deploy/databricks-app`](deploy/databricks-app) is a ready app (`app.yaml`, an Asset Bundle, the grants) that deploys with two commands:

```bash
databricks bundle deploy --var warehouse_id=<your-sql-warehouse-id>
databricks bundle run bricksentry_mcp
```

Agents connect to `https://<app-url>/mcp`. The kit starts the server with `--read-only`, which leaves out `preview_write`, so the app never writes. On any other host, `bricksentry mcp --transport streamable-http --port 8000` serves the same endpoint (on 127.0.0.1 unless you pass `--host`). To run it isolated, use the container image in [`deploy/container`](deploy/container/Dockerfile): non-root, config mounted read-only. [SECURITY.md](SECURITY.md) explains what bricksentry may reach over the network. Unity Catalog *MCP Services* are for servers hosted outside Databricks, so a Databricks App is the recommended way to run bricksentry inside it; see the [kit's README](deploy/databricks-app/README.md).

### One install for Claude Code, Codex and Cursor (plugin)

The [bricksentry plugin](plugins/bricksentry) bundles the MCP server and the Agent Skill below, so an agent gets both the tools and the habit in one step:

```
/plugin marketplace add bricksentry/bricksentry
/plugin install bricksentry@bricksentry
```

In Codex: `codex plugin marketplace add bricksentry/bricksentry`, then `codex plugin add bricksentry@bricksentry`. In Cursor, add the marketplace from this repository in the plugin settings. The plugin starts the pinned bricksentry release with [`uvx`](https://docs.astral.sh/uv/) and reads `bricksentry.yml` from your project; see the [plugin README](plugins/bricksentry/README.md) for the three setup steps.

### Teach your coding agent the habit (Agent Skill)

[`skills/bricksentry-safe-write`](skills/bricksentry-safe-write/SKILL.md) is an [Agent Skill](https://agentskills.io): a short instruction file that tells an agent to check every write to a production table with bricksentry first. It plans with `whats_downstream`, keeps the `rollback_plan`, previews with `preview_write`, and follows `safe_to_ship` exactly: it stops on `needs_human` and `block`, and never treats an error as a pass. The same folder works in any agent that supports Agent Skills. Copy it into the agent's skills folder:

| Agent | Folder |
|---|---|
| Genie Code (Agent mode) | `/Workspace/.assistant/skills/` for everyone in the workspace, or `/Users/<you>/.assistant/skills/` for yourself |
| Claude Code | `.claude/skills/` in your project, or `~/.claude/skills/` |
| Codex | `.agents/skills/` |
| Other agents | Their skills folder; the format is the same |

An agent loads a skill when your request matches its description, so it isn't a hard rule: a general SQL skill can be picked instead. To make the check mandatory, add one line to the agent's always-on instructions (Genie Code custom instructions, `CLAUDE.md`, `AGENTS.md`): *Before any INSERT, MERGE, UPDATE or DELETE on an existing table, use the bricksentry-safe-write skill.*

The agent also needs a way to run the checks: the MCP server above, or, in a Databricks notebook, the Python functions in `bricksentry.agent_tools` ([setup](skills/bricksentry-safe-write/references/setup.md)).

**From the Claude directory.** The same skill is listed in Anthropic's Claude directory as **bricksentry safe write**, for Claude Code, Cowork and the Claude apps ([plugin](plugins/bricksentry-skill)). It is the skill alone: every install line in it is pinned to the release it was reviewed with, and it has no MCP server or hook. An agent can still skip a skill, so to make the check mandatory in Claude Code, install the full plugin below instead, which adds the hook.

### Make the check mandatory in Claude Code (hook)

A skill and an instruction are still the agent's choice. The plugin also installs a Claude Code **PreToolUse hook** (`bricksentry hook pre-tool-use`) that runs before every Bash, file-edit and MCP tool call. When the call runs SQL against Databricks and the SQL writes to an existing table, the hook looks for a `preview_write` of that exact statement in the last 30 minutes, run on the same Databricks workspace (a preview from another workspace is denied; one run as another user makes it ask): `pass` or `warn` lets it run if the table and every table the statement reads (MERGE sources, joins, subqueries, and tables inside views and SQL functions) are unchanged since the preview (maintenance such as `OPTIMIZE`, auto-compaction or `VACUUM` doesn't count as a change) and the table's tags, masks, row filter and owner are the same, `needs_human` makes Claude Code ask you, `block` or no preview denies it, and anything it can't read is sent to you. A shell command may run one write, with nothing that can wait before it. It never approves anything by itself, and it doesn't let the agent edit `bricksentry.yml` or the preview ledger. Version checks narrow the gap between the preview and the write; they don't make the two one transaction, so a table can still change in the moment between the hook's check and the write. The ledger keeps only recent previews: once it passes 1,000 entries it keeps the newest 500, so a preview stops matching after about 500 to 1,000 newer previews have been recorded, even inside the 30 minutes; preview it again. Details and settings are in the [plugin README](plugins/bricksentry/README.md#make-the-check-mandatory).

### The same check for agents run by Omnigent (experimental)

[Omnigent](https://github.com/omnigent-ai/omnigent) runs Claude Code, Codex, Cursor and other agents behind one policy layer. `bricksentry.integrations.omnigent.safe_writes` is that hook as an Omnigent policy: no preview or a `block` is `DENY`, and so are `needs_human` and errors (Omnigent can approve an `ASK` without a person; set `on_ask: ask` only where a person answers every approval). A passing preview gives no opinion, so it never loosens another policy. Add it to the agent YAML with the folder that holds `bricksentry.yml`:

```yaml
policies:
  bricksentry_safe_writes:
    type: function
    handler: bricksentry.integrations.omnigent.safe_writes
    factory_params:
      project_dir: /path/to/project
```

Omnigent checks tool calls where the agent runs and again on its server when a policy asks, so install bricksentry and give it `bricksentry.yml`, the preview ledger and the Databricks sign-in in both places. Setup, the server's `policy_modules` line and limits: [docs/omnigent.md](docs/omnigent.md). Experimental: not covered by [COMPATIBILITY.md](COMPATIBILITY.md) yet.

### Agents can't write to production (the recommended setup)

A hook inside the agent covers everyday work, but an agent can always run SQL some way the hook doesn't see (a Python file, a notebook, a tool it doesn't know). The only guarantee is permissions:

1. Give the agent its own Databricks identity (a service principal, or a separate user) with `SELECT` on the production tables it needs and `CREATE TABLE` on `sandbox_schema` only: no `MODIFY` on production. bricksentry's checks need nothing more (see [Permissions](#permissions-needed-on-databricks)).
2. The agent previews its change with `preview_write` and hands over the statement or a pull request.
3. The change reaches production through a path you control: a person runs the previewed statement, or a pull request check (`bricksentry assess` in CI) and a job with write access apply it on `pass`.

Then a missed check can't become a production change: the worst an agent can do is write to its sandbox.

## For data engineers: CLI and CI

```bash
bricksentry init                                        # starter bricksentry.yml + policy.yml
bricksentry init --policy finance                       # ...or start from a policy template
bricksentry policies                                    # list the policy templates
bricksentry impact main.sales.orders                    # blast radius
bricksentry diff main.sales.orders main.sales_pr_42.orders
bricksentry preview main.sales.orders --sql "MERGE INTO {{target}} t USING updates u ON t.order_id = u.order_id WHEN MATCHED THEN UPDATE SET *"
bricksentry preview main.sales.orders --sql "UPDATE {{target}} SET status = 'shipped' WHERE order_id IN (101, 202)" --expect-changed 2
bricksentry assess --from-git origin/main --pr 42 --format markdown --fail-on needs_human
bricksentry rollback main.sales.orders
bricksentry check-last-change main.sales.orders             # the change a pipeline already made
bricksentry cleanup                                         # drop clones left by a run that was killed
```

Every clone is dropped when its run ends, even on Ctrl-C; only a run that is killed outright can leave one behind. `cleanup` lists clones older than 6 hours in `sandbox_schema` (or `--scratch-schema`) and asks before dropping them. It only matches bricksentry's own clone names (`TABLE__preview_xxxxxxxx`, `bs_check_TABLE_vN_xxxxxxxx`), never your tables. If the scratch schema doesn't exist, bricksentry creates it and says so.

Exit codes: `0` below `--fail-on`, `1` at or above it, `2` for configuration errors.

**In GitHub Actions.** Build your PR's version of the pipeline into a per-PR schema (for example with a Databricks Asset Bundle `ci` target), then add:

```yaml
- run: pip install "bricksentry[databricks]"
- run: >
    bricksentry assess
    --from-git origin/${{ github.base_ref }}
    --pr ${{ github.event.pull_request.number }}
    --comment --output bricksentry-report.md
    --fail-on needs_human
  env:
    GITHUB_TOKEN: ${{ github.token }}
    DATABRICKS_HOST: ${{ secrets.DATABRICKS_HOST }}
    DATABRICKS_CLIENT_ID: ${{ secrets.DATABRICKS_CLIENT_ID }}
    DATABRICKS_CLIENT_SECRET: ${{ secrets.DATABRICKS_CLIENT_SECRET }}
    DATABRICKS_WAREHOUSE_ID: ${{ secrets.DATABRICKS_WAREHOUSE_ID }}
```

It detects changed tables from the files in the PR and posts or updates one PR comment, like this one for the demo's fan-out bug:

![A bricksentry pull-request comment: blocked for 40 duplicate keys, with the data diff and blast radius](https://raw.githubusercontent.com/bricksentry/bricksentry/main/docs/images/pr-comment.png)

Check out with `fetch-depth: 0` and give the job `pull-requests: write` permission.

Or use the bundled GitHub Action, which also writes the report to the job summary:

```yaml
- uses: bricksentry/bricksentry@v0.1.58.dev2
  with:
    config: bricksentry.yml
    fail-on: needs_human
    version: "==0.1.58.dev2"    # optional: pin the package too (empty installs the latest)
```

A complete workflow you can copy to `.github/workflows/bricksentry.yml`:

```yaml
name: bricksentry
on: pull_request

permissions:
  contents: read
  pull-requests: write

jobs:
  check-data:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      # Build this PR's version of your pipeline into a per-PR schema first,
      # for example: databricks bundle deploy -t ci && databricks bundle run -t ci
      - uses: bricksentry/bricksentry@v0.1.58.dev2
        with:
          config: bricksentry.yml
          fail-on: needs_human
          slack-webhook: ${{ secrets.SLACK_WEBHOOK_URL }}    # optional
          teams-webhook: ${{ secrets.TEAMS_WEBHOOK_URL }}    # optional
        env:
          DATABRICKS_HOST: ${{ secrets.DATABRICKS_HOST }}
          DATABRICKS_CLIENT_ID: ${{ secrets.DATABRICKS_CLIENT_ID }}
          DATABRICKS_CLIENT_SECRET: ${{ secrets.DATABRICKS_CLIENT_SECRET }}
          DATABRICKS_WAREHOUSE_ID: ${{ secrets.DATABRICKS_WAREHOUSE_ID }}
```

To make the check binding, mark this job as a required status check in your branch protection rules. Then a `needs_human` or `block` verdict stops the merge, whatever the author or an agent decides.

### Alerts in Slack and Teams

When the verdict is `needs_human` or worse, bricksentry can post a short alert: the verdict, the rules that fired, who should review, and a link back to where the check ran.

```yaml
# bricksentry.yml
notify:
  on: needs_human                         # alert at this verdict or worse
  slack_webhook: env:SLACK_WEBHOOK_URL    # Slack incoming webhook
  teams_webhook: env:TEAMS_WEBHOOK_URL    # Teams Workflows "webhook request" URL
  mentions:                               # optional: @-mention reviewers in Slack
    finance-analytics: S0123ABCD          # a user group id (starts with S)
    jane@acme.com: U0456EFGH              # a member id (starts with U)
```

Then check the setup with one command. It sends a clearly labelled sample alert and reads no tables:

```bash
bricksentry test-alert
```

- **Keep webhook URLs secret.** Put them in CI secrets or environment variables (`BRICKSENTRY_SLACK_WEBHOOK` and `BRICKSENTRY_TEAMS_WEBHOOK` work too), never in the file; bricksentry warns if it finds one there.
- **Links back to the run.** In GitHub Actions the alert links to the PR or run. In a Databricks job it links to the job run. Anywhere else, set `BRICKSENTRY_RUN_URL` (or `notify.run_url`).
- **Mentions.** Owners come from Unity Catalog. Map them to Slack ids under `mentions` and the alert @-mentions them; unmapped owners are shown as text. Find an id in Slack under a person's profile or a user group's menu, "Copy member ID" / "Copy group ID".
- **Never breaks a run.** `assess` and `preview` send alerts automatically when a webhook is set (`--no-notify` turns them off); in Python call `sentry.notify(assessment)`. If Slack or Teams is busy the alert is retried once, a failure is reported without the webhook URL, and the verdict always stands.

## Python API

```python
from bricksentry import Bricksentry

s = Bricksentry()                                   # reads ./bricksentry.yml
a = s.assess(["main.sales.orders"], pr="42")
print(a.verdict, a.notify)
print(a.tables[0].summary)

s.preview_write("DELETE FROM main.sales.orders WHERE status = 'test'", "main.sales.orders")

# Say how many rows you mean to touch; a different number fires unexpected-row-count.
s.preview_write("UPDATE main.sales.orders SET status = 'shipped' WHERE order_id IN (101, 202)",
                "main.sales.orders", expect={"changed": 2})
```

**Expected rows.** `expect` takes any of `added`, `removed` and `changed`. When the preview finds a different number, the rule `unexpected-row-count` fires with `needs_human`; set `expect_mismatch: block` (or `warn`) in bricksentry.yml to change that. Counts you leave out aren't checked. The CLI takes `--expect-added`, `--expect-removed` and `--expect-changed`.

**Removal budget.** Each preview is judged on its own, so many small deletes could each pass while the table shrinks a lot. On a Delta table, a preview that removes rows also compares the table as it was 24 hours ago with the table after the write: more than 5% fewer rows fires `removal-budget` (`needs_human`). Rows whose key was there at the start of the window and is gone count too, so inserting other rows doesn't hide deletes. If the table's history can't answer (the old version was vacuumed, or more than 1,000 versions in the window), it says so with `removal-budget` (`needs_human`, or `warn` if the budget's verdict is `warn`) instead of passing quietly. Change it with `removal_budget: {window_hours: 24, max_pct: 5, verdict: needs_human}`, or turn it off with `removal_budget: false`. A table can have its own under `tables:` (settings it leaves out come from the top-level one), for example `removal_budget: {max_pct: 50}` on a table reloaded by partition, or `removal_budget: false`.

**A removed key column blocks.** A change that drops a key column (a `CREATE OR REPLACE TABLE` without it, say) can't be diffed row by row and breaks anything that joins on it, so it gets `block` with the rule `key-column-removed`, in previews and in CI.

The Python API is for people: unlike the agent tools and the MCP server, its diffs include example rows (before and after values), so you can see what changed. Don't hand its output to an agent that shouldn't see the data; use the agent tools for that.

## Configuration

```yaml
backend: {type: databricks, warehouse_id: abc123}      # auth: standard Databricks SDK chain
sandbox_schema: main.bricksentry_sandbox
candidate_pattern: "{catalog}.{schema}_pr_{pr}.{table}"
sample_pct: 10                                         # sample_guard re-checks the whole table (on by default)
float_tolerance: 1e-9                                  # optional: FLOAT/DOUBLE within this relative difference count as equal
agent_tables: ["main.sales_dev.*"]                     # optional: tables AI agents may assess or preview (see above)
assessment_store: ~/.bricksentry/assessments           # or false to keep assessments in memory
lineage: {type: databricks, depth: 3, lookback_days: 90, column_depth: 2}   # also: exclude, exclude_dropped
tables:
  main.sales.orders:
    keys: [order_id]
    segment_by: [region]
    measures: [amount, quantity]   # totals worth checking (see below)
    paths: ["src/pipelines/orders/**", "resources/orders_job.yml"]
policy: policy.yml            # or builtin:<template>, see "Policy templates" below
```

**Waiting on the warehouse.** A stopped SQL warehouse is started before the first query; bricksentry waits for it up to `start_timeout_s`, lets a query wait for a busy warehouse up to `queue_timeout_s`, and lets it run up to `timeout_s` (defaults 300, 300 and 600 seconds; set them under `backend:`). Each MCP or agent tool call also answers within 10 minutes (`BRICKSENTRY_TOOL_TIMEOUT` in seconds, `0` for no limit): past a limit the query is cancelled and the tool says nothing was decided.

**Without Unity Catalog** (local DuckDB work, tests, or other platforms), give the lineage in the config instead. Edges map a table to what reads from it; column edges and tags are optional:

```yaml
lineage:
  type: static
  edges:
    main.sales.orders: [main.sales.daily_revenue, "dashboard:Revenue Overview", "job:finance_close"]
  owners:
    main.sales.daily_revenue: finance-team
  tags:
    main.sales.daily_revenue: {certified: "true"}
  column_edges:                       # "table.column" -> downstream "table.column"s
    main.sales.orders.amount: [main.sales.daily_revenue.revenue]
  column_tags:                        # table -> column -> tags
    main.sales.orders: {customer_email: {pii: ""}}
```

Typos are caught: an unknown key such as `sample_pc` prints a warning that names the right one (`did you mean 'sample_pct'?`) instead of being silently ignored.

**Column masks and row filters.** If a table in the diff has a Unity Catalog column mask, that column isn't compared (bricksentry's identity may see masked values, which hide changes); with a row filter, the diff may not see every row. Either way the check asks a human (`columns-not-compared`, `row-filter`).

**Consistent reads.** Every diff reads both tables at the Delta version they had when it started (`VERSION AS OF`), so a job writing to them mid-check can't mix two states into one result. If the candidate gets a new version during the check, the result says so and asks a human to re-run. Views and other objects without time travel are read as they are, with a before-and-after version check.

**Floats.** FLOAT and DOUBLE are compared exactly by default, so `0.1 + 0.2` and `0.3` differ. If a column changes everywhere but its total stays the same, the diff says it's likely rounding. Set `float_tolerance` to compare within a relative tolerance; NaN, infinity and NULL still compare exactly, and DECIMAL is always exact. MAP columns are compared by their entries sorted by key, so a map written in a different order isn't a change. A column the engine can't compare at all is left out with a note, and the check asks a human.

**Which totals are checked.** `sum_change_pct_gt` rules and summaries look at measures: by default every numeric column except keys and columns whose names look like IDs, codes, years and other date parts, coordinates, ratings, scores or rates (a 10% drop in `sum(established_year)` only says rows were removed). List `measures` for a table to choose exactly, or set `measures: all` to check every numeric column. A rule that names a column (`when: {column: rating, sum_change_pct_gt: 1}`) always checks it.

### Policy example

A small `policy.yml` with one rule per severity. `pass` is the default: a change gets it when no rule matches.

```yaml
default: pass                       # no rule matched -> pass
notify_owners_on: needs_human       # tag downstream owners from this level up

rules:
  - name: type-change               # a column changed type -> warn
    when: {column_type_changed: true}
    then: warn

  - name: revenue-moved             # total revenue moved more than 2% -> a human signs off
    when: {column: amount, sum_change_pct_gt: 2}
    then: needs_human

  - name: duplicate-keys            # a join fanned out and duplicated keys -> block the PR
    when: {duplicate_keys: true}
    then: block

  - name: key-column-duplicates     # with a composite key, a column that was unique now repeats
    when: {key_column_duplicates: true}
    then: needs_human
```

`key_column_duplicates` guards against a key chosen too wide. With `keys: [order_id, region]`, a MERGE that matches on both columns can insert a second row for an existing `order_id`; by the pair nothing repeats, so `duplicate_keys` stays quiet. bricksentry also checks each column of a composite key that was unique before the change, and this condition fires when one stops being unique. A column that already repeated (such as `order_id` in `[order_id, line_no]`) is never flagged. The built-in templates send it to a human, and `strict` and `agent-safe` block it.

**History tables (SCD type 2).** In a history table the business key repeats by design: `keys: [customer_id, valid_from]`, one row per version of a customer. The first update of a new history table makes `customer_id` repeat for the first time, which `key_column_duplicates` would flag. Set `history: true` under the table's entry in `tables:` and that column may repeat; the whole key (`customer_id, valid_from`) is still checked for duplicates.

`nulls_appeared` fires when a column that had no NULLs before the change has some after it, such as new orders written with an empty `customer_id`. `agent-safe` asks a human (rule `nulls-appeared`); the other templates don't use it. A column that already had NULLs is never flagged; for counts, use `null_increase_gt`.

`near_duplicate_keys` catches keys that look new but aren't: a key the change added that equals an existing key, or another key added by the same change, once case, surrounding whitespace (spaces, tabs, line breaks, no-break spaces), invisible characters (zero-width characters, BOM, soft hyphen) and Unicode form (NFC/NFD, and NFKC for look-alikes such as full-width letters) are ignored, such as `c001 ` or `C001` with a zero-width space next to `C001`. It runs only when the change adds rows and a key column is text, and compares the added keys with the whole production table (one extra join). Unicode form is checked for single-column text keys, on up to 1,000 added keys. `builtin:default` warns, `strict` and `agent-safe` ask a human. With `sample_pct`, look-alike keys are counted on the whole table, as duplicate and NULL keys are. For a table whose IDs are case- or space-sensitive on purpose, set `near_duplicate_keys: false` under its entry in `tables:`.

| The change | Verdict |
|---|---|
| A filter fix that changes 40 rows, nothing else | `pass` |
| `order_date` goes from `STRING` to `DATE` | `warn` |
| A pricing fix moves `SUM(amount)` by 3.1% | `needs_human` |
| A new join duplicates 40 `order_id`s | `block` |

If several rules match, the most severe one wins. The full starter policy is in [`examples/databricks/policy.yml`](examples/databricks/policy.yml), and `bricksentry init` writes one for you.

### Policy templates

Start from a ready-made policy instead of writing one:

| Template | For |
|---|---|
| `agent-safe` | Changes written by AI agents: anything beyond a small, clean change goes to a human |
| `default` | Balanced: block duplicate keys, a human for row loss, dropped columns, PII and certified downstream |
| `strict` | Production-critical pipelines: small changes need a human, failed checks block |
| `pii` | Tables with personal data: any change to a `pii`-tagged table, or one feeding it, needs a human |
| `certified` | Certified or gold tables that dashboards and AI rely on |
| `finance` | Revenue and money tables: totals can't move quietly, money moved between rows asks (`offsetting-change`), double counting is blocked |

**Full refreshes and `agent-safe`.** `agent-safe` asks a human when more than 5% of rows change (`many-rows-changed`), so a job that rewrites the whole table stops at `needs_human` every run. That's deliberate for agents. For a refresh job, give that job its own config with `builtin:default`, or a copy of `agent-safe` (`bricksentry init --policy agent-safe`) with `many-rows-changed` (and `numeric-total-moved`, if totals move on every refresh) set to `warn`. In that copy, duplicate keys, NULL keys, dropped columns and row loss still stop it.

Use one directly with `policy: builtin:finance`, or write an editable copy with `bricksentry init --policy finance`. `bricksentry policies finance` prints it. Tags come from Unity Catalog, so tag your tables `pii` or `certified` for those templates to apply.

**The default policy is lenient on certified tables themselves.** It asks a human when a change reaches something *downstream* that's tagged `certified`, but a change *to* a certified table is treated like any other: doubling its totals only warns (`numeric-total-moved`), because many certified marts are rebuilt every day and their totals move for good reasons. If a certified table must not change quietly, use `builtin:certified` (any change to it needs a human, a type change blocks), `builtin:finance` for money tables, or tag the columns that matter so `changed_column_tag` rules apply.

### Policy conditions

`table` (glob) · `tag` · `downstream_tag` · `downstream_kind` · `downstream_count_gt` · `removed_pct_gt` · `added_pct_gt` · `changed_pct_gt` · `row_count_change_pct_gt` · `row_count_drop_pct_gt` · `column_removed` · `column_added` · `column_type_changed` · `duplicate_keys` · `key_column_duplicates` · `near_duplicate_keys` · `null_keys` · `sum_change_pct_gt` / `null_increase_gt` (optionally with `column`) · `changed_column` (glob) · `changed_column_tag` · `downstream_column_tag` · `offsetting_change` (`true`, or column globs) · `any_change` · `diff_error` · `lineage_error`

**The pii and certified gates skip changes that change nothing.** In the default policy, `pii-table` (the table is tagged `pii`) and `certified-downstream` (it feeds something tagged `certified`) fire only when the diff shows a change: rows added, removed or changed, a schema change or new duplicate keys. A rebuild identical to production passes. A failed or missing diff still counts as a possible change. To require a review of every pull request touching a PII table regardless, add a rule without `any_change`: `{name: pii-review, when: {tag: pii}, then: needs_human}`.

**Column conditions** look only at the columns the change touched (changed values, new NULLs, dropped or retyped): `changed_column_tag: pii` matches when one of them is tagged `pii` in Unity Catalog, and `downstream_column_tag: certified` when one of them feeds a column tagged `certified`, following `system.access.column_lineage` up to `lineage.column_depth` hops (default 2; `0` turns it off). The default policy asks a human when a `pii` column changes; `strict`, `agent-safe` and `certified` also flag changes that feed certified columns.

**Money moved between rows.** `offsetting_change` matches when a numeric column went up in some rows and down in others by the same total, so the column total didn't move: `{name: money-moved, when: {offsetting_change: amount}, then: needs_human}`. Totals alone can't show this; the signed changes in the diff can.

All conditions in a `when` must hold. The most severe matching rule sets the verdict. Unknown conditions are rejected at load time, so a typo can't silently disable a rule.

## Permissions needed on Databricks

Grant only what the features you use need. Everything is read-only except the scratch schema.

| Feature | Needs |
|---|---|
| Any check | `CAN USE` on a SQL warehouse |
| Data diff (`diff`, `assess`, pull-request checks) | `SELECT` on the tables and their candidates |
| `check-last-change`, the job task | `SELECT` on the table and its Delta history (versions not yet removed by `VACUUM`), and `CREATE TABLE` on `sandbox_schema` for two short-lived shallow clones |
| `preview_write` (agents) | `CREATE TABLE` on `sandbox_schema`; the write only ever runs on a clone there |
| Blast radius | `SELECT` on `system.access.table_lineage` |
| Column-level impact | `SELECT` on `system.access.column_lineage` |
| Owners and tags | `SELECT` on `system.information_schema` (tables, table tags, column tags) |

Without lineage access bricksentry still diffs, and adds a `lineage-unavailable` warning (blast radius unknown) instead of guessing. A dedicated service principal with exactly these grants is the recommended setup for jobs and the MCP server.

## What a check costs

The work runs on your SQL warehouse as plain SQL; nothing large is copied out. One table diff runs about five queries (plus three or four cheap metadata queries to pin each table's Delta version): a duplicate-key count on each side, one full outer join on the key columns, and one profile (row count, nulls, totals) per side, plus up to ten small queries for example values. Each reads both versions of the table, so warehouse cost grows with table size. Measured on a Free Edition serverless warehouse: a preview took 20–33 s on 1 million rows, 27–29 s on 10 million, 37–61 s on 100 million (47 s even when every row changed), and under 5 minutes on 1 billion (287 s with every row changed), always with exact counts; `check-last-change` took 27 s on 10 million, 49 s on 100 million and 264 s on 1 billion. These were narrow synthetic tables that compress well; wide real tables take longer. On Premium with a Small serverless SQL warehouse, previews on a realistic 1-billion-row table (11.6 GB) took 50–107 s, and an outside tester's preview on a real-shaped banking table of 1,976,103,683 rows took about 470 s for a `MERGE` and about 397 s for an `UPDATE`, with exact counts, on the smallest warehouse size. Twice the rows of our 1-billion-row runs still finished in under 8 minutes. The same tester's full previews on a 4.87-billion-row claims table took about 14–15 minutes each on the Small warehouse, past the 600-second default query limit: for a full diff past about 2 billion rows on a small warehouse, raise `timeout_s` under `backend:` (he used 3600), use a larger warehouse, or sample. For big tables, set `sample_pct` (a salted hash sample of keys; duplicate keys, NULL keys and the row count are always checked on the whole table, and the diff re-runs on every row if they disagree with the sample), or check only the tables that matter. Sampling lowers warehouse cost; it starts saving time on large tables (`sample_pct: 10` was 1.5× faster on 100 million rows and 2.8× faster on 1 billion, and estimated the changed share within 0.01 points). For tables above roughly 500 million rows, we suggest sampling 10%: pass `--sample-pct 10` when you check them (CLI or job task), or set `sample_pct: 10` in `bricksentry.yml` if every table you check is that large. Exact diffs stay the default. Lineage lookups are one query per depth level, bounded by `lookback_days`.

## Audit trail

Every assessment records when it ran (UTC), the bricksentry version, a SHA-256 fingerprint of the policy rules that produced the verdict, and who triggered it (`BRICKSENTRY_ACTOR`, or the GitHub actor in GitHub Actions). They're in the JSON and in the footer of the pull-request report, so a verdict can be traced to the exact rules behind it. Assessments are saved as JSON under `assessment_store`; point it at a shared, access-controlled folder to keep a history.

**In a Databricks notebook,** saved assessments and the preview ledger (`~/.bricksentry/previews.jsonl`, which the Claude Code hook reads) live in the notebook's home folder, and serverless compute can reset that folder during a session. The hook runs on your own computer, so it isn't affected. To keep a lasting record from a notebook, save the results you need yourself, for example one JSON row per check in a Delta table:

```python
import json
from bricksentry import agent_tools

result = agent_tools.preview_write(sql, "main.sales.orders")   # or any assessment's to_dict()
spark.createDataFrame([(json.dumps(result),)], "assessment string") \
    .write.mode("append").saveAsTable("main.ops.bricksentry_checks")
```

Don't point `BRICKSENTRY_LEDGER` or `assessment_store` at a Unity Catalog volume: volumes don't support appending to a file.

## Project status: public beta

bricksentry is in **public beta** (0.1.x). The author first tested it hard on Databricks Free Edition: ten adversarial rounds, then edge-case, scale (up to a billion rows) and platform rounds, and end-to-end runs with AI agents in Genie Code, Claude Code and Codex, with every serious finding fixed and re-verified ([VALIDATION.md](VALIDATION.md)). It has since been run on Databricks Premium on AWS: 1 billion rows, seven enterprise scenarios, the agent hook and the MCP server. Data engineers outside the project are now trying it on their own workspaces, including a PySpark notebook pipeline on classic compute on AWS, and an outside tester on Premium ran the tester kit (all checks passed), previewed changes to a 2-billion-row banking table and a 4.87-billion-row claims table, ran ten diff cases including sampled checks of a 3-billion-row table, and checked a 10-billion-row table, where one full comparison ran on every row. An independent reviewer has published adversarial reviews of releases from 0.1.43 to 0.1.51 on his own Premium trial workspace, with each finding fixed and re-tested or documented as a design choice ([VALIDATION.md](VALIDATION.md)). It has not yet run for weeks on another team's production pipelines, and there is no full validation report yet from classic compute or Azure (GCP was checked on serverless in December 2026). That's what the beta is for.

**What you can rely on in the beta:**

- **The safety direction.** When bricksentry can't verify something (a failed diff, a missing candidate, a masked column, a row filter, a table rewritten during the check), it asks a human. It never turns "couldn't check" into a pass.
- **Production is never written** by `preview_write` or any check: previews run on disposable shallow clones, and refused statements stay refused.
- **What agents see:** counts, columns and verdicts, never production values, and only for the tables in `agent_tables`.
- **Your files keep working.** `bricksentry.yml`, policy files and saved assessments from earlier 0.1.x releases load in later ones (checked back to 0.1.15). Any change in behavior is marked **Behavior change** in the [changelog](CHANGELOG.md).

**What may still change before 1.0:** default policy rules, the wording of reasons and summaries, fields added to JSON output (fields aren't removed or renamed without a changelog note), and defaults such as whether `agent_tables` is required for agents.

**Before 1.0**, these need proving in environments other than the author's:

| What | How it gets checked |
|---|---|
| Separate identities: an agent identity that isn't bricksentry's, and people exempt from column masks | A team with service principals runs the validation notebook under a second identity |
| Classic compute (clusters and classic SQL warehouses), including its query-plan format | A validation report from classic compute |
| AWS, Azure and GCP workspaces | Validation reports from at least two clouds (AWS done: Premium, by the maintainer and outside testers; GCP done on serverless; Azure still needed) |
| The added time of the query-plan check on each agent preview, with several agents at once | Measured live |
| Pull-request comments and `--from-git` on the current code | Re-run on a real repository |
| The MCP server over weeks: long runs and restarts | A team running it day to day |
| The plugin in Cursor (tested so far in Claude Code and Codex) | A Cursor user installs it and runs the two checks in the plugin README |
| Count probing on listed tables (documented above) | Kept as documented, or an optional per-table limit if users ask for one |

**The plan:** a release candidate (1.0.0rc1) in mid-January 2027 freezes the names in [COMPATIBILITY.md](COMPATIBILITY.md). **1.0** comes when those are done and two or three outside teams have run it on real pipelines for a month without a serious finding, about mid-February at the earliest. If you'd like to be one of them, [open an issue](https://github.com/bricksentry/bricksentry/issues) or run the [validation notebook](examples/databricks/bricksentry_validation.py) and [share the report](https://github.com/bricksentry/bricksentry/issues/new?template=validation_report.yml).

## Known limits (v0.1.x)

- **Lineage and tags arrive with a delay.** Unity Catalog shows new tags in its system tables within about a minute, but new lineage can take 10–15 minutes (measured on a Free Edition workspace). A check right after a change may not see it yet. bricksentry reads them afresh for every check, so the next check after they appear does.
- **Lineage is recorded at runtime.** Brand-new tables have no downstream history yet. Unity Catalog doesn't capture RDD operations, and UDFs hide column-level mapping; column lineage records source-to-target derivations, so a column used only in a filter or join may not appear.
- **Tables with column masks or row filters can't be checked.** Databricks refuses shallow clones and time travel on them, so `preview_write` and `check-last-change` stop with a message saying so. bricksentry won't copy governed data into the sandbox to get around it. Check the change on the table that feeds it, or on a dev copy without the mask or filter.
- **Keys are required.** Tables without a stable key can't be diffed row by row yet (an aggregate-profile mode is planned).
- **Changed-table detection uses path globs** from config. It doesn't parse Asset Bundles yet.
- **Live validation is per release, not continuous.** Releases are run live on Databricks before or after they ship (Free Edition until 0.1.28, then Premium on AWS, serverless), many of them by outside testers; [VALIDATION.md](VALIDATION.md) has each run, its numbers and the bugs it found. The automated tests use DuckDB and a mocked SDK, so please run the [validation notebook](examples/databricks/bricksentry_validation.py) on your workspace and [share a validation report](https://github.com/bricksentry/bricksentry/issues/new?template=validation_report.yml), whether it passes or not.

## Roadmap

**Top priority: validation across more workspaces.** Classic and serverless compute, AWS, Azure and GCP, and workspaces with restricted system-table access. If you run the quickstart notebook, please [share what you see](https://github.com/bricksentry/bricksentry/issues), whether it works or not.

Next: dbt support, so dbt models on Databricks get the same diff, blast radius and verdict (planned for 0.2) · Asset Bundle parsing for automatic table detection · an aggregate diff for keyless tables · Lakeflow expectations in the verdict · `bricksentry watch` for scheduled drift checks · a Databricks App UI.

## Contributing

Bug reports from real pipelines help the most. See [CONTRIBUTING.md](CONTRIBUTING.md), and [SECURITY.md](SECURITY.md) for reporting vulnerabilities privately.

## License

Apache-2.0. Created and maintained by Brahma Reddy, Databricks Champion.

## Trademarks

bricksentry is an independent open-source project. It is not affiliated with, endorsed by, or sponsored by Databricks, Inc., Anthropic PBC, or Functional Software, Inc. (Sentry). Databricks, Unity Catalog and Lakeflow are trademarks of Databricks, Inc. Claude and Claude Code are trademarks of Anthropic PBC. Delta Lake is a trademark of the Linux Foundation, and Apache Spark and PySpark are trademarks of the Apache Software Foundation. All other names are the trademarks of their respective owners and are used here only to describe compatibility. Thank you.
