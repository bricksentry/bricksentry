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
      check_governance: true   # deny when the target's tags, masks, row filter or owner changed since
      sql_tools: []            # extra regexes for MCP tool names that run SQL
      skip_tools: []           # regexes for MCP tools whose SQL doesn't reach Databricks

Checking versions narrows the time between the preview and the write to the moment between
the hook's check and the write itself; it doesn't make the two atomic. A table can still
change in that moment. See ``bricksentry.sources``.

What it can't see: SQL run from a Python file or notebook (``spark.sql``), or SQL in an
unusual field of an MCP tool it doesn't recognise (a write in such a tool's ``statement``,
``sql`` or ``query`` field asks, naming the tool for ``sql_tools`` or ``skip_tools``). For a guarantee, give the agent's Databricks identity no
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


# Above this many characters a shell command that runs a SQL write isn't split into words (Python's
# shlex slows down sharply on very long input); it asks instead. Real commands are far shorter.
MAX_SHELL_CHARS = 100_000


_FILE_FLAGS = {"-f", "--file"}
_STDIN = {"-", "/dev/stdin"}
_SEPARATORS = {";", "&&", "||", "&", "(", ")", "\n"}
_RUNNER_NAMES = {"databricks", "dbsqlcli", "dbsql"}
_UNKNOWN = object()  # SQL the hook can't see: a pipe from a program, a missing or unreadable file


def _writes(text: str) -> bool:
    try:
        return bool(_SQL_WRITE_ANYWHERE.search(_masked(_clean(text))[0]))
    except Exception:  # unreadable (an unclosed quote): let decide_statement ask
        return True


def _names_file(val: str) -> bool:
    """A value of ``-e`` that is a file name (``update.sql``, ``./x``, ``$F``) rather than SQL."""
    return val not in _STDIN and not re.search(r"\s", val) and bool(re.search(r"[./~$`]", val))


def _read_file(path: str, cwd: str | None, files: dict[str, str], moved: bool, log: list | None = None) -> Any:
    """The text of a local file a command hands to a SQL runner, _UNKNOWN if it can't be read, or
    None if there is no such file. ``log`` collects the paths read from disk."""
    if path in files:
        return files[path]
    if log is not None:
        log.append(path)
    if "$" in path or "`" in path:
        return _UNKNOWN
    path = os.path.expanduser(path)
    if not os.path.isabs(path):
        if cwd is None or moved:  # no folder to resolve it against, or the command changed folder
            return _UNKNOWN
        path = os.path.join(cwd, path)
    if not os.path.lexists(path):
        return None
    try:
        if not os.path.isfile(path) or os.path.getsize(path) > MAX_SHELL_CHARS:
            return _UNKNOWN
        with open(path, encoding="utf-8") as f:
            return f.read(MAX_SHELL_CHARS + 1)
    except (OSError, UnicodeDecodeError):
        return _UNKNOWN


def _stages(command: str) -> list[list[list[str]]]:
    """The command as pipelines, each a list of stages (lists of words and redirections)."""
    lex = shlex.shlex(command, posix=True, punctuation_chars="();<>|&\n")  # a newline separates commands
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    pipelines: list[list[list[str]]] = [[[]]]
    for tok in lex:
        if tok in _SEPARATORS:
            pipelines.append([[]])
        elif tok in ("|", "|&"):
            pipelines[-1].append([])
        else:
            pipelines[-1][-1].append(tok)
    return [[st for st in p if st] for p in pipelines if any(p)]


def _stdout_of(stage: list[str], cwd: str | None, files: dict[str, str], moved: bool, log: list | None = None) -> Any:
    """What a stage before a pipe prints, when that can be known (cat of files, echo, printf)."""
    if not stage:
        return _UNKNOWN
    name, args = os.path.basename(stage[0]), stage[1:]
    if name == "cat" and args and not any(a.startswith("-") and a != "-" for a in args):
        parts = [_read_file(a, cwd, files, moved, log) for a in args]
        if any(p is None or p is _UNKNOWN for p in parts):
            return _UNKNOWN
        return "\n".join(parts)
    if name in ("echo", "printf") and not any(a in ("<", "<<", "<<<", "$(") for a in args):
        words = [a for a in args if a not in ("-n", "-e", "-E")]
        return " ".join(words)
    return _UNKNOWN


