import csv
import io
import os
import re
import threading
import time
from datetime import date, datetime
from decimal import Decimal

import trino
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from trino.exceptions import TrinoQueryError

IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

PREVIEW_LIMIT = 500
CSV_LIMIT = 10_000
MAX_SQL_CHARS = 100_000
SKIP_CATALOGS = {"system", "jmx"}
TABLE_CACHE_SECONDS = 15
MATCH_LIMIT = 5_000
CHANGE_LIMIT = 200
MAX_PREDICATE_CHARS = 4_000
SNAPSHOT_ID = re.compile(r"^[0-9]+$")

app = FastAPI(title="Lakehouse")
app.mount("/static", StaticFiles(directory="static"), name="static")

_cache_lock = threading.Lock()
_table_cache: dict = {"at": 0.0, "tables": None}


class QueryRequest(BaseModel):
    sql: str = Field(min_length=1, max_length=MAX_SQL_CHARS)
    limit: int | None = Field(default=None, ge=1, le=CSV_LIMIT)


class LineageChangesRequest(BaseModel):
    catalog: str = Field(min_length=1, max_length=256)
    schema_name: str = Field(alias="schema", min_length=1, max_length=256)
    table: str = Field(min_length=1, max_length=256)
    where: str = Field(default="", max_length=MAX_PREDICATE_CHARS)


def trino_connect():
    return trino.dbapi.connect(
        host=os.environ.get("TRINO_HOST", "localhost"),
        port=int(os.environ.get("TRINO_PORT", "8080")),
        user=os.environ.get("TRINO_USER", "trino"),
        http_scheme="http",
        request_timeout=60,
    )


def quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def require_ident(value: str, label: str) -> str:
    if not IDENT.match(value):
        raise HTTPException(status_code=400, detail=f"Invalid {label}.")
    return value


def qualified_name(catalog: str, schema: str, table: str) -> str:
    return ".".join(quote_ident(part) for part in (catalog, schema, table))


def fetch_all(sql: str):
    connection = trino_connect()
    try:
        cursor = connection.cursor()
        cursor.execute(sql)
        if not cursor.description:
            return []
        return cursor.fetchall()
    except TrinoQueryError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not query Trino: {exc}") from exc
    finally:
        connection.close()


def as_text(value):
    if value is None:
        return None
    return str(value)


def json_cell(value):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, bytes):
        return value.hex()
    return str(value)


def clean_sql(sql: str) -> str:
    statement = sql.strip()
    if statement.endswith(";"):
        statement = statement[:-1].strip()
    if not statement:
        raise HTTPException(status_code=400, detail="Enter a SQL statement.")
    return statement


def run_sql(sql: str, limit: int):
    started = time.perf_counter()
    connection = trino_connect()
    try:
        cursor = connection.cursor()
        cursor.execute(sql)
        if not cursor.description:
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            return [], [], False, elapsed_ms
        columns = [column[0] for column in cursor.description]
        rows = []
        truncated = False
        while len(rows) < limit:
            batch = cursor.fetchmany(min(200, limit - len(rows)))
            if not batch:
                break
            rows.extend(batch)
        if len(rows) == limit and cursor.fetchmany(1):
            truncated = True
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        return columns, [[json_cell(value) for value in row] for row in rows], truncated, elapsed_ms
    except TrinoQueryError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not query Trino: {exc}") from exc
    finally:
        connection.close()


def list_tables():
    now = time.monotonic()
    with _cache_lock:
        cached = _table_cache["tables"]
        if cached is not None and now - _table_cache["at"] < TABLE_CACHE_SECONDS:
            return cached

    connection = trino_connect()
    try:
        cursor = connection.cursor()
        cursor.execute("SHOW CATALOGS")
        catalogs = [row[0] for row in cursor.fetchall() if row[0] not in SKIP_CATALOGS]
        tables = []
        for catalog in catalogs:
            catalog_cursor = connection.cursor()
            try:
                catalog_cursor.execute(
                    f"SELECT table_schema, table_name "
                    f"FROM {quote_ident(catalog)}.information_schema.tables "
                    f"WHERE table_schema <> 'information_schema' "
                    f"ORDER BY table_schema, table_name"
                )
                for schema, name in catalog_cursor.fetchall():
                    tables.append({"catalog": catalog, "schema": schema, "name": name})
            except TrinoQueryError:
                continue
    except TrinoQueryError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not list tables: {exc}") from exc
    finally:
        connection.close()

    tables.sort(key=lambda table: (table["catalog"] != "iceberg", table["catalog"], table["schema"], table["name"]))
    with _cache_lock:
        _table_cache["at"] = time.monotonic()
        _table_cache["tables"] = tables
    return tables


