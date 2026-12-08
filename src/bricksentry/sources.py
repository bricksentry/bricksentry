"""What a write reads, as it was when it was previewed: the source snapshot.

A MERGE previewed against one version of its ``USING`` table and run against another
does something the preview never showed. So each preview records the state of every
table the statement reads besides its target, and the Claude Code hook checks that
state again before the write runs.

What's recorded, per source (names, versions and hashes only, never table values):

* a table: its Delta table id and version (a recreated table has a new id; a replaced
  or written table has a new version);
* a view: a hash of its definition, plus the state of every table and view inside it,
  recursively;
* a SQL function: a hash of its body, plus what it reads, recursively.

Sources are found with a real SQL parser: MERGE ``USING``, joins in an UPDATE, subqueries,
CTEs (resolved to the tables they read) and any number of tables. Anything that can't be
pinned down this way (table functions, path-based tables, a definition the catalog won't
show, nesting deeper than 5) makes the snapshot incomplete, and the hook then asks a
person instead of approving.

Checking versions narrows the gap between a preview and the write; it doesn't close it.
A source can still change in the moment between the hook's check and the write itself.
Only running the write in one transaction with its checks would close that, and
Databricks SQL statements don't offer that across tables.
"""

from __future__ import annotations

import hashlib
from typing import Any

from bricksentry.ledger import PLACEHOLDER, norm_table

MAX_DEPTH = 5
MAX_SOURCES = 50


def _same(a: str, b: str) -> bool:
    a, b = norm_table(a), norm_table(b)
    return a == b or a.endswith("." + b) or b.endswith("." + a)


def _hash(text: str | None) -> str | None:
    if text is None:
        return None
    return hashlib.sha256(" ".join(text.split()).encode()).hexdigest()


def _qualify(name: str, catalog: str | None, schema: str | None) -> str:
    parts = name.split(".")
    if len(parts) == 1 and schema:
        parts = [schema] + parts
    if len(parts) == 2 and catalog:
        parts = [catalog] + parts
    return ".".join(parts)


def _refs(text: str, dialect: str) -> tuple[list[str], list[str]]:
    from bricksentry.agent_view import statement_refs

    last: Exception | None = None
    for candidate in (text, f"SELECT {text}"):  # a view is a query; a function body may be an expression
        try:
            return statement_refs(candidate, dialect)
        except PermissionError as e:
            last = e
            if "parse" not in str(e).lower():
                break
    raise PermissionError(str(last))


def table_state(backend: Any, table: str) -> dict[str, Any] | None:
    """``{"id": ..., "version": ...}`` for a table, or None when it can't be read."""
    try:
        state = backend.table_state(table)
    except Exception:
        return None
    if not state or state.get("version") is None:
        return None
    return {"id": state.get("id"), "version": int(state["version"])}


def snapshot(backend: Any, sql: str, target: str, dialect: str) -> dict[str, Any]:
    """The sources of ``sql`` (a write to ``target``) and their current state.

    Returns ``{"complete": bool, "reason": str | None, "objects": {name: record}}`` where a
    record is ``{"kind": "table", "id", "version"}``, ``{"kind": "view", "definition"}`` or
    ``{"kind": "function", "body"}``; ``"unreadable": True`` marks a source whose state
    couldn't be read. Never raises."""
    out: dict[str, Any] = {"complete": True, "reason": None, "objects": {}}

    def incomplete(reason: str) -> dict[str, Any]:
        out["complete"] = False
        out["reason"] = out["reason"] or reason
        return out

    body = sql.replace(PLACEHOLDER, target) if PLACEHOLDER in sql else sql
    from bricksentry.agent_view import statement_refs

    try:
        tables, funcs = statement_refs(body.strip().rstrip(";"), dialect)
    except PermissionError as e:
        return incomplete(_plain_reason(str(e)))
    try:
        _walk(backend, dialect, target, tables, funcs, out, 0)
    except _Incomplete as e:
        return incomplete(str(e))
    except Exception as e:  # a catalog error: don't guess
        return incomplete(f"couldn't read the catalog to pin the statement's sources ({str(e).splitlines()[0][:200]})")
    return out


def _plain_reason(msg: str) -> str:
    if "Table functions" in msg:
        return "it reads a table function or a dynamic table name"
    if "Path-based" in msg:
        return "it reads a path-based table"
    if "Exactly one statement" in msg:
        return "it isn't exactly one statement"
    return "its SQL couldn't be parsed to list the tables it reads"


class _Incomplete(Exception):
    pass


def _walk(backend: Any, dialect: str, target: str, tables: list[str], funcs: list[str], out: dict[str, Any],
          depth: int) -> None:
    if depth > MAX_DEPTH:
        raise _Incomplete("views or functions nest too deeply to pin every source")
    objects: dict[str, Any] = out["objects"]
    names = []
    for t in tables:
        if _same(t, target) or norm_table(t) in objects:
            continue  # the target is checked on its own; each source once
        names.append(t)
    if len(objects) + len(names) > MAX_SOURCES:
        raise _Incomplete(f"the statement reads more than {MAX_SOURCES} tables and views")
    views = backend.view_definitions(names) if names else {}
    for name in names:
        key = norm_table(name)
        if name in views:
            definition, cat, schema = views[name]
            if not definition:
                objects[key] = {"kind": "view", "definition": None, "unreadable": True}
                continue
            objects[key] = {"kind": "view", "definition": _hash(definition)}
            try:
                inner, inner_funcs = _refs(definition, dialect)
            except PermissionError as e:
                raise _Incomplete(f"couldn't read what view {name} reads ({e})") from None
            _walk(backend, dialect, target, [_qualify(t, cat, schema) for t in inner], inner_funcs, out, depth + 1)
        else:
            state = table_state(backend, name)
            objects[key] = {"kind": "table", **state} if state else {"kind": "table", "unreadable": True}
    if funcs:
        for fname, fbody, language, cat, schema in backend.function_bodies(funcs):
            key = norm_table(fname)
            if key in objects or str(language).upper() != "SQL":
                continue  # Python and other external functions can't query tables
            if not fbody:
                objects[key] = {"kind": "function", "body": None, "unreadable": True}
                continue
            objects[key] = {"kind": "function", "body": _hash(fbody)}
            try:
                inner, inner_funcs = _refs(fbody, dialect)
            except PermissionError as e:
                raise _Incomplete(f"couldn't read what function {fname} reads ({e})") from None
            _walk(backend, dialect, target, [_qualify(t, cat, schema) for t in inner], inner_funcs, out, depth + 1)