def _stdin_text(stdin: tuple | None, before: list[str] | None, cwd: str | None, files: dict[str, str],
                moved: bool, log: list | None = None) -> Any:
    """What a runner reads on its input: a ``<`` file, the stage piped into it, or nothing."""
    if stdin is not None:
        if stdin[0] == "file":
            text = _read_file(stdin[1], cwd, files, moved, log)
            return _UNKNOWN if text is None else text
        return _UNKNOWN
    if before is not None:
        return _stdout_of(before, cwd, files, moved, log)
    return None  # nothing piped in: the runner reads an empty input


# Commands that may come before a SQL write in the same shell command: they finish at once, so the
# write still runs right after the check. Anything else (sleep, a script, a loop, read) could wait.
_SETUP = {"cd", "pushd", "popd", "export", "set", "unset", "echo", "printf", "mkdir", "true", ":"}
_LAUNCHERS = {"env", "uvx", "uv", "run", "pipx", "exec", "command"}
_ASSIGNMENT = re.compile(r"^[A-Za-z_]\w*=")


def _not_alone(command: str) -> str | None:
    """Why a shell command doesn't run its SQL write right away, or None when it does: only quick setup
    (``cd``, ``export``, writing a file with ``cat > f <<EOF``) may come first, and the write may not be
    sent to the background."""
    command, _ = _heredocs(command)
    if len(command) > MAX_SHELL_CHARS:
        return "this command is too long to check"
    lex = shlex.shlex(command, posix=True, punctuation_chars="();<>|&\n")
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    try:
        tokens = list(lex)
    except ValueError:
        return "this command can't be read"
    pipelines: list[tuple[list[list[str]], str]] = []  # (stages, the separator after it)
    stages: list[list[str]] = [[]]
    for tok in tokens + ["\n"]:
        if tok in _SEPARATORS:
            pipelines.append(([st for st in stages if st], tok))  # empty ones keep the separators, ") &"
            stages = [[]]
        elif tok in ("|", "|&"):
            stages.append([])
        else:
            stages[-1].append(tok)

    def words(stage: list[str]) -> list[str]:
        out, i = [], 0
        while i < len(stage):
            if stage[i] in ("<", ">", ">>", ">&", "&>", "<<", "<<-", "<<<"):
                i += 2
                continue
            out.append(stage[i])
            i += 1
        return out

    for p_i, (stages, sep) in enumerate(pipelines):
        if not stages:
            continue
        at = None
        for n, stage in enumerate(stages):
            w = words(stage)
            k = next((k for k, x in enumerate(w) if os.path.basename(x) in _RUNNER_NAMES), None)
            if k is not None:
                at = (n, w, k)
                break
        if at is None:
            for stage in stages:
                w = [x for x in words(stage) if not _ASSIGNMENT.match(x)]
                name = os.path.basename(w[0]) if w else ""
                writes_file = name == "cat" and any(t in (">", ">>") for t in stage)
                if w and name not in _SETUP and not writes_file:
                    return f"`{w[0]}` runs before the write in the same command and could delay it"
            continue
        n, w, k = at
        for stage in stages[:n]:  # what feeds the runner: a file or text, nothing that waits
            first = os.path.basename(words(stage)[0]) if words(stage) else ""
            if first not in ("cat", "echo", "printf"):
                return f"`{first}` feeds the write and could delay it"
        odd = [x for x in w[:k] if not _ASSIGNMENT.match(x) and os.path.basename(x) not in _LAUNCHERS]
        if odd:
            return f"`{odd[0]}` wraps the write and could delay it"
        background = sep == "&"
        for later, later_sep in pipelines[p_i + 1:]:  # "( write ) &": the "&" comes after the ")"
            if later:
                break
            background = background or later_sep == "&"
        if background:
            return "this command sends the write to the background"
        return None
    return None


