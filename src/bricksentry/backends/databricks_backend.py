"""Databricks backend: runs SQL on a SQL warehouse via the Statement Execution API.

Auth uses the standard Databricks SDK chain (env vars, ~/.databrickscfg profile,
OAuth, Azure/GCP identity...). Nothing in bricksentry handles credentials itself.
"""

from __future__ import annotations

import os
import re
import time
from typing import Any

from bricksentry.backends.base import Backend, time_left

_INT_TYPES = {"BYTE", "SHORT", "INT", "LONG"}
_FLOAT_TYPES = {"FLOAT", "DOUBLE", "DECIMAL"}


class BricksentryQueryError(RuntimeError):
    pass


class DatabricksBackend(Backend):
    name = "databricks"
    supports_time_travel = True

    def __init__(
        self,
        warehouse_id: str | None = None,
        profile: str | None = None,
        client: Any = None,
        timeout_s: int = 600,
        queue_timeout_s: int = 300,
        start_timeout_s: int = 300,
        **_: Any,
    ):
        self.warehouse_id = warehouse_id or os.environ.get("DATABRICKS_WAREHOUSE_ID")
        if not self.warehouse_id:
            raise ValueError(
                "Databricks backend needs a SQL warehouse: set backend.warehouse_id in "
                "bricksentry.yml or the DATABRICKS_WAREHOUSE_ID env var."
            )
        if client is None:
            try:
                from databricks.sdk import WorkspaceClient
            except ImportError as e:  # pragma: no cover
                raise ImportError("Databricks backend needs `pip install bricksentry[databricks]`") from e
            try:
                client = _workspace_client(WorkspaceClient, profile)
            except Exception as e:
                raise ValueError(_auth_help(e, profile)) from None
        self.client = client
        self.timeout_s = timeout_s              # a query that is running
        self.queue_timeout_s = queue_timeout_s  # a query waiting for the warehouse (starting or busy)
        self.start_timeout_s = start_timeout_s  # waiting for a stopped warehouse to start
        self._checked_at: float | None = None

    def identity(self) -> dict[str, str] | None:
        """The workspace host and the user (or service principal) this client runs as."""
        if getattr(self, "_identity", None) is None:
            host = str(getattr(getattr(self.client, "config", None), "host", "") or "").rstrip("/").lower()
            me = self.client.current_user.me()
            user = getattr(me, "user_name", None) or getattr(me, "application_id", None) or getattr(me, "id", None)
            self._identity = {"workspace": host, "user": str(user or "")}
        return self._identity

    # --- execution ---------------------------------------------------------
    def ensure_warehouse(self) -> None:
        """Make sure the SQL warehouse is running before the first query (and again
        after a quiet spell, since warehouses stop when idle). A stopped warehouse is
        started; this waits at most ``start_timeout_s`` and then says so plainly,
        instead of leaving queries queued with no answer. If the warehouse state can't
        be read (no permission), queries go ahead: they start the warehouse themselves."""
        now = time.monotonic()
        if self._checked_at is not None and now - self._checked_at < 300:
            return
        api = getattr(self.client, "warehouses", None)
        if api is None:
            return
        try:
            state = _wh_state(api.get(self.warehouse_id))
        except Exception as e:
            if _looks_missing(e):
                raise BricksentryQueryError(
                    f"SQL warehouse {self.warehouse_id} was not found. Check backend.warehouse_id in "
                    "bricksentry.yml (the ID is in the warehouse's Connection details).") from None
            self._checked_at = now
            return
        if state in ("DELETED", "DELETING"):
            raise BricksentryQueryError(f"SQL warehouse {self.warehouse_id} is {state.lower()}. "
                                        "Set backend.warehouse_id in bricksentry.yml to a running warehouse.")
        if state in ("STOPPED", "STOPPING"):
            try:
                api.start(self.warehouse_id)  # returns at once; we poll below
            except Exception:
                pass  # no permission to start it: the first query will try
        limit = self.start_timeout_s
        left = time_left()
        if left is not None:
            limit = max(0.0, min(limit, left))
        end = time.monotonic() + limit
        while state != "RUNNING":
            if time.monotonic() >= end:
                raise BricksentryQueryError(
                    f"SQL warehouse {self.warehouse_id} is {state.lower()} and wasn't running after "
                    f"{int(limit)}s, so nothing was checked. Start it in Databricks (SQL Warehouses), "
                    "wait until it shows Running, then try again.")
            time.sleep(3.0)
            try:
                state = _wh_state(api.get(self.warehouse_id))
            except Exception:
                break
        self._checked_at = time.monotonic()

    def query(self, sql: str) -> list[dict[str, Any]]:
        self._check_time()
        self.ensure_warehouse()
        self._check_time()
        api = self.client.statement_execution
        resp = api.execute_statement(
            statement=sql,
            warehouse_id=self.warehouse_id,
            wait_timeout="30s",
            **self._format_kwargs(),
        )
        start = time.monotonic()
        running_since: float | None = None
        while _state(resp) in ("PENDING", "RUNNING"):
            now = time.monotonic()
            if _state(resp) == "RUNNING" and running_since is None:
                running_since = now
            problem = None
            left = time_left()
            if left is not None and left <= 0:
                problem = ("bricksentry stopped at its time limit for this call, so nothing was decided. "
                           "Try again; on a big table, set sample_pct in bricksentry.yml.")
            elif running_since is None and now - start > self.queue_timeout_s:
                problem = (f"The query waited {self.queue_timeout_s}s for SQL warehouse {self.warehouse_id} "
                           "without starting: the warehouse is starting or busy with other queries. "
                           "Try again in a minute.")
            elif running_since is not None and now - running_since > self.timeout_s:
                problem = (f"Query timed out after running for {self.timeout_s}s, so nothing was decided. "
                           "On a big table, use a larger SQL warehouse, raise timeout_s under backend: "
                           "(Python: the backend dict), or set sample_pct.")
            if problem:
                try:
                    api.cancel_execution(resp.statement_id)
                except Exception:
                    pass
                raise BricksentryQueryError(problem)
            time.sleep(1.0)
            resp = api.get_statement(resp.statement_id)
        self._checked_at = time.monotonic()

        state = _state(resp)
        if state != "SUCCEEDED":
            err = getattr(getattr(resp, "status", None), "error", None)
            msg = getattr(err, "message", None) or (str(err) if err is not None else "") or state
            # Engine messages often start with a newline ("\n[PARSE_SYNTAX_ERROR] ..."); keep the
            # whole message on the first line, where callers look for it.
            msg = " ".join(str(msg).split())[:1000] or state
            raise BricksentryQueryError(f"Databricks query {state}: {msg}\nSQL: {sql[:500]}")

        manifest = resp.manifest
        if manifest is None or manifest.schema is None or not manifest.schema.columns:
            return []
        cols = manifest.schema.columns
        names = [c.name for c in cols]
        types = [_type_name(c) for c in cols]

        rows: list[list[Any]] = []
        chunk = resp.result
        while chunk is not None:
            rows.extend(chunk.data_array or [])
            nxt = getattr(chunk, "next_chunk_index", None)
            if nxt is None:
                break
            chunk = api.get_statement_result_chunk_n(resp.statement_id, nxt)
        return [{n: _convert(v, t) for n, v, t in zip(names, row, types, strict=False)} for row in rows]

    @staticmethod
    def _check_time() -> None:
        left = time_left()
        if left is not None and left <= 0:
            raise BricksentryQueryError("bricksentry stopped at its time limit for this call, so nothing "
                                        "was decided. Try again; on a big table, set sample_pct in bricksentry.yml.")

    @staticmethod
    def _format_kwargs() -> dict[str, Any]:
        try:
            from databricks.sdk.service.sql import Disposition, Format

            return {"disposition": Disposition.INLINE, "format": Format.JSON_ARRAY}
        except ImportError:  # pragma: no cover - fake clients in tests
            return {}

    # --- dialect -----------------------------------------------------------
    def quote(self, ident: str) -> str:
        return "`" + ident.replace("`", "``") + "`"

    def row_checksum(self, columns: list[str], types: dict[str, str] | None = None) -> str | None:
        return f"SUM(CAST({self.row_hash(columns, types)} AS DECIMAL(38, 0)))"

    def row_hash(self, columns: list[str], types: dict[str, str] | None = None) -> str | None:
        types = types or {}
        return f"xxhash64({', '.join(self.canon(self.quote(c), types.get(c, '')) for c in columns)})"

    def canon(self, expr: str, type_name: str) -> str:
        # Spark can't compare or hash MAP values. Compare a map as its entries sorted by
        # key, as JSON (to_json alone keeps insertion order, so equal maps could differ).
        # Maps nested in structs or arrays are compared as JSON: equal maps written in a
        # different order may show as changed (over-reports, never hides a change).
        t = (type_name or "").lower()
        if t.startswith("map<"):
            return f"to_json(array_sort(map_entries({expr})))"
        if "map<" in t:
            return f"to_json({expr})"
        return expr

    def sample_predicate(self, keys: list[str], pct: float, alias: str | None = None,
                         salt: int | None = None) -> str:
        pre = f"{alias}." if alias else ""
        cols = ", ".join(f"{pre}{self.quote(k)}" for k in keys)
        if salt is not None:
            cols = f"{int(salt)}, {cols}"
        return f"(abs(xxhash64({cols})) % 10000) < {int(pct * 100)}"

    def days_ago(self, days: int) -> str:
        return f"date_sub(current_date(), {int(days)})"

    # --- metadata ----------------------------------------------------------
    def columns(self, table: str) -> dict[str, str]:
        out: dict[str, str] = {}
        for r in self.query(f"DESCRIBE TABLE {self.qualified(table)}"):
            name = (r.get("col_name") or "").strip()
            if not name or name.startswith("#"):
                break  # partition / detail sections follow
            out[name] = str(r.get("data_type", "")).lower()
        return out

    def clone(self, source: str, target: str) -> None:
        # Ask for no auto-compaction on the clone: Databricks otherwise adds an OPTIMIZE commit
        # a few seconds after a write that touches many files. Serverless ignored this in
        # testing (0.1.40), so diff._note_moves also treats maintenance-only commits as no change.
        sql = f"CREATE OR REPLACE TABLE {self.qualified(target)} SHALLOW CLONE {self.qualified(source)}"
        try:
            self.execute(sql + " TBLPROPERTIES ('delta.autoOptimize.autoCompact' = 'false')")
        except Exception:
            self.execute(sql)

    def _name_filter(self, names: list[str], cat_col: str, schema_col: str, name_col: str, loose_single: bool):
        conds = []
        for n in names:
            parts = [p.strip("`").lower() for p in n.split(".")]
            cat = self._lit(parts[0]) if len(parts) == 3 else "lower(current_catalog())"
            if len(parts) >= 2:
                conds.append(f"(lower({cat_col}) = {cat} AND lower({schema_col}) = {self._lit(parts[-2])} "
                             f"AND lower({name_col}) = {self._lit(parts[-1])})")
            elif loose_single:  # an unqualified function name: any schema, to be safe
                conds.append(f"lower({name_col}) = {self._lit(parts[0])}")
            else:
                conds.append(f"(lower({cat_col}) = lower(current_catalog()) AND lower({schema_col}) = "
                             f"lower(current_schema()) AND lower({name_col}) = {self._lit(parts[0])})")
        return " OR ".join(conds) or "FALSE"

    def view_definitions(self, tables: list[str]) -> dict[str, tuple[str | None, str | None, str | None]]:
        # system.information_schema covers every catalog the identity can see.
        where = self._name_filter(tables, "table_catalog", "table_schema", "table_name", loose_single=False)
        rows = self.query("SELECT table_catalog, table_schema, table_name, view_definition "
                          f"FROM system.information_schema.views WHERE {where}")
        out: dict[str, tuple[str | None, str | None, str | None]] = {}
        for t in tables:
            parts = [p.strip("`").lower() for p in t.split(".")]
            for r in rows:
                got = [str(r.get(k, "")).lower() for k in ("table_catalog", "table_schema", "table_name")]
                if got[-len(parts):] == parts:
                    out[t] = (r.get("view_definition"), r.get("table_catalog"), r.get("table_schema"))
        return out

    def function_bodies(self, names: list[str]) -> list[tuple[str, str | None, str, str | None, str | None]]:
        where = self._name_filter(names, "routine_catalog", "routine_schema", "routine_name", loose_single=True)
        rows = self.query("SELECT routine_catalog, routine_schema, routine_name, routine_body, routine_definition "
                          f"FROM system.information_schema.routines WHERE {where}")
        return [(f"{r.get('routine_catalog')}.{r.get('routine_schema')}.{r.get('routine_name')}",
                 r.get("routine_definition"), str(r.get("routine_body") or ""), r.get("routine_catalog"),
                 r.get("routine_schema")) for r in rows]

    def plan_tables(self, sql: str) -> list[str] | None:
        # EXPLAIN EXTENDED plans the statement without running it. The analyzed plan names
        # every relation Spark resolved, including inside SQL functions and views, which
        # no SQL parser can see. Planning errors come back as text, not exceptions.
        rows = self.query(f"EXPLAIN EXTENDED {sql}")
        text = "\n".join(str(v) for r in rows for v in r.values() if v is not None)
        return parse_plan_tables(text)

    def protections(self, tables: list[str]) -> dict[str, dict[str, Any]]:
        # Unity Catalog lists masks and row filters in each catalog's information_schema.
        # One query per catalog. If it can't be read (no UC, no access), say nothing:
        # tables outside UC can't have them.
        out: dict[str, dict[str, Any]] = {}
        by_catalog: dict[str, list[tuple[str, str, str]]] = {}
        for t in tables:
            parts = [p.strip("`") for p in t.split(".")]
            if len(parts) == 3:
                by_catalog.setdefault(parts[0], []).append((t, parts[1].lower(), parts[2].lower()))
        for cat, items in by_catalog.items():
            where = " OR ".join(f"(lower(table_schema) = {self._lit(s)} AND lower(table_name) = {self._lit(n)})"
                                for _, s, n in items)
            rows = None
            for scol in ("schema_name", "table_schema"):  # current and older names of the schema column
                w = where.replace("table_schema", scol)
                sql = (f"SELECT 'mask' AS kind, {scol} AS table_schema, table_name, column_name "
                       f"FROM {self.quote(cat)}.information_schema.column_masks WHERE {w} "
                       f"UNION ALL SELECT 'filter' AS kind, {scol} AS table_schema, table_name, NULL AS column_name "
                       f"FROM {self.quote(cat)}.information_schema.row_filters WHERE {w}")
                try:
                    rows = self.query(sql)
                    break
                except Exception:
                    continue
            if rows is None:
                continue
            for r in rows:
                for t, s, n in items:
                    if str(r.get("table_schema", "")).lower() == s and str(r.get("table_name", "")).lower() == n:
                        e = out.setdefault(t, {"masked": [], "row_filter": False})
                        if r.get("kind") == "mask" and r.get("column_name"):
                            e["masked"].append(str(r["column_name"]))
                        elif r.get("kind") == "filter":
                            e["row_filter"] = True
        return out

    def governance(self, table: str) -> list[tuple[str, str, str]] | None:
        # One query over the catalog's information_schema. Unity Catalog names the table columns
        # catalog_name/schema_name in the tag, mask and filter views and table_schema in TABLES; older
        # workspaces used table_schema in the mask and filter views too, so that form is tried next.
        parts = [p.strip("`") for p in table.split(".")]
        if len(parts) != 3:
            raise ValueError(f"{table} isn't a catalog.schema.table name")
        cat, sch, tbl = parts
        info = f"{self.quote(cat)}.information_schema"
        s, t = self._lit(sch.lower()), self._lit(tbl.lower())

        def sql(scol: str) -> str:
            w = f"lower({scol}) = {s} AND lower(table_name) = {t}"
            return (f"SELECT 'table_tag' AS kind, tag_name AS name, tag_value AS value FROM {info}.table_tags "
                    f"WHERE lower(schema_name) = {s} AND lower(table_name) = {t} "
                    f"UNION ALL SELECT 'column_tag', concat(column_name, ':', tag_name), tag_value "
                    f"FROM {info}.column_tags WHERE lower(schema_name) = {s} AND lower(table_name) = {t} "
                    f"UNION ALL SELECT 'mask', column_name, concat_ws('.', mask_catalog, mask_schema, mask_name) "
                    f"FROM {info}.column_masks WHERE {w} "
                    f"UNION ALL SELECT 'row_filter', '', concat_ws('.', filter_catalog, filter_schema, filter_name) "
                    f"FROM {info}.row_filters WHERE {w} "
                    f"UNION ALL SELECT 'owner', '', table_owner FROM {info}.tables "
                    f"WHERE lower(table_schema) = {s} AND lower(table_name) = {t}")

        try:
            rows = self.query(sql("schema_name"))
        except Exception:
            rows = self.query(sql("table_schema"))
        out = sorted({(str(r.get("kind")), str(r.get("name") or "").lower(), str(r.get("value") or ""))
                      for r in rows})
        if not any(k == "owner" for k, _, _ in out):
            raise LookupError(f"{table} isn't listed in {cat}.information_schema.tables")
        return out

    def schema_exists(self, schema: str) -> bool | None:
        parts = [p.strip("`") for p in schema.split(".")]
        if len(parts) != 2:
            return None
        try:
            rows = self.query(f"SELECT 1 AS x FROM {self.quote(parts[0])}.information_schema.schemata "
                              f"WHERE schema_name = {self._lit(parts[1].lower())} LIMIT 1")
        except Exception:  # no such catalog, no access: the CREATE that follows reports it
            return None
        return bool(rows)

    def list_tables(self, schema: str) -> list[dict[str, Any]]:
        parts = [p.strip("`") for p in schema.split(".")]
        if len(parts) != 2:
            raise ValueError(f"Give the scratch schema as catalog.schema, got {schema!r}")
        rows = self.query(f"SELECT table_name, created FROM {self.quote(parts[0])}.information_schema.tables "
                          f"WHERE table_schema = {self._lit(parts[1].lower())}")
        return [{"name": r["table_name"], "created": r.get("created")} for r in rows]

    @staticmethod
    def _lit(v: str) -> str:
        return "'" + v.replace("\\", "\\\\").replace("'", "\\'") + "'"

    def columns_at(self, table: str, version: int | None, strict: bool = False) -> dict[str, str]:
        if version is None:
            return self.columns(table)
        try:
            rows = self.query(f"DESCRIBE QUERY SELECT * FROM {self.at_version(table, version)}")
        except Exception:
            if strict:
                raise
            return self.columns(table)
        out = {(r.get("col_name") or "").strip(): str(r.get("data_type", "")).lower() for r in rows}
        out.pop("", None)
        if not out and strict:
            raise RuntimeError(f"no columns for {table} at version {version}")
        return out or self.columns(table)

    def at_version(self, table: str, version: int | None) -> str:
        if version is None:
            return self.qualified(table)
        return f"{self.qualified(table)} VERSION AS OF {int(version)}"

    def current_version(self, table: str) -> int | None:
        try:
            rows = self.query(f"DESCRIBE HISTORY {self.qualified(table)} LIMIT 1")
        except Exception:
            return None
        if not rows:
            return None
        v = rows[0].get("version")
        return int(v) if v is not None else None

    def table_state(self, table: str) -> dict[str, Any] | None:
        # The Delta table id changes when a table is dropped and created again under the same
        # name; the version changes with every write (CREATE OR REPLACE included).
        try:
            detail = self.query(f"DESCRIBE DETAIL {self.qualified(table)}")
        except Exception:
            return None
        v = self.current_version(table)
        if v is None:
            return None
        return {"id": (detail[0].get("id") if detail else None), "version": int(v)}

    def history(self, table: str, limit: int = 50) -> list[dict[str, Any]]:
        return self.query(f"DESCRIBE HISTORY {self.qualified(table)} LIMIT {int(limit)}")

    def clone_version(self, source: str, target: str, version: int) -> None:
        self.execute(
            f"CREATE OR REPLACE TABLE {self.qualified(target)} "
            f"SHALLOW CLONE {self.qualified(source)} VERSION AS OF {int(version)}"
        )

    def primary_key(self, table: str) -> list[str]:
        parts = table.split(".")
        if len(parts) != 3:
            return []
        cat, sch, tbl = parts
        lit = lambda x: "'" + x.replace("'", "''") + "'"  # noqa: E731
        try:
            rows = self.query(
                f"SELECT k.column_name FROM {self.quote(cat)}.information_schema.table_constraints c "
                f"JOIN {self.quote(cat)}.information_schema.key_column_usage k "
                "ON k.constraint_catalog = c.constraint_catalog AND k.constraint_schema = c.constraint_schema "
                "AND k.constraint_name = c.constraint_name "
                f"WHERE c.constraint_type = 'PRIMARY KEY' AND c.table_schema = {lit(sch)} "
                f"AND c.table_name = {lit(tbl)} ORDER BY k.ordinal_position"
            )
        except Exception:
            return []
        return [r["column_name"] for r in rows]