def clean_predicate(where: str) -> tuple[str, bool]:
    text = where.strip()
    if text.endswith(";"):
        text = text[:-1].strip()
    if not text:
        return "TRUE", True
    if len(text) > MAX_PREDICATE_CHARS:
        raise HTTPException(status_code=400, detail="WHERE clause is too long.")
    if ";" in text or "--" in text or "/*" in text or "*/" in text:
        raise HTTPException(
            status_code=400,
            detail="WHERE clause cannot contain comments or another statement.",
        )
    if text.lower().startswith("where "):
        text = text[5:].strip()
    if not text or text.lower() == "where":
        return "TRUE", True
    return text, False


def sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def fetch_limited(connection, sql: str, limit: int):
    try:
        cursor = connection.cursor()
        cursor.execute(sql)
        if not cursor.description:
            return [], [], False
        columns = [column[0] for column in cursor.description]
        rows = []
        while len(rows) < limit:
            batch = cursor.fetchmany(min(200, limit - len(rows)))
            if not batch:
                break
            rows.extend(batch)
        truncated = len(rows) == limit and bool(cursor.fetchmany(1))
        return columns, [[json_cell(value) for value in row] for row in rows], truncated
    except TrinoQueryError as exc:
        raise HTTPException(status_code=400, detail=exc.message) from exc


def values_differ(before: dict, after: dict) -> bool:
    # A column missing from an older snapshot is not a change when the newer value is null.
    keys = set(before) | set(after)
    return any(before.get(key) != after.get(key) for key in keys)


def make_change(kind: str, row_id, before, after):
    return {
        "change": kind,
        "lineage_row_id": row_id,
        "before": before,
        "after": after,
    }


def change_sort_key(item):
    kind = {"added": 0, "updated": 1, "deleted": 2}[item["change"]]
    row_id = item["lineage_row_id"]
    if row_id and str(row_id).isdigit():
        return (kind, 0, int(row_id))
    if row_id:
        return (kind, 1, str(row_id))
    return (kind, 2, "")


def diff_lineage_rows(parent_keyed, child_keyed, survivors, parent_unkeyed, child_unkeyed):
    added = updated = deleted = 0
    changes = []
    for row_id in child_keyed:
        if row_id not in parent_keyed:
            added += 1
            changes.append(make_change("added", row_id, None, child_keyed[row_id]))
    for row_id, before in parent_keyed.items():
        after = child_keyed.get(row_id)
        if after is None:
            if row_id in survivors:
                updated += 1
                changes.append(make_change("updated", row_id, before, survivors[row_id]))
            else:
                deleted += 1
                changes.append(make_change("deleted", row_id, before, None))
        elif values_differ(before, after):
            updated += 1
            changes.append(make_change("updated", row_id, before, after))
    for row in child_unkeyed:
        added += 1
        changes.append(make_change("added", None, None, row))
    for row in parent_unkeyed:
        deleted += 1
        changes.append(make_change("deleted", None, row, None))
    return added, updated, deleted, changes


def freeze(value):
    if isinstance(value, dict):
        return tuple(sorted((str(key), freeze(item)) for key, item in value.items()))
    if isinstance(value, list):
        return tuple(freeze(item) for item in value)
    return value