def sql_from_bash(command: str, cwd: str | None = None) -> tuple[list[str], bool]:
    """(statements found, whether the command seems to run SQL we couldn't read).

    Besides SQL written into the command (``-e "..."``, ``--json '{...}'``), this reads SQL a runner
    takes from a local file (``dbsqlcli -e file.sql``, ``< file.sql``, ``cat file.sql |``,
    ``--json @file``). SQL piped in from another program can't be read, so it counts as unread."""
    if not _RUNNER.search(command):
        return [], False
    inline_write = bool(_SQL_WRITE_ANYWHERE.search(command))
    if len(command) > MAX_SHELL_CHARS:
        return [], True
    found: list[str] = []
    unknown = False
    read: list[str] = []  # files read from disk: changed by the same command, they aren't what runs
    command, files = _heredocs(command)
    try:
        pipelines = _stages(command)
    except ValueError:
        return [], True

    def take(text: Any) -> None:
        nonlocal unknown
        if text is _UNKNOWN:
            unknown = True
        elif isinstance(text, str) and _writes(text):
            found.append(text)

    def take_json(raw: Any) -> None:
        nonlocal unknown
        if raw is _UNKNOWN:
            unknown = True
            return
        try:
            body = json.loads(raw)
        except Exception:
            return
        if isinstance(body, dict) and isinstance(body.get("statement"), str):
            take(body["statement"])

    def rd(path: str) -> Any:
        return _read_file(path, cwd, files, moved, read)

    def stdin_of(stdin: Any, before: Any) -> Any:
        return _stdin_text(stdin, before, cwd, files, moved, read)

    moved = False
    for pipeline in pipelines:
        for n, stage in enumerate(pipeline):
            words, stdin, i = [], None, 0
            while i < len(stage):
                tok = stage[i]
                if tok == "<" and i + 1 < len(stage):
                    stdin = ("file", stage[i + 1])
                    i += 2
                    continue
                if tok in ("<<", "<<-", "<<<"):
                    stdin = ("unknown", None)
                    i += 2
                    continue
                if tok in (">", ">>", ">&", "&>") and i + 1 < len(stage):
                    i += 2
                    continue
                words.append(tok)
                i += 1
            if words and os.path.basename(words[0]) in ("cd", "pushd", "popd"):
                moved = True
                continue
            script = _wrapped_script(words)
            if script is not None:  # bash -c '...', sh -c, eval: read the script it runs
                inner, inner_unknown = sql_from_bash(script, None if moved else cwd)
                found += inner
                unknown = unknown or inner_unknown
                continue
            at = next((k for k, w in enumerate(words) if os.path.basename(w) in _RUNNER_NAMES), None)
            if at is None:
                continue
            before = pipeline[n - 1] if n > 0 else None
            args = words[at + 1:]
            is_dbsqlcli = os.path.basename(words[at]) == "dbsqlcli"
            is_query = os.path.basename(words[at]) == "databricks" and "aitools" in args and "query" in args
            executes = False
            for k, tok in enumerate(args):
                flag, val = tok, args[k + 1] if k + 1 < len(args) else None
                if "=" in tok and tok.split("=", 1)[0] in _SQL_FLAGS | _FILE_FLAGS | {"--json"}:
                    flag, val = tok.split("=", 1)
                if val is None:
                    continue
                if flag in _SQL_FLAGS:
                    executes = True
                    if _names_file(val):  # dbsqlcli runs a file when the value names one
                        text = rd(val)
                        if text is None and (val.endswith(".sql") or "/" in val or moved or cwd is None):
                            text = _UNKNOWN
                        take(text)
                    elif _looks_like_sql(val):
                        take(val)
                    elif val in _STDIN:
                        take(stdin_of(stdin, before))
                    elif "$(" in val or "`" in val:  # SQL a subshell prints: can't be read here
                        unknown = True
                elif flag in _FILE_FLAGS and (is_dbsqlcli or is_query):
                    executes = True
                    take(stdin_of(stdin, before) if val in _STDIN else (rd(val) or _UNKNOWN))
                elif flag == "--json":
                    if val.startswith("@"):
                        path = val[1:]
                        raw = stdin_of(stdin, before) if path in _STDIN else rd(path)
                        if raw is _UNKNOWN or raw is None:
                            # Only a request to the SQL API matters; other API calls (jobs, clusters) don't.
                            if any("sql" in a.lower() for a in args):
                                unknown = True
                        else:
                            take_json(raw)
                    else:
                        take_json(val)
            if is_query and not executes:
                # databricks experimental aitools tools query <SQL or file>, or SQL on its input
                for val in _positionals(args[args.index("query") + 1:]):
                    executes = True
                    if _names_file(val):
                        text = rd(val)
                        take(_UNKNOWN if text is None else text)
                    elif _looks_like_sql(val):
                        take(val)
                    elif val in _STDIN:
                        take(stdin_of(stdin, before))
                    elif "$(" in val or "`" in val:
                        unknown = True
                if not executes:
                    take(stdin_of(stdin, before))
            if is_dbsqlcli and not executes and (stdin is not None or n > 0):
                take(stdin_of(stdin, before))  # dbsqlcli with no -e reads statements from its input
    if inline_write and not found:
        unknown = True
    # A file read here that the same command also names elsewhere (cat a > f, cp, sed -i, tee) may be
    # changed before the runner reads it: what was read now isn't necessarily what runs.
    if read:
        tokens = [t for p in pipelines for st in p for t in st]
        if any(sum(1 for t in tokens if t == path or t.endswith("/" + path.lstrip("./"))) > 1 for path in set(read)):
            unknown = True
    return found, unknown


_SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}

# Environment variables and runner flags that pick the Databricks workspace or sign-in a command uses.
_WORKSPACE_VARS = {"DATABRICKS_CONFIG_PROFILE", "DATABRICKS_HOST", "DATABRICKS_TOKEN", "DATABRICKS_CONFIG_FILE",
                   "DATABRICKS_CLIENT_ID", "DATABRICKS_CLIENT_SECRET", "DATABRICKS_AUTH_TYPE",
                   "DATABRICKS_SERVER_HOSTNAME", "DATABRICKS_HTTP_PATH"}
_WORKSPACE_FLAGS = {"--profile": "DATABRICKS_CONFIG_PROFILE", "-p": "DATABRICKS_CONFIG_PROFILE",
                    "--hostname": "DATABRICKS_HOST", "--host": "DATABRICKS_HOST", "--http-path": None,
                    "--access-token": None, "--token": None}


def _same_value(var: str | None, value: str, backend: dict | None = None) -> bool:
    """Whether a command's value matches what the hook and the preview use: their environment, or the
    profile or host in bricksentry.yml's backend."""
    if var is None:
        return False
    mine = os.environ.get(var)
    if mine is None and backend:
        mine = backend.get({"DATABRICKS_CONFIG_PROFILE": "profile", "DATABRICKS_HOST": "host"}.get(var, ""))
    if mine is None:
        return False
    if var == "DATABRICKS_HOST":
        def host(v: str) -> str:
            return re.sub(r"^https?://", "", v.strip()).rstrip("/").lower()
        return host(mine) == host(value)
    return mine == value


def _other_workspace(command: str, backend: dict | None = None) -> str | None:
    """What in a shell command picks its own Databricks workspace or sign-in (a profile, host or token
    other than the hook's), or None. A preview ran somewhere else, so it can't vouch for that write."""
    if len(command) > MAX_SHELL_CHARS:
        return None
    command, _ = _heredocs(command)
    try:
        pipelines = _stages(command)
    except ValueError:
        return None
    for pipeline in pipelines:
        for stage in pipeline:
            runner = next((k for k, w in enumerate(stage) if os.path.basename(w) in _RUNNER_NAMES), None)
            for k, w in enumerate(stage):
                m = re.match(r"^([A-Za-z_]\w*)=(.*)$", w)
                if m and m.group(1) in _WORKSPACE_VARS and not _same_value(m.group(1), m.group(2), backend):
                    return f"it sets {m.group(1)}"
                if runner is None or k <= runner or not w.startswith("-"):
                    continue
                flag, val = (w.split("=", 1) + [None])[:2] if "=" in w else (w, stage[k + 1] if k + 1 < len(stage) else "")
                if flag == "-p" and os.path.basename(stage[runner]) != "databricks":
                    continue
                if flag in _WORKSPACE_FLAGS and not _same_value(_WORKSPACE_FLAGS[flag], val or "", backend):
                    return f"it passes {flag}"
    return None


