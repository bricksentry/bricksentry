"""``bricksentry hook pre-tool-use``: a Claude Code PreToolUse hook that makes the check
mandatory.

Claude Code runs it before a tool call and passes the call as JSON on stdin. When the
call runs SQL against Databricks (a SQL tool of an MCP server, or the ``databricks`` /
``dbsqlcli`` command line) and the SQL writes to an existing table, the hook looks the
exact statement up in the preview ledger (see ``bricksentry.ledger``):

==============================================  ==========================================
What the hook finds                             What it does
==============================================  ==========================================
Not a write, or not a Databricks SQL call       nothing (the normal permission flow)
A write to the sandbox schema                   nothing
A matching preview: pass or warn, table          nothing; the verdict is added as context
unchanged since
A matching preview: needs_human                 ask: the user approves or refuses
A matching preview: block                       deny, with the rules that fired
No preview, a different statement, or a          deny: preview this exact statement first
preview older than ``max_age_minutes``
The table changed since the preview             deny: preview again
(maintenance commits only - OPTIMIZE,            (allowed, noted in the context)
auto-compaction, VACUUM - aren't a change)
A table it reads (MERGE source, join,            deny: preview again
subquery, view, SQL function) changed,
was recreated or dropped since the preview
A preview from before 0.1.39 (no record of       deny: preview again
the tables it reads)
A source the preview couldn't pin down           ask
(table function, path, unreadable version)
The preview ran on another workspace            deny: preview it here
The preview ran as another user                 ask
DROP, TRUNCATE, ALTER, GRANT, REVOKE,            ask (these can't be previewed)
VACUUM, RESTORE, UNDROP, REORG
SQL it can't read, or several statements        ask
A SQL script (BEGIN, FOR, IF, WHILE ...)          ask
that writes
A write in a shell command it can't take apart  ask
A write behind a CTE, FROM clause or brackets   deny: put the write first, then preview
(WITH ... INSERT INTO t, FROM s INSERT INTO t)
EXECUTE IMMEDIATE, CALL, COPY INTO              ask (these can't be previewed)
Its own error, or the table version can't be     ask
read
An edit of the ledger file, or a file or        deny
command that names it (globs included)
An edit of bricksentry.yml (Write, Edit),       deny
also through a symlink to it
A shell command or a written script that        ask
changes bricksentry.yml (by name, by a symlink
to it, or a name built as 'bricks' + 'entry.yml')
==============================================  ==========================================

The config check reads names, not intent: a script that spells the name with chr() or
reads it from another file gets past it. The hook guards against an agent that drifts,
not one set on getting around it; keep bricksentry.yml under review like any CI config.

It never approves a call Claude Code would otherwise ask about. It reads
``bricksentry.yml`` from the folder Claude Code runs in, and does nothing without one.

Settings (all optional), under ``hook:`` in bricksentry.yml::

    hook:
      enabled: true            # false turns the hook off for this project
      max_age_minutes: 30      # how long a preview stays valid
      check_version: true      # deny when the table changed since the preview
      check_identity: true     # deny a preview from another workspace, ask for another user
      check_sources: true      # deny when a table the statement reads changed since the preview
      sql_tools: []            # extra regexes for MCP tool names that run SQL

Checking versions narrows the time between the preview and the write to the moment between
the hook's check and the write itself; it doesn't make the two atomic. A table can still
change in that moment. See ``bricksentry.sources``.

What it can't see: SQL run from a Python file or notebook (``spark.sql``), or through a
tool it doesn't recognise. For a guarantee, give the agent's Databricks identity no
write access to production tables (README: "Agents can't write to production").
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from bricksentry import ledger
from bricksentry.preview import _WRITE_RE, SAFE_ALTERNATIVES, _masked, statement_head

# MCP tools that run SQL. Matched against the full tool name, e.g.
# mcp__databricks__execute_sql or mcp__plugin_x_dbsql__run_query.
DEFAULT_SQL_TOOLS = [r"(?i)^mcp__.*(databricks|dbsql|sql|spark).*__.*(sql|query|statement|execute|run)"]
SQL_FIELDS = ("statement", "sql", "query", "sql_query", "sql_statement", "command", "code")

_RUNNER = re.compile(r"\b(databricks|dbsqlcli|dbsql)\b", re.I)
# Whitespace or a /* comment */ between words, and a table name that may be quoted (with spaces).
_W = r"(?:\s|/\*.*?\*/)+"
_NAME = r"(?:`[^`]*`|\"[^\"]*\"|[\w.\-])+"
_SQL_WRITE_ANYWHERE = re.compile(
    rf"\b(INSERT{_W}(WITH{_W}SCHEMA{_W}EVOLUTION{_W})?(INTO|OVERWRITE)|MERGE{_W}(WITH{_W}SCHEMA{_W}EVOLUTION{_W})?INTO|"
    rf"UPDATE{_W}{_NAME}(?:{_W}(?:AS{_W})?\w+)?{_W}SET|DELETE{_W}FROM|"
    rf"CREATE{_W}OR{_W}REPLACE{_W}TABLE|REPLACE{_W}TABLE|DROP{_W}TABLE|TRUNCATE{_W}TABLE|ALTER{_W}TABLE|"
    rf"RESTORE{_W}TABLE|UNDROP{_W}TABLE|REORG{_W}TABLE|VACUUM|GRANT|REVOKE|COPY{_W}INTO|EXECUTE{_W}IMMEDIATE|"
    rf"BEGIN\b.*\b(?:INSERT|MERGE|UPDATE|DELETE))\b",
    re.I | re.S,
)
_SQL_START = re.compile(
    r"^\s*(SELECT|WITH|INSERT|MERGE|UPDATE|DELETE|CREATE|REPLACE|DROP|TRUNCATE|ALTER|GRANT|REVOKE|"
    r"VACUUM|RESTORE|DESCRIBE|SHOW|OPTIMIZE|EXPLAIN|USE|SET|COPY|FROM|EXECUTE|CALL|UNDROP|REORG|"
    r"BEGIN|DECLARE|FOR|IF|WHILE|LOOP|REPEAT)\b|^\s*\(",
    re.I,
)
# Statements that can hide a write from a check of their first word: a CTE or a FROM clause in
# front of the write, or brackets around it. Their target is found with the SQL parser.
_INDIRECT = re.compile(r"^\s*(\(|WITH\b|FROM\b)", re.I)
_WRITE_WORD = re.compile(r"\b(INSERT|MERGE|UPDATE|DELETE|REPLACE)\b", re.I)
# A statement that starts with a write word but isn't a form bricksentry knows (new syntax, say)
# must not be waved through as a read.
_STARTS_WITH_WRITE = re.compile(r"^\s*(INSERT|MERGE|UPDATE|DELETE)\b", re.I)
# Statements that write in ways a preview can't reproduce.
_UNPREVIEWABLE = re.compile(r"^\s*(EXECUTE\s+IMMEDIATE|CALL|COPY\s+INTO)\b", re.I)
_DESTRUCTIVE = re.compile(r"^\s*(DROP|TRUNCATE|ALTER|GRANT|REVOKE|VACUUM|RESTORE|UNDROP|REORG)\b", re.I)
# SQL scripting (compound statements): the writes inside can't be previewed one by one.
_SCRIPT = re.compile(r"^\s*(BEGIN|DECLARE|FOR|IF|WHILE|LOOP|REPEAT)\b", re.I)
# Config files the hook reads: an agent that edits them could switch the hook off.
_CONFIG_WRITER = re.compile(
    r"(>{1,2}\s*['\"]?[^\s'\"|;&]*bricksentry|\btee\b|\bsed\s+(-\w*\s+)*-\w*i|\bperl\s+-\w*i|"
    r"\b(rm|mv|cp|ln|truncate|chmod|unlink|dd|install|rsync|ed|ex|vi|vim|nano|yq)\b|"
    r"\bgit\s+(checkout|restore|reset|stash|rm|mv)\b|\bopen\s*\(|write_text|\.write\(|writeFile)")
_SQL_FLAGS = {"-e", "--execute", "-q", "--query", "--sql", "--statement"}
_OWN_TOOL = re.compile(r"(?i)^mcp__(plugin_bricksentry_)?bricksentry__")
_EDIT_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}

ORDER = {None: 0, "context": 1, "ask": 2, "deny": 3}


class Decision:
    def __init__(self, kind: str | None, reason: str = ""):
        self.kind, self.reason = kind, reason

    def output(self) -> dict[str, Any] | None:
        if self.kind is None:
            return None
        out: dict[str, Any] = {"hookEventName": "PreToolUse"}
        if self.kind == "context":
            out["additionalContext"] = self.reason
        else:
            out["permissionDecision"] = self.kind
            out["permissionDecisionReason"] = self.reason
        return {"hookSpecificOutput": out}


NOTHING = Decision(None)


def _ask(reason: str) -> Decision:
    return Decision("ask", "bricksentry: " + reason)


def _deny(reason: str) -> Decision:
    return Decision("deny", "bricksentry: " + reason)


# ---- finding the SQL in a tool call ------------------------------------------


def _looks_like_sql(s: Any) -> bool:
    return isinstance(s, str) and bool(_SQL_START.match(statement_head(_clean(s))))


def _clean(s: str) -> str:
    """Without a byte-order mark or zero-width characters in front, which would hide the first word."""
    return s.lstrip("\ufeff\u200b\u200c\u200d\u2060")


def sql_from_mcp(tool_input: dict[str, Any], deep: bool = False) -> list[str]:
    """SQL in the usual fields. With ``deep`` (a tool known to run SQL), also any string anywhere in
    the input (other field names, nested parameters, lists of statements) that looks like a write."""
    out = []
    for k in SQL_FIELDS:
        v = tool_input.get(k)
        if _looks_like_sql(v):
            out.append(v)
    if deep:
        seen = {id(v) for v in out}

        def walk(v: Any, depth: int) -> None:
            if depth > 5:
                return
            if isinstance(v, str):
                if id(v) not in seen and _looks_like_sql(v):
                    try:
                        writes = bool(_SQL_WRITE_ANYWHERE.search(_masked(_clean(v))[0]))
                    except Exception:  # unreadable (an unclosed quote): let decide_statement ask
                        writes = True
                    if writes:
                        out.append(v)
            elif isinstance(v, dict):
                for x in v.values():
                    walk(x, depth + 1)
            elif isinstance(v, (list, tuple)):
                for x in v:
                    walk(x, depth + 1)

        walk(tool_input, 0)
    return out


_HEREDOC = re.compile(
    r"(?:cat|tee)\s*>{1,2}\s*(?P<path>\S+)\s*<<-?\s*(?P<q>['\"]?)(?P<tag>\w+)(?P=q)[^\n]*\n(?P<body>.*?)\n[ \t]*(?P=tag)\b",
    re.S,
)


def _heredocs(command: str) -> tuple[str, dict[str, str]]:
    """The command with heredoc bodies removed, and {file path: body} for files it writes
    with ``cat > path <<'EOF'`` (so ``--json @path`` later in the same command can be read)."""
    files: dict[str, str] = {}

    def keep(m: re.Match) -> str:
        files[m.group("path").strip("'\"")] = m.group("body")
        return f"cat > {m.group('path')}"

    return _HEREDOC.sub(keep, command), files


def sql_from_bash(command: str) -> tuple[list[str], bool]:
    """(statements found, whether the command seems to run a write we couldn't extract)."""
    if not (_RUNNER.search(command) and _SQL_WRITE_ANYWHERE.search(command)):
        return [], False
    found: list[str] = []
    command, files = _heredocs(command)
    try:
        tokens = shlex.split(command)
    except ValueError:
        return [], True
    for i, tok in enumerate(tokens):
        val = None
        if tok in _SQL_FLAGS and i + 1 < len(tokens):
            val = tokens[i + 1]
        elif "=" in tok and tok.split("=", 1)[0] in _SQL_FLAGS:
            val = tok.split("=", 1)[1]
        elif tok == "--json" and i + 1 < len(tokens):
            raw = tokens[i + 1]
            if raw.startswith("@"):
                raw = files.get(raw[1:], "")
            try:
                body = json.loads(raw)
                if isinstance(body, dict) and isinstance(body.get("statement"), str):
                    val = body["statement"]
            except Exception:
                pass
        if val and _looks_like_sql(val):
            found.append(val)
    return found, not found


# ---- deciding one statement -----------------------------------------------------


class Context:
    """Lazy access to the project's config and backend."""

    def __init__(self, cwd: str | None, load_config: Callable | None = None, make_backend: Callable | None = None,
                 time_limit_s: float = 45.0):
        self.cwd = cwd
        self._load_config = load_config
        self._make_backend = make_backend
        self._config = None
        self._backend = None
        self.time_limit_s = time_limit_s
        self.last_error: str | None = None  # why the last backend call failed, for the reason shown

    @property
    def config(self):
        if self._config is None:
            if self._load_config:
                self._config = self._load_config(self.cwd)
            else:
                self._config = _load_project_config(self.cwd)
        return self._config

    def backend(self):
        if self._backend is None:
            if self._make_backend:
                self._backend = self._make_backend(self.config)
            else:
                from bricksentry.backends.base import make_backend

                self._backend = make_backend(self.config.backend)
        return self._backend

    def call(self, fn: Callable, *args):
        """Run a backend call with a time limit. Returns (ok, value)."""
        box: dict[str, Any] = {}

        def run():
            try:
                box["v"] = fn(*args)
            except Exception as e:  # noqa: BLE001
                box["e"] = e

        t = threading.Thread(target=run, daemon=True)
        t.start()
        t.join(self.time_limit_s)
        if t.is_alive():
            self.last_error = f"no answer from Databricks within {self.time_limit_s:g}s"
            return False, None
        if "e" in box:
            self.last_error = _short_error(box["e"])
            return False, None
        return True, box.get("v")


def _short_error(e: BaseException) -> str:
    text = " ".join(str(e).split()) or type(e).__name__
    return text if len(text) <= 200 else text[:197] + "..."


def _why(ctx) -> str:
    return getattr(ctx, "last_error", None) or "the Databricks call failed"


def _load_project_config(cwd: str | None):
    from bricksentry.config import DEFAULT_CONFIG_NAMES, Config

    env = os.environ.get("BRICKSENTRY_CONFIG")
    if env:
        return Config.load(env, warn=False)
    base = Path(cwd or os.getcwd())
    for name in DEFAULT_CONFIG_NAMES:
        p = base / name
        if p.exists():
            return Config.load(p, warn=False)
    return None


def _setting(cfg, key: str, default):
    h = getattr(cfg, "hook", None) or {}
    v = h.get(key, default)
    return default if v is None else v


def _parsed_write_target(sql: str, dialect: str) -> tuple[bool, str | None]:
    """(whether the statement writes, the table it writes to) by the SQL parser."""
    try:
        import sqlglot
        from sqlglot import exp

        root = sqlglot.parse_one(sql.strip().rstrip(";"), read=dialect)
    except Exception:
        return True, None  # can't tell: treat as a write whose target is unknown
    node = root.find(exp.Insert, exp.Merge, exp.Update, exp.Delete)
    if node is None:
        return False, None
    table = node.this if isinstance(node.this, exp.Table) else (node.this.find(exp.Table) if node.this else None)
    if not isinstance(table, exp.Table) or not table.name:
        return True, None
    return True, ".".join(p.name for p in table.parts)


def _configured(cfg, target: str) -> bool:
    """A table listed under ``tables:`` is production, even if ``sandbox_schema`` names its schema."""
    return any(ledger.norm_table(t) == target for t in (getattr(cfg, "tables", None) or {}))


def _dialect(cfg) -> str:
    return "duckdb" if str((cfg.backend or {}).get("type", "")).lower() == "duckdb" else "databricks"


def _summary(entry: dict[str, Any]) -> str:
    rules = ", ".join(entry.get("rules") or []) or "none"
    return (f"preview {entry.get('id')}: {entry.get('added', '?')} added, {entry.get('removed', '?')} removed, "
            f"{entry.get('changed', '?')} changed; rules: {rules}")


def decide_statement(sql: str, ctx: Context) -> Decision:
    cfg = ctx.config
    sql = _clean(sql)
    masked = _masked(sql.strip().rstrip().rstrip(";"), idents=True)
    if _SCRIPT.match(statement_head(masked[0])):
        if any(_SQL_WRITE_ANYWHERE.search(m) or _WRITE_WORD.search(m) for m in masked):
            return _ask("this is a SQL script (BEGIN, DECLARE, FOR, IF ...) that writes; the writes inside it "
                        "can't be matched to a preview. Run and preview each write as its own statement, or have "
                        "a person confirm it.")
        return NOTHING
    if any(";" in m for m in masked):
        return _ask("this runs more than one SQL statement, so it can't be matched to a preview. Run and preview "
                    "each write separately.")
    head = statement_head(masked[0])
    d = _DESTRUCTIVE.match(head)
    if d:
        hint = SAFE_ALTERNATIVES.get(d.group(1).upper(), "")
        return _ask(f"{d.group(1).upper()} can't be previewed, so a person should confirm it. {hint}".strip())
    sandbox = ledger.norm_table(cfg.sandbox_schema or "")
    u = _UNPREVIEWABLE.match(head)
    if u:
        kind = " ".join(u.group(1).upper().split())
        return _ask(f"{kind} runs or loads SQL that can't be previewed, so a person should confirm it.")
    m = _WRITE_RE.match(statement_head(sql))
    if not m:
        if _INDIRECT.match(head) and _WRITE_WORD.search(" ".join(masked)):
            found, target = _parsed_write_target(sql, _dialect(cfg))
            if not found:
                return NOTHING  # a read that only mentions the words
            if target is None:
                return _ask("this statement seems to write, but its target couldn't be read, so it can't be "
                            "matched to a preview.")
            target = ledger.norm_table(target)
            if sandbox and target.startswith(sandbox + ".") and not _configured(cfg, target):
                return NOTHING
            return _deny(f"this writes to {target} with a CTE, FROM clause or brackets in front of the write, "
                         "which bricksentry can't preview. Put the write first (for example "
                         f"INSERT INTO {target} WITH c AS (...) SELECT ... FROM c), preview that statement, then "
                         "run it unchanged.")
        if _STARTS_WITH_WRITE.match(head):
            return _ask("this looks like a write, but bricksentry doesn't recognise its form, so it can't be "
                        "matched to a preview. A person should confirm it.")
        return NOTHING  # a read, or a statement that creates a new table
    target = ledger.norm_table(m.group("target"))
    if sandbox and target.startswith(sandbox + ".") and not _configured(cfg, target):
        return NOTHING
    fp = ledger.fingerprint(sql, target, _dialect(cfg))
    if fp is None:
        return _ask(f"couldn't read this statement on {target}, so it can't be matched to a preview.")
    max_age = float(_setting(cfg, "max_age_minutes", 30)) * 60
    entry = ledger.find(fp, target, max_age)
    if entry is None:
        ok, exists = ctx.call(lambda: ctx.backend().table_exists(target))
        if ok and exists is False:
            return NOTHING  # a write that creates a new table: nothing to compare against
        return _deny(
            f"no preview of this exact statement on {target} in the last {int(max_age // 60)} minutes. Call "
            f"preview_write with this exact SQL and target {target} first, follow the verdict, then run the "
            "statement unchanged. If you just previewed it, the bricksentry server may be older than this hook "
            "(0.1.37) and not record previews: update it, or ask the user."
        )
    verdict = entry.get("verdict")
    if verdict == "block":
        return _deny(f"the preview of this statement was BLOCKED ({_summary(entry)}). Don't run it; tell the user "
                     "why and what would need to change.")
    if verdict == "needs_human":
        return _ask(f"the preview says NEEDS_HUMAN ({_summary(entry)}). Approve only if you've reviewed this change.")
    if verdict not in ("pass", "warn"):
        return _ask(f"the preview has an unknown verdict {verdict!r}.")
    who = entry.get("identity")
    if bool(_setting(cfg, "check_identity", True)) and isinstance(who, dict) and who.get("workspace"):
        ok, now_who = ctx.call(lambda: ctx.backend().identity())
        if not ok or not isinstance(now_who, dict):
            return _ask(f"couldn't confirm this write runs where the preview ran ({who.get('workspace')}): "
                        f"{_why(ctx)}. The hook connects to Databricks on its own, with the same profile or "
                        "environment variables as the bricksentry command line; check that it can sign in here.")
        if (now_who.get("workspace") or "") != who["workspace"]:
            return _deny(f"the preview of this statement ran on a different workspace ({who['workspace']}), not "
                         f"{now_who.get('workspace') or 'this one'}. Preview it here before running it.")
        if (now_who.get("user") or "") != (who.get("user") or ""):
            return _ask(f"the preview of this statement ran as {who.get('user') or 'another identity'}, not "
                        f"{now_who.get('user') or 'the current one'}. Approve only if that's expected.")
    base = entry.get("base_version")
    note = ""
    if bool(_setting(cfg, "check_version", True)) and base is not None:
        ok, now = ctx.call(lambda: ctx.backend().current_version(target))
        if not ok or now is None:
            return _ask(f"couldn't confirm {target} is unchanged since the preview (version {base}): {_why(ctx)}.")
        if int(now) != int(base):
            # OPTIMIZE / auto-compaction / VACUUM rewrite files but never rows: still the
            # data the preview saw. Anything else, or a history that can't be read, denies.
            ok2, same = ctx.call(lambda: ctx.backend().data_unchanged_between(target, int(base), int(now)))
            if not (ok2 and same is True):
                return _deny(f"{target} changed since the preview (version {base} -> {now}). Preview the statement "
                             "again before running it.")
            note = f"; {target} only had maintenance commits since (version {base} -> {now})"
    if bool(_setting(cfg, "check_sources", True)):
        recorded = entry.get("sources")
        if not isinstance(recorded, dict):
            return _deny("this preview was recorded by a bricksentry older than 0.1.39, which didn't note the "
                         "tables the statement reads. Preview the statement again with the current version, then "
                         "run it unchanged.")
        from bricksentry import sources

        problem = sources.check(ctx.backend, recorded, ctx.call)
        if problem:
            kind, reason = problem
            return _deny(reason) if kind == "deny" else _ask(reason + ". Approve only if you've checked.")
        note += f"; {sources.describe(recorded)}"
    return Decision("context", f"bricksentry: this write matches a preview that got {verdict.upper()} "
                               f"({_summary(entry)}{note}).")


# ---- the hook ------------------------------------------------------------------


def _is_ledger(p: str | None, cwd: str | None) -> bool:
    if not p:
        return False
    try:
        q = Path(p).expanduser()
        if not q.is_absolute():
            q = Path(cwd or os.getcwd()) / q
        return q.resolve() == ledger.path().resolve()
    except Exception:
        return False


# bricksentry.yml, .bricksentry.yml, bricksentry.yaml, or a glob that could match them (bricksentry.y*).
_CONFIG_MENTION = re.compile(r"\bbricksentry(\.ya?ml\b|\.y?[*?\[]|[*?\[])", re.I)


def _names_ledger(text: str) -> bool:
    """The ledger by name, by its folder (globs included: ~/.bricksentry/prev*.jsonl), or by its path."""
    if not text:
        return False
    p = ledger.path()
    return (p.name in text or str(p) in text or str(p.parent) in text
            or bool(re.search(r"\.bricksentry/[^\s'\"]*[*?\[]", text))
            or bool(re.search(r"\.bricksentry/prev", text)))


def _is_config(p: str | None, cwd: str | None) -> bool:
    """A config file by name, or any path that resolves to one (a symlink named cfg.yml, say)."""
    if not p:
        return False
    from bricksentry.config import DEFAULT_CONFIG_NAMES

    if Path(str(p)).name.lower() in DEFAULT_CONFIG_NAMES:
        return True
    try:
        q = Path(str(p)).expanduser()
        if not q.is_absolute():
            q = Path(cwd or os.getcwd()) / q
        r = q.resolve()
        if r.name.lower() in DEFAULT_CONFIG_NAMES:
            return True
        env = os.environ.get("BRICKSENTRY_CONFIG")
        return bool(env) and r == Path(env).expanduser().resolve()
    except Exception:
        return False


# A config name built in pieces by a script: 'bricks' + 'entry.yml', or prefix + 'entry.yaml'.
# (A name spelled with chr() or read from elsewhere still gets past this; see the module docstring.)
_CONFIG_PIECES = re.compile(r"bricks\W+entry|(?<!bricks)entry\.ya?ml\b", re.I)


def _mentions_config(text: str, cwd: str | None) -> bool:
    """The command or script names a config file: by name, in pieces, or through a symlink
    to it among the paths it names."""
    if _CONFIG_MENTION.search(text) or _CONFIG_PIECES.search(text):
        return True
    for tok in re.findall(r"[\w./~-]+\.ya?ml\b", text, re.I):
        if _is_config(tok, cwd):
            return True
    return False


def decide(event: dict[str, Any], load_config: Callable | None = None, make_backend: Callable | None = None,
           time_limit_s: float = 45.0) -> Decision:
    tool = str(event.get("tool_name") or "")
    ti = event.get("tool_input") or {}
    if not isinstance(ti, dict):
        return NOTHING
    cwd = event.get("cwd")

    # The ledger is written by bricksentry only; an agent editing it could fake a preview.
    if tool in _EDIT_TOOLS:
        if _is_ledger(ti.get("file_path"), cwd) or _is_ledger(ti.get("notebook_path"), cwd):
            return _deny("the preview ledger is written by bricksentry only.")
        body = " ".join(str(ti.get(k) or "") for k in ("content", "new_string", "new_source"))
        body += " ".join(str(e.get("new_string") or "") for e in (ti.get("edits") or []) if isinstance(e, dict))
        if _names_ledger(body):
            return _deny("this file names the preview ledger, which is written by bricksentry only.")
        # bricksentry.yml decides what the hook checks: an agent must not loosen it.
        if _is_config(ti.get("file_path"), cwd) or _is_config(ti.get("notebook_path"), cwd):
            return _deny("bricksentry.yml sets what this hook checks, so an agent doesn't edit it. Ask the user to "
                         "make the change.")
        if _CONFIG_WRITER.search(body) and _mentions_config(body, cwd):
            return _ask("this file writes bricksentry.yml, which sets what this hook checks. A person should "
                        "confirm it.")
    if tool == "Bash":
        cmd = str(ti.get("command") or "")
        if _names_ledger(cmd):
            return _deny("the preview ledger is written by bricksentry only.")
        redirected = re.findall(r">{1,2}\s*['\"]?([^\s'\"|;&>]+)", cmd)
        if (_CONFIG_WRITER.search(cmd) and _mentions_config(cmd, cwd)) or any(_is_config(t, cwd) for t in redirected):
            return _ask("this command touches bricksentry.yml, which sets what this hook checks. A person should "
                        "confirm it.")

    if _OWN_TOOL.match(tool):
        return NOTHING

    statements: list[str] = []
    unparsed = False
    ctx = Context(cwd, load_config, make_backend, time_limit_s)
    if tool == "Bash":
        statements, unparsed = sql_from_bash(str(ti.get("command") or ""))
    elif tool.startswith("mcp__"):
        known = any(re.search(p, tool) for p in DEFAULT_SQL_TOOLS)
        if not known:
            cfg = ctx.config
            extra = [str(p) for p in (_setting(cfg, "sql_tools", []) or [])] if cfg is not None else []
            known = any(re.search(p, tool) for p in extra)
        if not known:
            return NOTHING
        statements = sql_from_mcp(ti, deep=True)
        if not statements:
            return NOTHING
    else:
        return NOTHING
    if not statements and not unparsed:
        return NOTHING

    cfg = ctx.config
    if cfg is None or not bool(_setting(cfg, "enabled", True)):
        return NOTHING
    if unparsed:
        return _ask("this command seems to run a SQL write, but the statement can't be taken out of it to match a "
                    "preview. Run the statement through a SQL tool, or have a person confirm it.")
    worst = NOTHING
    for sql in statements:
        d = decide_statement(sql, ctx)
        if ORDER[d.kind] > ORDER[worst.kind]:
            worst = d
    return worst


def main(stdin=None, stdout=None) -> int:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    try:
        event = json.loads(stdin.read() or "{}")
        d = decide(event if isinstance(event, dict) else {})
    except Exception as e:  # never let a bug in the hook silently allow a write
        d = _ask(f"the hook couldn't check this call ({type(e).__name__}: {str(e)[:200]}).")
    out = d.output()
    if out:
        stdout.write(json.dumps(out))
    return 0