def diff_multisets(parent_rows, child_rows):
    def counts(rows):
        tallies = {}
        examples = {}
        for row in rows:
            key = tuple(sorted((name, freeze(cell)) for name, cell in row.items()))
            tallies[key] = tallies.get(key, 0) + 1
            examples[key] = row
        return tallies, examples

    parent_counts, parent_examples = counts(parent_rows)
    child_counts, child_examples = counts(child_rows)
    added = deleted = 0
    changes = []
    for key, count in child_counts.items():
        extra = count - parent_counts.get(key, 0)
        if extra > 0:
            added += extra
            changes.extend(make_change("added", None, None, child_examples[key]) for _ in range(extra))
    for key, count in parent_counts.items():
        extra = count - child_counts.get(key, 0)
        if extra > 0:
            deleted += extra
            changes.extend(make_change("deleted", None, parent_examples[key], None) for _ in range(extra))
    return added, 0, deleted, changes


def pack_rows(columns, rows, with_row_id):
    order = [name for name in columns if name.lower() != "__lineage_row_id" and not name.startswith("$")]
    keyed = {}
    unkeyed = []
    id_index = next((index for index, name in enumerate(columns) if name.lower() == "__lineage_row_id"), None)
    for raw in rows:
        if with_row_id and id_index is not None:
            row_id = raw[id_index]
            row_id = None if row_id is None else str(row_id)
        else:
            row_id = None
        data = {}
        for index, name in enumerate(columns):
            if name.lower() == "__lineage_row_id" or name.startswith("$"):
                continue
            data[name] = raw[index]
        if with_row_id and row_id is not None:
            keyed[row_id] = data
        else:
            unkeyed.append(data)
    return keyed, unkeyed, order


class QueryConnection:
    def __init__(self):
        self.db = trino_connect()

    def close(self):
        self.db.close()

    def reset(self):
        try:
            self.db.close()
        except Exception:
            pass
        self.db = trino_connect()

    def fetch(self, sql: str, limit: int):
        try:
            return fetch_limited(self.db, sql, limit)
        except HTTPException:
            self.reset()
            raise


def supports_row_lineage(connection: QueryConnection, table_name: str) -> bool:
    try:
        connection.fetch(f"SELECT {quote_ident('$row_id')} FROM {table_name} LIMIT 1", 1)
        return True
    except HTTPException as exc:
        message = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        if "row_id" in message.lower():
            return False
        raise


def read_matching(connection: QueryConnection, table_name: str, snapshot_id: str, predicate: str, with_row_id: bool):
    if not SNAPSHOT_ID.fullmatch(snapshot_id or ""):
        return {"error": "Invalid snapshot id."}
    if with_row_id:
        select = (
            f"SELECT CAST({quote_ident('$row_id')} AS varchar) AS {quote_ident('__lineage_row_id')}, *"
        )
    else:
        select = "SELECT *"
    sql = f"{select} FROM {table_name} FOR VERSION AS OF {snapshot_id} WHERE ({predicate})"
    try:
        columns, rows, truncated = connection.fetch(sql, MATCH_LIMIT)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, str) else "Could not read this snapshot."
        return {"error": detail}
    if with_row_id and not any(name.lower() == "__lineage_row_id" for name in columns):
        return {"error": "This snapshot did not return row ids."}
    keyed, unkeyed, order = pack_rows(columns, rows, with_row_id)
    return {"keyed": keyed, "unkeyed": unkeyed, "columns": order, "truncated": truncated, "error": None}


def read_row_ids(connection: QueryConnection, table_name: str, snapshot_id: str, row_ids, predicate: str | None):
    if not row_ids:
        return {}, None
    if not SNAPSHOT_ID.fullmatch(snapshot_id or ""):
        return {}, "Invalid snapshot id."
    found = {}
    alias = quote_ident("__lineage_row_id")
    id_column = f"CAST({quote_ident('$row_id')} AS varchar)"
    for start in range(0, len(row_ids), 100):
        batch = row_ids[start:start + 100]
        id_list = ", ".join(sql_literal(row_id) for row_id in batch)
        id_predicate = f"{id_column} IN ({id_list})"
        where = f"({predicate}) AND {id_predicate}" if predicate else id_predicate
        sql = (
            f"SELECT {id_column} AS {alias}, * FROM {table_name} "
            f"FOR VERSION AS OF {snapshot_id} WHERE {where}"
        )
        try:
            columns, rows, truncated = connection.fetch(sql, max(len(batch), 1))
        except HTTPException as exc:
            detail = exc.detail if isinstance(exc.detail, str) else "Could not read rows for this snapshot."
            return {}, detail
        if truncated:
            return {}, "Could not read every matching row for this snapshot."
        keyed, _unkeyed, _order = pack_rows(columns, rows, True)
        found.update(keyed)
    return found, None