# The SDK retries failed HTTP calls for up to 5 minutes by default; keep each call's
# retries short so bricksentry's own time limits stay meaningful.
_SDK_LIMITS = {"retry_timeout_seconds": 90, "http_timeout_seconds": 60}


def _workspace_client(workspace_client: Any, profile: str | None) -> Any:
    """A WorkspaceClient with short SDK retries where the installed SDK allows it.

    Newer SDKs take the limits as WorkspaceClient arguments, older ones (such as 0.122 on
    Databricks Runtime) only through a Config object, so the limits go through Config.
    If the SDK refuses them anyway, fall back to its defaults rather than fail."""
    base: dict[str, Any] = {"profile": profile} if profile else {}
    try:
        from databricks.sdk.core import Config as SdkConfig

        return workspace_client(config=SdkConfig(**base, **_SDK_LIMITS))
    except (TypeError, ImportError):
        return workspace_client(**base)


def _auth_help(e: Exception, profile: str | None) -> str:
    """One clear message when the Databricks SDK can't find credentials.

    The SDK's own errors can be long or cryptic: for example a CLI started as a subprocess
    of a notebook fails inside the notebook-auth code with a `parent_header` error."""
    detail = (str(e).strip().splitlines() or [type(e).__name__])[0][:200]
    if isinstance(e, TypeError):  # a programming or version mismatch, not missing credentials
        return (f"Could not set up the Databricks client ({detail}). This is a bricksentry bug or a "
                "databricks-sdk version it doesn't support; please report it with `pip show databricks-sdk`.")
    what = f"credentials for profile {profile!r} in ~/.databrickscfg" if profile else "Databricks credentials"
    return (
        f"Could not sign in to Databricks: no usable {what} were found ({detail}). "
        "Set DATABRICKS_HOST plus DATABRICKS_TOKEN (or DATABRICKS_CLIENT_ID and DATABRICKS_CLIENT_SECRET), "
        "or run `databricks auth login`. In a notebook, use the Python API (from bricksentry import Bricksentry) "
        "instead of calling the CLI in a subprocess, which can't use the notebook's credentials."
    )