# Databricks CLI commands that drop or change data, or run code, without a SQL statement to preview.
_CLI_DELETE_GROUPS = {"tables", "schemas", "catalogs", "volumes", "registered-models", "model-versions",
                      "online-tables", "vector-search-indexes", "materialized-features"}
_CLI_RUNS = {"jobs": {"run-now", "submit", "repair-run"}, "pipelines": {"start-update", "reset", "full-refresh"},
             "bundle": {"run", "destroy"}, "fs": {"rm", "mv"}, "workspace": set()}
_CLI_GLOBAL_FLAGS = {"-p", "--profile", "-o", "--output", "-t", "--target", "--log-level", "--log-file"}


def _cli_change(command: str) -> str | None:
    """The Databricks CLI command in a shell command that changes data without SQL, or None."""
    if len(command) > MAX_SHELL_CHARS:
        return None
    command, _ = _heredocs(command)
    try:
        pipelines = _stages(command)
    except ValueError:
        return None
    for pipeline in pipelines:
        for stage in pipeline:
            words = [w for w in stage]
            script = _wrapped_script(words)
            if script is not None:
                inner = _cli_change(script)
                if inner:
                    return inner
                continue
            at = next((k for k, w in enumerate(words) if os.path.basename(w) == "databricks"), None)
            if at is None:
                continue
            rest, skip = [], False
            for w in words[at + 1:]:
                if skip:
                    skip = False
                    continue
                if w.startswith("-"):
                    skip = "=" not in w and w in _CLI_GLOBAL_FLAGS
                    continue
                rest.append(w)
            if len(rest) < 2:
                continue
            group, verb = rest[0], rest[1]
            shown = f"databricks {group} {verb}"
            if group in _CLI_DELETE_GROUPS and verb == "delete":
                return shown
            if group in _CLI_RUNS and verb in _CLI_RUNS[group]:
                return shown
            if group == "api" and verb in ("delete", "put", "patch", "post") and len(rest) > 2:
                path = rest[2].lower()
                if "/sql/statements" in path:
                    continue  # SQL sent to the SQL API is read as SQL
                if "unity-catalog" in path or re.search(r"/jobs/(run-now|runs/submit)|/pipelines/[^/]+/updates", path):
                    return f"databricks api {verb} {rest[2]}"
    return None


def _wrapped_script(words: list[str]) -> str | None:
    """The script a stage hands to a shell (``bash -c '...'``, ``sh -lc``) or to ``eval``, else None."""
    if not words:
        return None
    name = os.path.basename(words[0])
    if name == "eval":
        return " ".join(words[1:])
    if name in _SHELLS:
        for k, w in enumerate(words[1:], 1):
            if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", w) and k + 1 < len(words):
                return words[k + 1]
    return None


_VALUE_FLAGS = {"-f", "--file", "-p", "--profile", "-o", "--output", "-t", "--target", "--warehouse-id", "-w",
                "--catalog", "--schema", "--max-rows", "--timeout"}