def display_columns(column_order, changes):
    ordered = list(column_order)
    seen = set(ordered)
    for item in changes:
        for side in (item["before"], item["after"]):
            if not side:
                continue
            for name in side:
                if name not in seen:
                    seen.add(name)
                    ordered.append(name)
    return ordered


def error_result(snapshot, message):
    return {
        "committed_at": snapshot["committed_at"],
        "snapshot_id": snapshot["snapshot_id"],
        "parent_id": snapshot["parent_id"],
        "operation": snapshot["operation"],
        "sequence_number": snapshot["sequence_number"],
        "is_head": snapshot["is_head"],
        "added": 0,
        "updated": 0,
        "deleted": 0,
        "match_truncated": False,
        "changes_truncated": False,
        "error": message,
        "columns": [],
        "changes": [],
    }


@app.get("/")
def index():
    return FileResponse("static/index.html")


@app.get("/notebooks")
def notebooks():
    return FileResponse("static/notebooks.html")


@app.get("/lineage")
def lineage_page():
    return FileResponse("static/lineage.html")


@app.get("/api/tables")
def tables():
    return {"tables": list_tables()}


@app.post("/api/query")
def query(body: QueryRequest):
    limit = body.limit if body.limit is not None else PREVIEW_LIMIT
    columns, rows, truncated, elapsed_ms = run_sql(clean_sql(body.sql), limit)
    return {
        "columns": columns,
        "rows": rows,
        "row_count": len(rows),
        "truncated": truncated,
        "limit": limit,
        "elapsed_ms": elapsed_ms,
    }


@app.get("/api/lineage")
def lineage(
    catalog: str = Query(min_length=1),
    schema: str = Query(min_length=1),
    table: str = Query(min_length=1),
):
    catalog = require_ident(catalog, "catalog")
    schema = require_ident(schema, "schema")
    table = require_ident(table, "table")
    table_name = qualified_name(catalog, schema, table)
    snapshots_name = qualified_name(catalog, schema, f"{table}$snapshots")
    log_name = qualified_name(catalog, schema, f"{table}$metadata_log_entries")

    snapshot_rows = fetch_all(
        "SELECT CAST(committed_at AS varchar), CAST(snapshot_id AS varchar), "
        "CAST(parent_id AS varchar), operation, "
        "element_at(summary, 'added-records'), "
        "element_at(summary, 'deleted-records'), "
        "element_at(summary, 'total-records') "
        f"FROM {snapshots_name} ORDER BY committed_at"
    )
    sequence_rows = fetch_all(
        "SELECT CAST(latest_snapshot_id AS varchar), CAST(max(latest_sequence_number) AS varchar) "
        f"FROM {log_name} GROUP BY 1"
    )
    sequence_by_snapshot = {snapshot_id: sequence for snapshot_id, sequence in sequence_rows}

    row_lineage_error = None
    rows_by_sequence: dict[str, dict] = {}
    try:
        lineage_rows = fetch_all(
            f"SELECT CAST({quote_ident('$last_updated_sequence_number')} AS varchar), "
            f"CAST({quote_ident('$row_id')} AS varchar) "
            f"FROM {table_name} "
            f"ORDER BY 1, 2 "
            "LIMIT 1000"
        )
    except HTTPException as exc:
        row_lineage_error = exc.detail if isinstance(exc.detail, str) else "Row lineage is not available for this table."
        lineage_rows = []
    for sequence, row_id in lineage_rows:
        bucket = rows_by_sequence.setdefault(sequence or "", {"count": 0, "ids": [], "truncated": False})
        bucket["count"] += 1
        if row_id is None:
            continue
        if len(bucket["ids"]) < 12:
            bucket["ids"].append(row_id)
        else:
            bucket["truncated"] = True

    snapshots = []
    for committed_at, snapshot_id, parent_id, operation, added, deleted, total in snapshot_rows:
        sequence = sequence_by_snapshot.get(snapshot_id)
        bucket = rows_by_sequence.get(sequence or "", {"count": 0, "ids": [], "truncated": False})
        snapshots.append({
            "committed_at": as_text(committed_at),
            "snapshot_id": as_text(snapshot_id),
            "parent_id": as_text(parent_id),
            "operation": as_text(operation),
            "sequence_number": as_text(sequence),
            "added_records": as_text(added),
            "deleted_records": as_text(deleted),
            "total_records": as_text(total),
            "current_row_count": bucket["count"],
            "row_ids": bucket["ids"],
            "row_ids_truncated": bucket["truncated"],
        })
    parent_ids = {item["parent_id"] for item in snapshots if item["parent_id"]}
    for item in snapshots:
        item["is_head"] = item["snapshot_id"] not in parent_ids

    return {
        "catalog": catalog,
        "schema": schema,
        "table": table,
        "snapshots": snapshots,
        "row_lineage_error": row_lineage_error,
    }