def same_snapshot(a: dict[str, Any], b: dict[str, Any]) -> bool:
    return a.get("objects") == b.get("objects")


def only_maintenance(backend: Any, a: dict[str, Any], b: dict[str, Any]) -> bool:
    """True when two snapshots differ only in tables that got maintenance commits (OPTIMIZE,
    auto-compaction, VACUUM) in between: same tables, same ids, rows unchanged."""
    oa, ob = a.get("objects") or {}, b.get("objects") or {}
    if set(oa) != set(ob):
        return False
    for name, ra in oa.items():
        rb = ob[name]
        if ra == rb:
            continue
        if ra.get("kind") != "table" or rb.get("kind") != "table" or ra.get("id") != rb.get("id"):
            return False
        try:
            if not backend.data_unchanged_between(name, ra.get("version"), rb.get("version")):
                return False
        except Exception:
            return False
    return True


def check(backend: Any, recorded: dict[str, Any], call) -> tuple[str, str] | None:
    """Compare a recorded snapshot with the sources now. ``backend`` is a callable returning
    the backend (made only when needed); ``call(fn)`` runs a backend call with a time limit
    and returns ``(ok, value)``.

    Returns None when every source is unchanged, else ``("deny" | "ask", reason)``."""
    if not recorded.get("complete", False):
        return "ask", (f"the preview couldn't pin every table this statement reads ({recorded.get('reason') or 'unknown'}), "
                       "so it can't confirm they're unchanged")
    for name, rec in sorted((recorded.get("objects") or {}).items()):
        if rec.get("unreadable"):
            return "ask", f"the preview couldn't read the state of {rec.get('kind', 'source')} {name}, so it can't confirm it's unchanged"
        kind = rec.get("kind")
        if kind == "table":
            ok, now = call(lambda n=name: table_state(backend(), n))
            if not ok:
                return "ask", f"couldn't confirm source table {name} is unchanged since the preview"
            if now is None:
                ok2, exists = call(lambda n=name: backend().table_exists(n))
                if ok2 and exists is False:
                    return "deny", (f"source table {name} can't be found any more (dropped, renamed or no longer "
                                    "readable since the preview). Preview the statement again before running it.")
                return "ask", f"couldn't read the version of source table {name}, so it can't confirm it's unchanged"
            if rec.get("id") and now.get("id") and now["id"] != rec["id"]:
                return "deny", (f"source table {name} was dropped and recreated since the preview (new table id). "
                                "Preview the statement again before running it.")
            if now["version"] != rec.get("version"):
                was, is_now = rec.get("version"), now["version"]
                ok3, same = call(lambda n=name, a=was, b=is_now: backend().data_unchanged_between(n, a, b))
                if not (ok3 and same is True):
                    return "deny", (f"source table {name} changed since the preview (version {rec.get('version')} "
                                    f"-> {now['version']}). Preview the statement again before running it.")
        elif kind == "view":
            ok, views = call(lambda n=name: backend().view_definitions([n]))
            if not ok or views is None:
                return "ask", f"couldn't confirm view {name} is unchanged since the preview"
            found = next((v for k, v in views.items() if _same(k, name)), None)
            if found is None:
                ok2, exists = call(lambda n=name: backend().table_exists(n))
                if ok2 and exists:
                    return "deny", (f"{name} was a view at the preview and isn't one now. Preview the statement "
                                    "again before running it.")
                return "deny", (f"view {name} can't be found any more since the preview. Preview the statement "
                                "again before running it.")
            if _hash(found[0]) != rec.get("definition"):
                return "deny", (f"the definition of view {name} changed since the preview. Preview the statement "
                                "again before running it.")
        elif kind == "function":
            ok, bodies = call(lambda n=name: backend().function_bodies([n]))
            if not ok or bodies is None:
                return "ask", f"couldn't confirm function {name} is unchanged since the preview"
            found = next((b for b in bodies if _same(b[0], name)), None)
            if found is None or _hash(found[1]) != rec.get("body"):
                return "deny", (f"function {name} changed or was dropped since the preview. Preview the statement "
                                "again before running it.")
        else:
            return "ask", f"the preview recorded {name} in a form this hook doesn't know"
    return None


def describe(recorded: dict[str, Any]) -> str:
    objs = recorded.get("objects") or {}
    if not objs:
        return "it reads no other tables"
    tables = sum(1 for r in objs.values() if r.get("kind") == "table")
    others = len(objs) - tables
    parts = [f"{tables} source table{'s' if tables != 1 else ''}"]
    if others:
        parts.append(f"{others} view{'s' if others != 1 else ''} or function{'s' if others != 1 else ''}")
    return " and ".join(parts) + " unchanged"
