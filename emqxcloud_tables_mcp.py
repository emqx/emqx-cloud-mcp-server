"""Read-only tools for the GreptimeDB-backed EMQX Tables HTTPS API."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Annotated, TYPE_CHECKING

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from emqxcloud_tables_masking import DEFAULT_SENSITIVE_PATTERNS, MASK_PLACEHOLDER, is_sensitive_column, mask_rows

if TYPE_CHECKING:
    from emqxcloud_mcp import API

SQL_PATH = "/v1/sql"
PROMQL_RANGE_PATH = "/v1/prometheus/api/v1/query_range"
MAX_RESULT_BYTES = 128 * 1024
MAX_POINTS_PER_SERIES = 1000
Query = Annotated[str, Field(strict=True, min_length=1, max_length=16_384)]
RowLimit = Annotated[int, Field(strict=True, ge=1, le=1000)]
SeriesLimit = Annotated[int, Field(strict=True, ge=1, le=100)]
Timestamp = Annotated[str, Field(strict=True, max_length=40)]
StepSeconds = Annotated[int, Field(strict=True, ge=1, le=86_400)]
TableName = Annotated[str, Field(strict=True, min_length=1, max_length=128)]


def require_select(statements: object) -> None:
    """Check the GreptimeDB parse response before sending SQL for execution."""
    error = "Tables requires one read-only SELECT statement with supported clauses."
    if not isinstance(statements, list) or len(statements) != 1 or not isinstance(statements[0], dict):
        raise ToolError(error)
    statement = statements[0]
    query = statement.get("Query")
    if (set(statement) != {"Query"} or not isinstance(query, dict)
            or not set(query) <= {"inner", "hybrid_cte"} or query.get("hybrid_cte") is not None):
        raise ToolError(error)
    inner = query.get("inner")
    if not isinstance(inner, dict) or "body" not in inner:
        raise ToolError(error)

    pending = [inner]
    while pending:
        node = pending.pop()
        if isinstance(node, list):
            pending.extend(node)
        if not isinstance(node, dict):
            continue
        if "body" in node:
            body = node["body"]
            if not isinstance(body, dict) or set(body) != {"Select"} or not isinstance(body["Select"], dict):
                raise ToolError(error)
            projection = body["Select"].get("projection")
            if not isinstance(projection, list) or not projection:
                raise ToolError(error)
        if (any(node.get(key) is not None for key in ("into", "for_clause", "settings", "format_clause"))
                or any(node.get(key) not in (None, []) for key in ("locks", "pipe_operators"))):
            raise ToolError(error)
        if "relation" in node:
            relation = node["relation"]
            if not isinstance(relation, dict) or len(relation) != 1 or not set(relation) <= {"Table", "Derived", "NestedJoin"}:
                raise ToolError(error)
            if "Table" in relation and (not isinstance(relation["Table"], dict) or relation["Table"].get("args") is not None):
                raise ToolError(error)
        pending.extend(node.values())


def sql_records(response: object) -> tuple[list[dict], list[list], int | None]:
    if not isinstance(response, dict):
        raise ToolError("Tables returned an unexpected SQL response.")
    code = response.get("code", 0)
    if code != 0:
        suffix = f" (code {code})" if type(code) is int else ""
        raise ToolError(f"Tables SQL query failed{suffix}.")
    output = response.get("output")
    if not isinstance(output, list) or len(output) != 1 or not isinstance(output[0], dict):
        raise ToolError("Tables returned an unexpected SQL result.")
    records = output[0].get("records")
    if not isinstance(records, dict) or not isinstance(records.get("schema"), dict):
        raise ToolError("Tables returned no SQL row schema.")
    columns = records["schema"].get("column_schemas")
    rows = records.get("rows")
    if (not isinstance(columns, list) or not all(
            isinstance(column, dict) and isinstance(column.get("name"), str) and isinstance(column.get("data_type"), str)
            for column in columns)
            or not isinstance(rows, list) or not all(isinstance(row, list) and len(row) == len(columns) for row in rows)):
        raise ToolError("Tables returned malformed SQL rows or columns.")
    elapsed = response.get("execution_time_ms")
    return ([{"name": column["name"], "data_type": column["data_type"]} for column in columns],
            rows, elapsed if type(elapsed) is int and elapsed >= 0 else None)


def bounded_result(api: API, result: dict, key: str, items: list, limit: int) -> dict:
    try:
        result = api.redact(result)
        size = len(json.dumps(result, allow_nan=False)) + len(key) + 30
        if size > MAX_RESULT_BYTES:
            raise ToolError("Tables result metadata exceeds the output size limit. Select fewer columns.")
        accepted = []
        for item in items[:limit]:
            item = api.redact(item)
            size += len(json.dumps(item, allow_nan=False)) + 2
            if size > MAX_RESULT_BYTES:
                break
            accepted.append(item)
    except (ValueError, RecursionError):
        raise ToolError("Tables returned a value that cannot be represented in an MCP result.") from None
    if not accepted and items and size > MAX_RESULT_BYTES:
        raise ToolError("A Tables result item exceeds the output size limit. Select fewer columns or narrow the query.")
    return {**result, key: accepted, "truncated": len(accepted) < len(items)}


def utc_timestamp(value: str) -> datetime:
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if "T" in value and timestamp.tzinfo is not None:
            return timestamp.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        pass
    raise ToolError("Use RFC 3339 timestamps with an explicit timezone.")


def register_tables_tools(server: MCPServer, api: API, database: str, annotations: ToolAnnotations) -> None:
    if not database.strip() or len(database) > 128 or any(ord(c) < 32 or ord(c) == 127 for c in database):
        raise ValueError("EMQXCLOUD_TABLES_DATABASE must be a non-empty database name of up to 128 characters.")

    async def post(path: str, **form: str) -> object:
        _, data = await api.request("POST", path, query={"db": database}, safe=True, form=form)
        return data

    async def read_sql(sql: str) -> tuple[list[dict], list[list], int | None]:
        return sql_records(await post(SQL_PATH, sql=sql))

    @server.tool(annotations=annotations)
    async def health_check() -> dict[str, object]:
        """Verify the configured EMQX Tables connection and report its database version."""
        _, rows, elapsed = await read_sql("SELECT VERSION() AS server_version")
        if len(rows) != 1 or len(rows[0]) != 1 or not isinstance(rows[0][0], str):
            raise ToolError("Tables returned no server version.")
        if not 0 < len(rows[0][0]) <= 256:
            raise ToolError("Tables returned an invalid server version length.")
        return api.redact({"status": "healthy", "database": database, "version": rows[0][0], "execution_time_ms": elapsed})

    @server.tool(annotations=annotations)
    async def list_tables(limit: RowLimit = 200) -> dict[str, object]:
        """List tables visible to this account in its configured database."""
        _, rows, _ = await read_sql("SHOW TABLES")
        if not all(len(row) == 1 and isinstance(row[0], str) for row in rows):
            raise ToolError("Tables returned unexpected table names.")
        return bounded_result(api, {"database": database}, "tables", [row[0] for row in rows], limit)

    @server.tool(annotations=annotations)
    async def describe_table(table: TableName, limit: RowLimit = 200) -> dict[str, object]:
        """Read column metadata without sampling data. System metadata may use information_schema.table_name."""
        parts = ["information_schema", table.removeprefix("information_schema.")] if table.startswith("information_schema.") else [table]
        if any(not part.strip() or any(c in "`\\" or ord(c) < 32 or ord(c) == 127 for c in part) for part in parts):
            raise ToolError("Supply a table name without backticks, backslashes or control characters.")
        identifier = ".".join(f"`{part}`" for part in parts)
        columns, rows, _ = await read_sql(f"DESCRIBE TABLE {identifier}")
        return bounded_result(api, {"table": table, "columns": columns}, "rows", rows, limit)

    @server.tool(annotations=annotations)
    async def execute_sql(sql: Query, limit: RowLimit = 200) -> dict[str, object]:
        """Execute one SELECT, optionally with SELECT-only CTEs. Database privileges govern function access."""
        require_select(await post(f"{SQL_PATH}/parse", sql=sql))
        columns, rows, elapsed = await read_sql(sql)
        masked = mask_rows([column["name"] for column in columns], rows)
        return bounded_result(api, {"columns": columns, "execution_time_ms": elapsed}, "rows", [list(row) for row in masked], limit)

    @server.tool(annotations=annotations)
    async def query_promql_range(query: Query, start: Timestamp, end: Timestamp, step_seconds: StepSeconds = 60,
                                 limit: SeriesLimit = 20) -> dict[str, object]:
        """Read a PromQL range of up to 24 hours with at most 1000 points per series. Use RFC 3339 times."""
        begin = utc_timestamp(start)
        finish = utc_timestamp(end)
        duration = finish - begin
        if not timedelta(0) < duration <= timedelta(days=1) or duration.total_seconds() // step_seconds >= MAX_POINTS_PER_SERIES:
            raise ToolError("PromQL requires an increasing range of at most 24 hours and at most 1000 points per series.")
        payload = await post(PROMQL_RANGE_PATH, query=query, start=begin.isoformat(), end=finish.isoformat(), step=f"{step_seconds}s")
        if not isinstance(payload, dict) or payload.get("status") != "success":
            raise ToolError("Tables PromQL query failed.")
        data = payload.get("data")
        if not isinstance(data, dict) or data.get("resultType") != "matrix" or not isinstance(data.get("result"), list):
            raise ToolError("Tables returned an unexpected PromQL range result.")
        series = []
        for item in data["result"]:
            if (not isinstance(item, dict) or not isinstance(item.get("metric"), dict)
                    or not isinstance(item.get("values"), list) or len(item["values"]) > MAX_POINTS_PER_SERIES):
                raise ToolError("Tables returned malformed or oversized PromQL series.")
            labels = {key: MASK_PLACEHOLDER if is_sensitive_column(key, DEFAULT_SENSITIVE_PATTERNS) else value
                      for key, value in item["metric"].items()}
            series.append({"metric": labels, "values": item["values"]})
        return bounded_result(api, {"result_type": "matrix"}, "series", series, limit)