@app.post("/api/lineage/changes")
def lineage_changes(body: LineageChangesRequest):
    started = time.perf_counter()
    catalog = require_ident(body.catalog, "catalog")
    schema = require_ident(body.schema_name, "schema")
    table = require_ident(body.table, "table")
    predicate, any_row = clean_predicate(body.where)
    table_name = qualified_name(catalog, schema, table)
    snapshots_name = qualified_name(catalog, schema, f"{table}$snapshots")
    log_name = qualified_name(catalog, schema, f"{table}$metadata_log_entries")

    connection = QueryConnection()
    try:
        with_row_id = supports_row_lineage(connection, table_name)
        _columns, snapshot_rows, _truncated = connection.fetch(
            "SELECT CAST(committed_at AS varchar), CAST(snapshot_id AS varchar), "
            "CAST(parent_id AS varchar), operation "
            f"FROM {snapshots_name} ORDER BY committed_at",
            10_000,
        )
        _columns, sequence_rows, _truncated = connection.fetch(
            "SELECT CAST(latest_snapshot_id AS varchar), CAST(max(latest_sequence_number) AS varchar) "
            f"FROM {log_name} GROUP BY 1",
            10_000,
        )
        sequence_by_snapshot = {}
        for snapshot_id, sequence in sequence_rows:
            snapshot_key = as_text(snapshot_id)
            if snapshot_key:
                sequence_by_snapshot[snapshot_key.strip()] = as_text(sequence)
        snapshots = []
        for committed_at, snapshot_id, parent_id, operation in snapshot_rows:
            snapshot_id = as_text(snapshot_id)
            parent_id = as_text(parent_id)
            snapshot_id = snapshot_id.strip() if snapshot_id else None
            parent_id = parent_id.strip() if parent_id else None
            snapshots.append({
                "committed_at": as_text(committed_at),
                "snapshot_id": snapshot_id,
                "parent_id": parent_id,
                "operation": as_text(operation),
                "sequence_number": sequence_by_snapshot.get(snapshot_id),
            })
        parent_ids = {item["parent_id"] for item in snapshots if item["parent_id"]}
        for item in snapshots:
            item["is_head"] = item["snapshot_id"] not in parent_ids

        cache = {}

        def matching(snapshot_id):
            if snapshot_id not in cache:
                cache[snapshot_id] = read_matching(connection, table_name, snapshot_id, predicate, with_row_id)
            return cache[snapshot_id]

        results = []
        matched_count = 0
        error_count = 0
        any_success = False
        first_error = None
        for snapshot in snapshots:
            current = matching(snapshot["snapshot_id"])
            if current["error"]:
                first_error = first_error or current["error"]
                results.append(error_result(snapshot, current["error"]))
                error_count += 1
                continue
            any_success = True
            parent_keyed = {}
            parent_unkeyed = []
            parent_truncated = False
            parent_id = snapshot["parent_id"]
            if parent_id:
                parent = matching(parent_id)
                if parent["error"]:
                    message = f"Could not read parent snapshot {parent_id}: {parent['error']}"
                    first_error = first_error or message
                    results.append(error_result(snapshot, message))
                    error_count += 1
                    continue
                parent_keyed = dict(parent["keyed"])
                parent_unkeyed = list(parent["unkeyed"])
                parent_truncated = parent["truncated"]
            child_keyed = dict(current["keyed"])
            child_unkeyed = list(current["unkeyed"])
            child_truncated = current["truncated"]

            if with_row_id and parent_id and parent_truncated:
                appeared = [row_id for row_id in child_keyed if row_id not in parent_keyed]
                earlier, error = read_row_ids(connection, table_name, parent_id, appeared, predicate)
                if error:
                    results.append(error_result(snapshot, error))
                    error_count += 1
                    continue
                parent_keyed.update(earlier)

            if with_row_id:
                departed = [row_id for row_id in parent_keyed if row_id not in child_keyed]
                if departed and child_truncated:
                    still_matching, error = read_row_ids(
                        connection, table_name, snapshot["snapshot_id"], departed, predicate
                    )
                    if error:
                        results.append(error_result(snapshot, error))
                        error_count += 1
                        continue
                    child_keyed.update(still_matching)
                    departed = [row_id for row_id in departed if row_id not in child_keyed]
                survivors, error = read_row_ids(connection, table_name, snapshot["snapshot_id"], departed, None)
                if error:
                    results.append(error_result(snapshot, error))
                    error_count += 1
                    continue
                added, updated, deleted, changes = diff_lineage_rows(
                    parent_keyed, child_keyed, survivors, parent_unkeyed, child_unkeyed
                )
            else:
                added, updated, deleted, changes = diff_multisets(parent_unkeyed, child_unkeyed)

            match_truncated = child_truncated or parent_truncated
            if added + updated + deleted == 0 and not match_truncated:
                continue
            if added + updated + deleted > 0:
                matched_count += 1
            changes.sort(key=change_sort_key)
            shown = changes[:CHANGE_LIMIT]
            results.append({
                "committed_at": snapshot["committed_at"],
                "snapshot_id": snapshot["snapshot_id"],
                "parent_id": snapshot["parent_id"],
                "operation": snapshot["operation"],
                "sequence_number": snapshot["sequence_number"],
                "is_head": snapshot["is_head"],
                "added": added,
                "updated": updated,
                "deleted": deleted,
                "match_truncated": match_truncated,
                "changes_truncated": len(changes) > CHANGE_LIMIT,
                "error": None,
                "columns": display_columns(current["columns"], shown),
                "changes": shown,
            })

        if snapshots and not any_success:
            raise HTTPException(status_code=400, detail=first_error or "Could not read snapshots for this table.")
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        return {
            "catalog": catalog,
            "schema": schema,
            "table": table,
            "where": "" if any_row else predicate,
            "any_row": any_row,
            "row_lineage": with_row_id,
            "snapshot_count": len(snapshots),
            "matched_count": matched_count,
            "error_count": error_count,
            "match_limit": MATCH_LIMIT,
            "change_limit": CHANGE_LIMIT,
            "elapsed_ms": elapsed_ms,
            "snapshots": results,
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not query Trino: {exc}") from exc
    finally:
        connection.close()


@app.post("/api/download")
def download(body: QueryRequest):
    columns, rows, truncated, _elapsed_ms = run_sql(clean_sql(body.sql), CSV_LIMIT)
    if not columns:
        raise HTTPException(status_code=400, detail="This statement did not return rows to download.")
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(columns)
    writer.writerows(rows)
    filename = "query-results.csv"
    note = "truncated" if truncated else "complete"
    return Response(
        content="\ufeff" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Row-Count": str(len(rows)),
            "X-Export": note,
        },
    )