def _positionals(args: list[str]) -> list[str]:
    """Arguments that aren't flags or flag values."""
    out, skip = [], False
    for a in args:
        if skip:
            skip = False
            continue
        if a.startswith("-") and a not in _STDIN:
            skip = "=" not in a and a in _VALUE_FLAGS
            continue
        out.append(a)
    return out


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
        if "." not in target:
            return _deny(f"no preview of this statement, and {target} has no schema in its name, so bricksentry "
                         "can't tell which table it writes to. Use the full name (schema.table or "
                         "catalog.schema.table), preview that statement, then run it unchanged.")
        if hasattr(ctx.backend(), "table_missing"):
            ok, missing = ctx.call(lambda: ctx.backend().table_missing(target))
        else:  # a minimal backend
            ok, exists = ctx.call(lambda: ctx.backend().table_exists(target))
            missing = exists is False
        if ok and missing is True:
            return NOTHING  # the engine says the table doesn't exist: nothing to compare against
        return _deny(
            f"no preview of this exact statement on {target} in the last {int(max_age // 60)} minutes. Call "
            f"preview_write with this exact SQL and target {target} first, follow the verdict, then run the "
            "statement unchanged. If you just previewed it, the bricksentry server may be older than this hook "
            "(0.1.37) and not record previews: update it, or ask the user."
        )
    recorded_config = entry.get("config")
    if recorded_config is None:
        return _deny("this preview was recorded by a bricksentry older than 0.1.58, which didn't note the config it "
                     "used. Preview the statement again, then run it unchanged.")
    if recorded_config != ledger.config_fingerprint(cfg):
        return _deny("this preview was made with a different bricksentry config (another file, policy, table "
                     "settings or thresholds) than the one this check uses, so its verdict doesn't apply. Preview "
                     "the statement again with the project's bricksentry.yml.")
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
    note = ""
    if bool(_setting(cfg, "check_version", True)):
        # OPTIMIZE / auto-compaction / VACUUM rewrite files but never rows: still the data the
        # preview saw. Anything else, a recreated table, or a version that can't be read stops.
        problem = ledger.check_target(ctx.backend, {**entry, "target": entry.get("target") or target}, ctx.call)
        if problem:
            kind, reason = problem
            if kind == "ok":
                note = f"; {reason}"
            elif kind == "deny":
                return _deny(f"{reason}. Preview the statement again before running it.")
            else:
                return _ask(f"{reason}: {_why(ctx)}.")
    if bool(_setting(cfg, "check_governance", True)):
        problem = _governance_problem(ctx, entry, target)
        if problem:
            kind, reason = problem
            return _deny(reason) if kind == "deny" else _ask(f"{reason}: {_why(ctx)}.")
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


def _governance_problem(ctx: Context, entry: dict[str, Any], target: str) -> tuple[str, str] | None:
    """Did the target's tags, masks, row filter or owner change since the preview? Such changes make no
    new table version, so the version check can't see them."""
    if not hasattr(ctx.backend(), "governance"):
        return None  # a minimal backend
    ok, now = ctx.call(lambda: ctx.backend().governance(target))
    if ok and now is None:
        return None  # an engine without them (DuckDB)
    if "governance" not in entry:
        return "deny", (f"this preview was recorded by a bricksentry older than 0.1.57, which didn't note the tags, "
                        f"masks, row filter and owner of {target}. Preview the statement again")
    recorded = entry.get("governance")
    if not isinstance(recorded, dict) or "unreadable" in recorded:
        return "ask", f"the preview couldn't read the tags, masks, row filter and owner of {target}"
    if not ok:
        return "ask", f"couldn't read the tags, masks, row filter and owner of {target} now"
    change = ledger.governance_change(recorded, ledger.governance_record(now) or {})
    if change:
        return "deny", (f"the governance of {target} changed since the preview ({change}). Tags, masks and row "
                        "filters change what a write may do and make no new table version. Preview the statement "
                        "again")
    return None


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


# Programs that only print what they read. Not awk, sort or uniq: they can write files themselves.
_READERS = {"cat", "head", "tail", "grep", "egrep", "rg", "jq", "wc", "ls", "stat", "file", "cut", "column"}


def _only_reads(command: str) -> bool:
    """A command made only of programs that read and print (``tail -5 previews.jsonl | jq .``), with no
    redirection, ``-i`` edit or ``awk`` output file, so it can't change the ledger."""
    if re.search(r"[<>`]|\$\(|\s-\w*i\b|--in-place|\bsystem\s*\(|\bprint\s*>|tee", command):
        return False
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars="();<>|&\n")
        lex.whitespace = " \t\r"
        lex.whitespace_split = True
        tokens = list(lex)
    except ValueError:
        return False
    starts, first = [], True
    for tok in tokens:
        if tok in _SEPARATORS or tok in ("|", "|&"):
            first = True
        elif first:
            starts.append(os.path.basename(tok))
            first = False
    return bool(starts) and all(name in _READERS for name in starts)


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
    # A wildcard that matches the config's name (*.yml, p2/*.y*ml, *): it reaches the file without naming it.
    import fnmatch

    from bricksentry.config import DEFAULT_CONFIG_NAMES

    for tok in re.findall(r"[^\s'\"|;&<>()]*[*?\[][^\s'\"|;&<>()]*", text):
        base = tok.rsplit("/", 1)[-1]
        if base and any(fnmatch.fnmatch(n, base) for n in DEFAULT_CONFIG_NAMES):
            return True
    return False


