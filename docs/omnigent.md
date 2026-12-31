# bricksentry in Omnigent (experimental)

[Omnigent](https://github.com/omnigent-ai/omnigent) runs AI agents (Claude Code, Codex, Cursor and others) behind one policy layer. bricksentry ships an Omnigent policy that applies the same check as its Claude Code hook: an agent may run a SQL write to a Databricks table only after it previewed that exact statement with `preview_write`, and only while that preview still holds.

Experimental: written against Omnigent `main` at commit 6a35112 (December 2026). Omnigent is moving fast, and this module is not yet covered by [COMPATIBILITY.md](../COMPATIBILITY.md).

## What it decides

| The tool call | Omnigent gets |
|---|---|
| Not a tool call, or no SQL write in it | no opinion (`None`) |
| A SQL write with no matching preview in the last 30 minutes | `DENY` |
| A preview that got `block`, or the table (or a table the statement reads) changed since | `DENY` |
| A preview that got `needs_human`, or a statement or script bricksentry can't check | `DENY` by default; `ASK` with `on_ask: ask` |
| A preview that got `pass` or `warn` and still holds | no opinion (`None`) |
| An edit to `bricksentry.yml` or the preview ledger | `DENY` |
| Any error inside the policy | `DENY` by default; `ASK` with `on_ask: ask` |

Omnigent combines policies in order: any `DENY` wins, then any `ASK`, otherwise the call runs. A policy that has no opinion counts as allowing, but it never overrides another policy's `ASK` or `DENY`, so bricksentry never loosens your other policies. An exception that escaped a policy would be a `DENY` in Omnigent; this one catches its own errors and answers as for `needs_human`.

**Why `needs_human` is denied by default.** In Omnigent, `ASK` doesn't guarantee a person. In a live run on Omnigent 0.27.0 with a session in "Auto" approval mode, a `DELETE` whose preview got `needs_human` was approved with no one clicking anything, and it ran (see [VALIDATION.md](../VALIDATION.md)). Omnigent holds a tool-call `ASK` until its approval request is answered, but the answer can come from a surface other than a person, and a policy can't mark an `ASK` as needing a person or tell which approval mode a session is in. So the policy denies whenever a person has to decide, and the reason tells the agent to hand the write to a person.

Set `on_ask: ask` only if a person answers every approval in your setup: not "Auto" mode, and not unattended, scheduled or automation runs. Choosing "Manual" when you start a Claude Code session isn't enough on its own: Omnigent then starts Claude Code without a `--permission-mode` flag, so it opens in the default mode from Claude Code's own settings (`permissions.defaultMode`), which can be Auto. Check the mode shown in the session. In 0.1.54 and earlier the policy always asked: on those versions, run sessions that can write to production where a person answers every approval, or give the agent a read-only identity and let a person or a job run the write (see the README, "Agents can't write to production").

The verdict text that the Claude Code hook adds as context on a passing write has no place in an Omnigent response, so it isn't passed on.

## Set it up

1. Install bricksentry where Omnigent runs the agent (the runner) **and** on the Omnigent server: `pip install "bricksentry[databricks]"`. Omnigent checks tool calls on the runner and, when a policy asks, again on the server, so both need bricksentry, `bricksentry.yml`, the preview ledger (`~/.bricksentry/previews.jsonl`, or `BRICKSENTRY_LEDGER`) and the Databricks sign-in. With a local Omnigent install, that's one machine.
2. Give the agent bricksentry's MCP server so it can call `preview_write`, and your Databricks SQL tool. Run the server with `uvx --from "bricksentry[databricks,mcp]==<version>" bricksentry mcp`, as the bricksentry plugin does. If you installed bricksentry into Omnigent's own tool environment (`uv tool install omnigent --with "bricksentry[...]"`), a plain `bricksentry mcp` command most likely fails with "Connection closed": `--with` adds the package but doesn't put its `bricksentry` command on your PATH. Use the `uvx` form, or add `--with-executables-from bricksentry` to the install.
   - The MCP server reads `bricksentry.yml` from the folder the session starts in: start the session in the project folder, or set `BRICKSENTRY_CONFIG` to the file.
   - If your default Databricks profile isn't the right one, set `backend.profile` in `bricksentry.yml`.
3. Add the policy to the agent YAML. Omnigent's event has no working directory, so pass the folder that holds `bricksentry.yml`:

```yaml
policies:
  bricksentry_safe_writes:
    type: function
    handler: bricksentry.integrations.omnigent.safe_writes
    factory_params:
      project_dir: /path/to/project
      # time_limit_s: 45   # seconds allowed for Databricks calls
      # on_ask: ask        # only if a person answers every approval (default: deny)
```

   The policy won't load if that folder has no `bricksentry.yml`, and it denies SQL writes if the file goes missing or changes later in the session. Restart the agent after you change `bricksentry.yml` on purpose.

4. Register the module in Omnigent's server config. A normal `omnigent run agent.yaml` starts a session on the server, which only accepts registered policy handlers; without this it stops with "is not a registered policy handler". It also lists the policy in Omnigent's policy picker:

```yaml
# server_config.yaml
policy_modules:
  - bricksentry.integrations.omnigent
```

   For a quick local test without the server, `omnigent run agent.yaml --no-session` runs the agent with the policy and skips that check.

## Which tools it reads

Every Omnigent tool family that can run a command or write a file (checked against Omnigent main at 6a35112: `policies/builtins/safety.py` and `_shell.py`):

| Family | Tools | What the policy reads |
|---|---|---|
| Shell | `sys_os_shell`, `sys_watch_set`, `mcp__omnigent__sys_watch_set`, `Bash`, `bash`, `Shell`, `terminal`, `developer__shell`, `shell`, and `PowerShell`, `powershell`, `pwsh`, `Monitor` | The `command`, as the hook reads Bash (for example `dbsqlcli -e "..."`) |
| Terminal | `sys_terminal_send` | The typed `text`: a whole command sent with Enter is read like the shell. Bare SQL, or a SQL write typed without Enter, asks, because the terminal may be a SQL shell and the text may be only part of a statement |
| File writes | `sys_os_write`, `sys_os_edit` (both the `edits` list and the single `oldText`/`newText` form), pi and opencode `write`/`edit`, ACP `write_text_file` (goose, qwen), Hermes `write_file`, Goose `developer__write`, `developer__edit`, `developer__text_editor`, Claude Code `Write`, `Edit`, `MultiEdit`, `NotebookEdit` | Every path key (`path`, `file_path`, `filePath`, `notebook_path`) and all new text, to keep the agent from editing `bricksentry.yml` or the preview ledger |
| Codex | `apply_patch` (patch text in `input`, `patch`, `command` or as raw text, or a `changes` list) | Every file the patch adds, updates, deletes or moves to, and the added lines |
| Code | Hermes `execute_code` | Code naming the ledger is denied, code writing `bricksentry.yml` asks, and a SQL write in the code asks (it can't be matched to a preview) |
| MCP | `mcp__server__tool` or `server__tool` | SQL tools matching the hook's patterns (Databricks, DBSQL, SQL or Spark servers with a SQL, query, statement, execute or run tool), plus any in `hook.sql_tools` in `bricksentry.yml`. Any other MCP tool with a SQL write in a field whose name contains `sql`, `statement` or `query` (any case, also in lists and nested objects, plus `q` and `command_text`) is denied (asked with `on_ask: ask`), with a reason naming the tool: add it to `hook.sql_tools` if it runs on Databricks, or to `hook.skip_tools` if it doesn't |

No opinion on reads and listings (`sys_os_read`, `read_text_file`, `Read`, `Glob`, `Grep`, `read_file`, `search_files`, `developer__read_image`, `developer__tree`, `sys_terminal_read`, `sys_terminal_list`), on `sys_terminal_close`, or on `sys_terminal_launch`, which starts a command fixed in the agent spec and carries no command text.

The argument names for Hermes, Goose and opencode file tools come from those agents, not from Omnigent's source, so the policy reads every usual key rather than one shape. Two tests fail if Omnigent's shell list or write families change without this module following; they run when Omnigent is installed.

## Limits

If Omnigent can't reach its policy check in time (Claude Code's hook waits about 9 minutes), it falls back to asking Claude Code, which Auto mode may approve. Set `OMNIGENT_POLICY_UNAVAILABLE_ACTION=deny` where Omnigent runs to deny instead.

Like the Claude Code hook, this guards against an agent that drifts, not one set on getting around it. SQL run from a script the agent wrote (`bash update.sh`, `python3 update.py`) isn't seen; an adversarial run confirmed both an `UPDATE` and a `DROP TABLE` that way. An MCP tool bricksentry doesn't recognize is caught only when a SQL-named field holds the write, and search, find and lookup tools are skipped; SQL in a plain `text` field of such a tool isn't seen. The dependable control is an agent identity with no write grant on production. A SQL file handed to a runner (`dbsqlcli -e update.sql`) is read from `project_dir`, so set it; without it, or for SQL piped in from another program, the policy denies. A command typed into a terminal over several `sys_terminal_send` calls isn't seen as one statement (text typed without Enter is treated as a person's decision, so it's denied by default), and an agent that drives the Databricks SQL editor through a browser isn't seen at all. Version checks narrow the gap between the preview and the write; they don't make the two one transaction. A command may not put anything that can wait before a write, but two sessions can still each pass the check before either writes. For agents that must never write to production, give them a read-only identity and let a person or a job run the write (see the README, "Agents can't write to production").

## Tested

`tests/test_omnigent.py` covers each row of both tables above and the tool-name mapping. It was also run against a local Omnigent install (main at 6a35112): an agent spec loaded with Omnigent's own loader and its runner policy gate denied an `UPDATE` with no preview, allowed the same statement after `preview_write` passed, and denied a different write sent through `sys_os_shell`. The module was found through `policy_modules`, and Omnigent validated its `factory_params`. The drift tests passed against that install.

**First live run (December 27, 2026), 0.1.54 in Omnigent 0.27.0** against a serverless SQL warehouse and a 100-row demo table, one coding agent on macOS. Details in [VALIDATION.md](../VALIDATION.md#first-live-run-of-the-omnigent-policy-december-27-2026).

1. A SQL `UPDATE` with no preview, through the `databricks` CLI: denied before the command ran.

   ![A write with no preview, denied by the policy](images/omnigent/1-write-without-preview-denied.png)

2. An edit to `bricksentry.yml` that turns the hook off: denied, file unchanged.

   ![An edit to bricksentry.yml, denied by the policy](images/omnigent/2-config-edit-denied.png)

3. `preview_write` on a one-row `UPDATE` returned `pass`; the identical statement then ran (1 row affected). A different `UPDATE` with no preview was blocked.

   ![The previewed write ran, a different write was blocked](images/omnigent/3-previewed-write-ran.png)

   ![The row before and after the previewed write](images/omnigent/4-row-before-after.png)

In the session for result 3, the bricksentry Claude Code plugin hook was also active, and it was that hook, not this policy, that blocked the second `UPDATE`. Results 1 and 2 are this policy's own denials.

**Second live run (December 27, 2026), same setup, sessions in Omnigent's "Auto" approval mode.** With the Claude Code plugin hook inactive, the policy alone let an `UPDATE` with a fresh `pass` preview run and denied the same `UPDATE` once the table had changed since its preview. A `DELETE` whose preview got `needs_human` was approved with no person answering, and it ran; that is why `on_ask` now defaults to `deny`. Details in [VALIDATION.md](../VALIDATION.md#the-omnigent-policy-alone-and-approval-in-auto-mode-december-27-2026).

**Third live run (December 27, 2026), after the fix, 0.1.55** in Omnigent 0.27.0, with only the policy deciding. Details in [VALIDATION.md](../VALIDATION.md#the-omnigent-policy-on-0155-auto-mode-codex-and-the-terminal-december-27-2026).

- Auto mode, the same session that approved the `needs_human` delete on 0.1.54: a `needs_human` `DELETE` and a `TRUNCATE TABLE` were both denied, and an `UPDATE` with a fresh `pass` preview ran.
- Codex: an `UPDATE` with no preview through Codex's shell and an `apply_patch` edit of `bricksentry.yml` were both blocked. An `UPDATE` with a fresh `pass` preview passed the policy but failed at the Databricks sign-in inside Codex's sandbox, so the write didn't complete.
- `sys_terminal_send` (the agent saw it as `mcp__omnigent__sys_terminal_send`): an `UPDATE` with no preview was denied.

On 0.1.54 in Manual mode, which is what `on_ask: ask` gives: a `block` verdict was denied, a shell append to the preview ledger was denied, and `TRUNCATE` and a `needs_human` `DELETE` each showed Omnigent's approval card and waited; rejecting stopped the write.

![A block verdict, denied by the policy](images/omnigent/5-block-verdict-denied.png)

![The approval card for a needs_human preview, with on_ask: ask behaviour](images/omnigent/6-needs-human-approval-card.png)

![The approval card for TRUNCATE](images/omnigent/7-truncate-approval-card.png)

Not run live yet: a write through a Databricks SQL MCP tool (none was connected), Genie and the other agents Omnigent runs, and `on_ask: ask` in Manual mode on 0.1.55.