def _wh_state(info: Any) -> str:
    st = getattr(info, "state", None)
    return str(getattr(st, "value", st) or "UNKNOWN").upper()


def _looks_missing(e: Exception) -> bool:
    text = f"{type(e).__name__} {e}".lower()
    return "does not exist" in text or "notfound" in text or "not found" in text or "not a valid endpoint" in text


def _state(resp: Any) -> str:
    st = getattr(getattr(resp, "status", None), "state", None)
    return getattr(st, "value", st) or "UNKNOWN"


def _type_name(col: Any) -> str:
    t = getattr(col, "type_name", None)
    return str(getattr(t, "value", t) or "STRING").upper()


def _convert(v: Any, t: str) -> Any:
    if v is None:
        return None
    try:
        if t in _INT_TYPES:
            return int(v)
        if t in _FLOAT_TYPES:
            return float(v)
        if t == "BOOLEAN":
            return str(v).lower() == "true"
    except (TypeError, ValueError):
        return v
    return v


class PlanError(RuntimeError):
    pass


_PLAN_NAMES = [
    # serverless "Edge" plans print fully quoted names: `catalog`.`schema`.`table`
    re.compile(r"(`[^`]+`\.`[^`]+`(?:\.`[^`]+`)?)"),
    re.compile(r"\bRelation\s+([^\s\[]+)\["),
    re.compile(r"\bSubqueryAlias\s+([^\s]+)"),
    re.compile(r"\bView\s+\(\s*`?([^,`)]+)`?\s*,"),
]


def parse_plan_tables(text: str) -> list[str]:
    """Table names (two or more parts) from Spark's EXPLAIN EXTENDED output, analyzed plan first."""
    low = text.lower()
    if "error occurred during query planning" in low or "analysisexception" in low or "== analyzed logical plan ==" not in low:
        first = next((ln.strip() for ln in text.splitlines() if "error" in ln.lower()), "no analyzed plan")
        raise PlanError(f"Spark couldn't plan the statement ({first[:200]})")
    start = low.index("== analyzed logical plan ==")
    end = low.find("== optimized logical plan ==", start)
    section = text[start:end if end > 0 else None]
    out: list[str] = []
    for rx in _PLAN_NAMES:
        for m in rx.finditer(section):
            name = m.group(1).replace("`", "").strip().rstrip(",")
            if name.count(".") >= 1 and name.lower() not in [o.lower() for o in out]:
                out.append(name)
    return out
