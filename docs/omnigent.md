# bricksentry in Omnigent (experimental)

[Omnigent](https://github.com/omnigent-ai/omnigent) runs AI agents (Claude Code, Codex, Cursor and others) behind one policy layer. bricksentry ships an Omnigent policy that applies the same check as its Claude Code hook: an agent may run a SQL write to a Databricks table only after it previewed that exact statement with `preview_write`, and only while that preview still holds.

Experimental: written against Omnigent `main` at commit 6a35112 (December 2026). Omnigent is moving fast, and this module is not yet covered by [COMPATIBILITY.md](../COMPATIBILITY.md).

## What it decides

| The tool call | Omnigent gets |
|---|---|
| Not a tool call, or no SQL write in it | no opinion (`None`) |
| A SQL write with no matching preview in the last 30 minutes | `DENY` |
| A preview that got `block`, or the table (or a table the statement reads) changed since | `DENY` |
| A preview that got `needs_human`, or one bricksentry can't confirm | `ASK` |
| A preview that got `pass` or `warn` and still holds | no opinion (`None`) |
| An edit to `bricksentry.yml` or the preview ledger | `DENY` |
| Any error inside the policy | `ASK` |

Omnigent combines policies in order: any `DENY` wins, then any `ASK`, otherwise the call runs. A policy that has no opinion counts as allowing, but it never overrides another policy's `ASK` or `DENY`, so bricksentry never loosens your other policies. An exception that escaped a policy would be a `DENY` in Omnigent; this one catches its own errors and asks instead.

The verdict text that the Claude Code hook adds as context on a passing write has no place in an Omnigent response, so it isn't passed on.

## Set it up

1. Install bricksentry where Omnigent runs the agent (the runner) **and** on the Omnigent server: `pip install "bricksentry[databricks]"`. Omnigent checks tool calls on the runner and, when a policy asks, again on the server, so both need bricksentry, `bricksentry.yml`, the preview ledger (`~/.bricksentry/previews.jsonl`, or `BRICKSENTRY_LEDGER`) and the Databricks sign-in. With a local Omnigent install, that's one machine.
2. Give the agent bricksentry's MCP server (`bricksentry mcp`) so it can call `preview_write`, and your Databricks SQL tool.
3. Add the policy to the agent YAML. Omnigent's event has no working directory, so pass the folder that holds `bricksentry.yml`:

```yaml
policies:
  bricksentry_safe_writes:
    type: function
    handler: bricksentry.integrations.omnigent.safe_writes
    factory_params:
      project_dir: /path/to/project
      # time_limit_s: 45   # seconds allowed for Databricks calls
```

4. Optional: list it in Omnigent's policy picker, and allow it for uploaded agent bundles, by adding the module to the server config:

```yaml
# server_config.yaml
policy_modules:
  - bricksentry.integrations.omnigent
```

## Which tools it reads

- Shell tools (`sys_os_shell`, `Bash`, `bash`, `Shell`, `terminal`, `developer__shell`, `shell`): the `command`, as the hook reads Bash (for example `dbsqlcli -e "..."`).
- MCP tools named `mcp__server__tool` or `server__tool`: SQL tools matching the hook's patterns (Databricks, DBSQL, SQL or Spark servers with a SQL, query, statement, execute or run tool), plus any in `hook.sql_tools` in `bricksentry.yml`.
- File tools: Omnigent's `sys_os_write` and `sys_os_edit` and pi's `write` and `edit` (`path`, `content`, `edits`), and Claude Code's `Write`, `Edit`, `MultiEdit` and `NotebookEdit`, to keep the agent from editing `bricksentry.yml` or the preview ledger.

## Limits

Like the Claude Code hook, this guards against an agent that drifts, not one set on getting around it. SQL sent through a tool bricksentry doesn't recognize, or run from a script the agent wrote, isn't seen. Version checks narrow the gap between the preview and the write; they don't make the two one transaction. For agents that must never write to production, give them a read-only identity and let a person or a job run the write (see the README, "Agents can't write to production").

## Tested

`tests/test_omnigent.py` covers each row of the table above and the tool-name mapping. It was also run against a local Omnigent install (main at 6a35112): an agent spec loaded with Omnigent's own loader and its runner policy gate denied an `UPDATE` with no preview, allowed the same statement after `preview_write` passed, and denied a different write sent through `sys_os_shell`. The module was found through `policy_modules`, and Omnigent validated its `factory_params`. A full session with a model calling the tools was not run.
