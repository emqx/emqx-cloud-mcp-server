"""Tables API contract tests and MCP stdio discovery with synthetic credentials."""

import base64
import os
from pathlib import Path
import subprocess
import sys
import unittest
from urllib.parse import parse_qs

import httpx2
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from emqxcloud_mcp import build_server


ENV = {
    "EMQXCLOUD_TABLES_ENDPOINT": "https://tables.example:8443/",
    "EMQXCLOUD_TABLES_USERNAME": "tables-user",
    "EMQXCLOUD_TABLES_PASSWORD": "tables-secret",
    "EMQXCLOUD_TABLES_DATABASE": "devices",
}
TOOLS = {"health_check", "list_tables", "describe_table", "execute_sql", "query_promql_range"}
SCRIPT = str(Path(__file__).with_name("emqxcloud_mcp.py"))
SELECT = {"Query": {"inner": {"body": {"Select": {"projection": ["Wildcard"], "into": None}}}, "hybrid_cte": None}}


def sql_response(columns: list[str], rows: list[list]) -> dict:
    return {"output": [{"records": {"schema": {"column_schemas": [
        {"name": name, "data_type": "String"} for name in columns]}, "rows": rows}}], "execution_time_ms": 4}


class TablesTests(unittest.IsolatedAsyncioTestCase):
    async def call(self, name, arguments, responses):
        self.requests = []

        def reply(request):
            self.requests.append(request)
            status, body = responses[len(self.requests) - 1]
            return httpx2.Response(status, json=body)

        http = httpx2.AsyncClient(transport=httpx2.MockTransport(reply))
        async with Client(build_server("tables", env=ENV, http=http), raise_exceptions=True) as client:
            result = await client.call_tool(name, arguments)
        self.assertTrue(http.is_closed)
        return result

    async def test_health_uses_tables_credentials_and_form_encoded_sql(self):
        result = await self.call("health_check", {}, [(200, sql_response(["server_version"], [["26.05.2.2"]]))])
        self.assertEqual(result.structured_content, {"status": "healthy", "database": "devices",
                                                    "version": "26.05.2.2", "execution_time_ms": 4})
        request = self.requests[0]
        self.assertEqual((request.method, str(request.url)), ("POST", "https://tables.example:8443/v1/sql?db=devices"))
        self.assertEqual(request.headers["Authorization"], "Basic " + base64.b64encode(b"tables-user:tables-secret").decode())
        self.assertEqual(request.headers["content-type"], "application/x-www-form-urlencoded")
        self.assertEqual(request.headers["x-greptime-timeout"], "15s")
        self.assertEqual(parse_qs(request.content.decode()), {"sql": ["SELECT VERSION() AS server_version"]})

    async def test_health_rejects_an_oversized_server_version(self):
        version = "v" * 257
        result = await self.call("health_check", {}, [(200, sql_response(["server_version"], [[version]]))])
        self.assertTrue(result.is_error)
        self.assertIn("invalid server version length", result.content[0].text)
        self.assertNotIn(version, result.content[0].text)

    async def test_empty_tables_and_describe_metadata(self):
        result = await self.call("list_tables", {}, [(200, sql_response(["Tables_in_devices"], []))])
        self.assertEqual(result.structured_content, {"database": "devices", "tables": [], "truncated": False})
        self.assertEqual(parse_qs(self.requests[0].content.decode()), {"sql": ["SHOW TABLES"]})
        result = await self.call("describe_table", {"table": "information_schema.tables"},
                                 [(200, sql_response(["Column", "Type"], [["table_name", "String"]]))])
        self.assertEqual(parse_qs(self.requests[0].content.decode()), {"sql": ["DESCRIBE TABLE `information_schema`.`tables`"]})
        self.assertEqual(result.structured_content["rows"], [["table_name", "String"]])
        result = await self.call("describe_table", {"table": "bad`name"}, [])
        self.assertTrue(result.is_error)
        self.assertEqual(self.requests, [])

    async def test_sql_parses_before_execution_and_masks_cells(self):
        sql = "SELECT token, value FROM events"
        responses = [(200, [SELECT]), (200, sql_response(["token", "value"], [["private-token", "tables-secret"], [None, "second"]]))]
        result = await self.call("execute_sql", {"sql": sql, "limit": 1}, responses)
        self.assertEqual([r.url.path for r in self.requests], ["/v1/sql/parse", "/v1/sql"])
        self.assertTrue(all(parse_qs(r.content.decode()) == {"sql": [sql]} for r in self.requests))
        self.assertEqual(result.structured_content["rows"], [["******", "[REDACTED]"]])
        self.assertTrue(result.structured_content["truncated"])
        self.assertNotIn("private-token", str(result))

    async def test_sql_rejects_ineligible_or_unrecognized_parse_results(self):
        cte = {"Query": {"inner": {"body": {"Select": {"projection": ["Wildcard"]}},
                                   "with": {"query": {"body": {"Insert": {}}}}}}}
        into = {"Query": {"inner": {"body": {"Select": {"projection": ["Wildcard"], "into": {"name": "target"}}}}}}
        empty_into = {"Query": {"inner": {"body": {"Select": {"projection": ["Wildcard"], "into": {}}}}}}
        unknown_wrapper = {"Query": SELECT["Query"] | {"extension": None}}
        invalid_locks = {"Query": {"inner": SELECT["Query"]["inner"] | {"locks": False}}}
        cases = ([], [SELECT, SELECT], [{"Delete": {}}], [cte], [into], [empty_into],
                 [unknown_wrapper], [invalid_locks], {"status": "unknown"})
        for body in cases:
            with self.subTest(body=body):
                result = await self.call("execute_sql", {"sql": "SELECT 1"}, [(200, body)])
                self.assertTrue(result.is_error)
                self.assertEqual([r.url.path for r in self.requests], ["/v1/sql/parse"])

    async def test_sql_errors_never_echo_query_or_upstream_details(self):
        for status, response in ((401, {"message": "tables-secret raw query"}), (200, {"code": 1004, "error": "tables-secret raw query"})):
            with self.subTest(status=status):
                result = await self.call("health_check", {}, [(status, response)])
                self.assertTrue(result.is_error)
                self.assertNotIn("tables-secret", str(result))
                self.assertNotIn("raw query", str(result))

    async def test_sql_output_is_bounded_by_bytes_even_within_row_limit(self):
        result = await self.call("execute_sql", {"sql": "SELECT payload FROM events"},
                                 [(200, [SELECT]), (200, sql_response(["payload"], [["x"], ["y" * (130 * 1024)]]))])
        self.assertEqual(result.structured_content["rows"], [["x"]])
        self.assertTrue(result.structured_content["truncated"])

    async def test_promql_range_uses_typed_bounds_and_masks_labels(self):
        args = {"query": "vector(1)", "start": "2026-12-11T10:00:00+08:00", "end": "2026-12-11T02:02:00Z"}
        result = await self.call("query_promql_range", args, [(200, {"status": "success", "data": {
            "resultType": "matrix", "result": [{"metric": {"api_key": "private-token"}, "values": [[1796954400, "1"]]}],
        }})])
        request = self.requests[0]
        self.assertEqual(request.url.path, "/v1/prometheus/api/v1/query_range")
        self.assertEqual(parse_qs(request.content.decode()), {"query": ["vector(1)"], "start": ["2026-12-11T02:00:00+00:00"],
                                                             "end": ["2026-12-11T02:02:00+00:00"], "step": ["60s"]})
        self.assertEqual(result.structured_content["series"], [{"metric": {"api_key": "******"}, "values": [[1796954400, "1"]]}])
        for extra in ({"start": "2026-12-11T02:00:00"}, {"end": "2026-12-12T02:00:01Z"},
                      {"end": "2026-12-11T02:20:00Z", "step_seconds": 1}):
            result = await self.call("query_promql_range", args | extra, [])
            self.assertTrue(result.is_error)
            self.assertEqual(self.requests, [])

    async def test_tables_stdio_lists_only_read_tools(self):
        for protocol in ("auto", "legacy"):
            with self.subTest(protocol=protocol):
                params = StdioServerParameters(command=sys.executable, args=["-B", SCRIPT, "tables"], env=ENV)
                async with Client(params, mode=protocol) as client:
                    tools = (await client.list_tools()).tools
                self.assertEqual({tool.name for tool in tools}, TOOLS)
                self.assertTrue(all(tool.annotations.read_only_hint for tool in tools))

    def test_tables_rejects_write_flags_and_unsafe_endpoints(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("EMQXCLOUD_")} | ENV
        for flag in ("--allow-writes", "--allow-destructive", "--allow-integrations"):
            with self.subTest(flag=flag):
                result = subprocess.run([sys.executable, "-B", SCRIPT, "tables", flag], env=env,
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 2)
                self.assertIn("read-only", result.stderr)
                self.assertEqual(result.stdout, "")
        for endpoint in ("http://tables.example", "https://fake:secret@tables.example", "https://tables.example/v1/sql"):
            with self.subTest(endpoint=endpoint):
                with self.assertRaisesRegex(ValueError, "HTTPS origin") as error:
                    build_server("tables", env=ENV | {"EMQXCLOUD_TABLES_ENDPOINT": endpoint})
                self.assertNotIn(endpoint, str(error.exception))