def _no_config(event: dict[str, Any]) -> Decision:
    """No bricksentry.yml for a SQL write. The Claude Code hook is installed for every project, so a
    project without one isn't checked; a caller that set ``require_config`` (the Omnigent policy, turned
    on for one project) denies instead, because a missing or misnamed file must not switch it off."""
    if event.get("require_config"):
        where = event.get("cwd") or os.getcwd()
        return _deny(f"no bricksentry.yml in {where}, so this SQL write can't be checked. Put the config back "
                     "(or fix project_dir), then preview the write.")
    return NOTHING


_SEARCH_TOOL = re.compile(r"(?i)search|find|lookup")
_OTHER_SHELL_TOOLS = {"PowerShell", "Monitor"}
# A tool name without a server prefix that runs SQL: execute_sql, run_sql, sql_query, run_statement.
_PLAIN_SQL_TOOL = re.compile(r"(?i)^(?!.*(search|find|lookup)).*(sql|statement)")
# Claude Code's own tools: none runs SQL (Bash, PowerShell and Monitor are read as shell commands).
_CLAUDE_CODE_TOOLS = {"Read", "Write", "Edit", "MultiEdit", "NotebookEdit", "NotebookRead", "Glob", "Grep", "LS",
                      "WebFetch", "WebSearch", "Task", "Agent", "TodoWrite", "TodoRead", "ExitPlanMode",
                      "ToolSearch", "Skill", "SlashCommand", "BashOutput", "KillShell", "KillBash"}


def _sql_key(key: Any) -> bool:
    """A field name that holds SQL in some tool: any case, with or without _ or -."""
    k = re.sub(r"[^a-z]", "", str(key).lower())
    return k == "q" or k.endswith("commandtext") or any(w in k for w in ("sql", "statement", "query", "queries"))


def _sql_field_texts(value: Any, inside: bool = False, depth: int = 0) -> list[str]:
    """Strings under SQL-named fields, at any depth (lists, nested objects such as request.sql)."""
    if depth > 6:
        return []
    if isinstance(value, str):
        return [value] if inside else []
    if isinstance(value, dict):
        out: list[str] = []
        for k, v in value.items():
            out += _sql_field_texts(v, inside or _sql_key(k), depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [t for v in value for t in _sql_field_texts(v, inside, depth + 1)]
    return []


def config_digest(cwd: str | None) -> str | None:
    """A hash of the bricksentry.yml the hook would read from ``cwd``, or None if there's none."""
    import hashlib

    from bricksentry.config import DEFAULT_CONFIG_NAMES

    env = os.environ.get("BRICKSENTRY_CONFIG")
    paths = [Path(env)] if env else [Path(cwd or os.getcwd()) / n for n in DEFAULT_CONFIG_NAMES]
    for p in paths:
        try:
            return hashlib.sha256(p.read_bytes()).hexdigest()
        except OSError:
            continue
    return None


def _config_changed(event: dict[str, Any]) -> Decision | None:
    """A deny when the caller recorded the config at the start (``config_digest``) and it differs now."""
    expected = event.get("config_digest")
    if expected and config_digest(event.get("cwd")) != expected:
        return _deny("bricksentry.yml changed since this session started, so SQL writes are denied. If a person "
                     "made the change, restart the agent to use it.")
    return None


def _unknown_sql_tool(tool: str, ti: dict[str, Any], ctx: Context, event: dict[str, Any]) -> Decision:
    """An MCP tool that isn't a known SQL tool, but whose usual SQL field holds a write. It may run on
    Databricks under a server name bricksentry doesn't recognise, so a person decides, and is told how
    to name it either way."""
    if _SEARCH_TOOL.search(tool.rsplit("__", 1)[-1]):
        return NOTHING  # a search, find or lookup tool: its query is text to look for, not SQL to run
    if not any(_looks_like_sql(t) and _writes(t) for t in _sql_field_texts(ti)):
        return NOTHING
    cfg = ctx.config
    if cfg is None:
        return _no_config(event)
    changed = _config_changed(event)
    if changed:
        return changed
    if not bool(_setting(cfg, "enabled", True)):
        return NOTHING
    skip = [str(p) for p in (_setting(cfg, "skip_tools", []) or [])]
    if any(re.search(p, tool) for p in skip):
        return NOTHING
    return _ask(f"{tool} isn't a SQL tool bricksentry recognises, but it sends a SQL write, so it wasn't matched "
                "to a preview. If it runs on Databricks, add a regex for it to hook.sql_tools in bricksentry.yml "
                "so it's checked; if it doesn't, add one to hook.skip_tools.")


def decide(event: dict[str, Any], load_config: Callable | None = None, make_backend: Callable | None = None,
           time_limit_s: float = 45.0) -> Decision:
    tool = str(event.get("tool_name") or "")
    ti = event.get("tool_input") or {}
    if not isinstance(ti, dict):
        return NOTHING
    cwd = event.get("cwd")
    if tool in _OTHER_SHELL_TOOLS:  # Claude Code's PowerShell and Monitor run commands like Bash
        tool, ti = "Bash", {"command": str(ti.get("command") or "")}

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
        if _names_ledger(cmd) and not _only_reads(cmd):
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
        change = _cli_change(str(ti.get("command") or ""))
        if change:
            cfg = ctx.config
            if cfg is None:
                return _no_config(event)
            if not bool(_setting(cfg, "enabled", True)):
                return NOTHING
            return _ask(f"`{change}` changes data (or runs code) on Databricks without a SQL statement bricksentry "
                        "can preview. A person should run it, or confirm it.")
        statements, unparsed = sql_from_bash(str(ti.get("command") or ""), cwd)
    elif tool.startswith("mcp__"):
        known = any(re.search(p, tool) for p in DEFAULT_SQL_TOOLS)
        if not known:
            cfg = ctx.config
            extra = [str(p) for p in (_setting(cfg, "sql_tools", []) or [])] if cfg is not None else []
            known = any(re.search(p, tool) for p in extra)
        if not known:
            return _unknown_sql_tool(tool, ti, ctx, event)
        statements = sql_from_mcp(ti, deep=True)
        if not statements:
            return NOTHING
    elif _PLAIN_SQL_TOOL.search(tool):  # execute_sql, run_sql, query from a harness without mcp__ names
        statements = sql_from_mcp(ti, deep=True)
        if not statements:
            return NOTHING
    elif tool not in _CLAUDE_CODE_TOOLS:
        return _unknown_sql_tool(tool, ti, ctx, event)
    else:
        return NOTHING
    if not statements and not unparsed:
        return NOTHING

    cfg = ctx.config
    if cfg is None:
        return _no_config(event) if unparsed or any(_writes(sql) for sql in statements) else NOTHING
    if unparsed or any(_writes(sql) for sql in statements):
        changed = _config_changed(event)
        if changed:
            return changed
    if not bool(_setting(cfg, "enabled", True)):
        return NOTHING
    if unparsed:
        return _ask("this command seems to run a SQL write, but the statement can't be taken out of it to match a "
                    "preview. Run the statement through a SQL tool, or have a person confirm it.")
    if tool == "Bash":
        writes = [sql for sql in statements if _writes(sql)]
        if len(writes) > 1:
            return _deny("this command runs more than one SQL write (even the same one twice), and a preview "
                         "describes one run of one statement. Run each previewed write as its own command.")
        if writes or unparsed:
            other = _other_workspace(str(ti.get("command") or ""), getattr(cfg, "backend", None))
            if other:
                return _deny(f"this command picks its own Databricks workspace or sign-in ({other}), so a preview "
                             "can't vouch for where the write runs. Run the previewed write with the same sign-in "
                             "the hook and the preview use.")
        if writes:
            why = _not_alone(str(ti.get("command") or ""))
            if why:
                return _deny(f"{why}, so the table could change between this check and the write. Run the "
                             "previewed write as its own command.")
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
