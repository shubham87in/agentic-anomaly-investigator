"""Route the investigator's warehouse access through governed-text2sql-mcp.

`MCPWarehouse` implements the same ``Warehouse`` protocol as the SQLite and Snowflake backends, but
every query (the SQL the model wrote *and* the verifier's own queries) is sent to the ``run_sql`` tool
of a governed-text2sql-mcp server. The server applies its own guardrails before anything runs:

- a parser-based SQL guard (single read-only statement, exposed models only, no file/system
  functions, PII columns blocked, a row cap),
- cost guardrails (no cartesian joins, large fact tables must be filtered),
- an audit log entry per call.

So the investigator's local regex guard (``sql_guard``) and its read-only connection are joined by a
third, independent layer that the agent cannot configure. A server rejection fails the investigation
closed (``Status.FAILED`` with the server's rule id and reason); it is never retried around.

Which tables the server exposes comes from dbt YAML: ``integrations/text2sql_mcp/`` declares the
investigator's three metric tables as ``access: public`` + ``meta.ai_enabled: true``.

Transport: the official MCP Python SDK (``pip install '.[mcp]'``), over stdio (the server is started
as a subprocess) or Streamable HTTP (``TEXT2SQL_MCP_URL``). Anything that maps a tool name and
arguments to the tool's JSON result can be passed instead (``ToolCaller``), which is how the unit
tests run without the SDK.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import os
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .sql_guard import SQLRejected

ToolCaller = Callable[[str, dict[str, Any]], dict[str, Any]]

DEFAULT_PROJECT = Path("integrations/text2sql_mcp")


def _mcp() -> Any:
    try:
        import mcp  # optional dependency: pip install '.[mcp]'
    except ImportError as exc:
        raise RuntimeError("The MCP integration needs the MCP SDK: pip install '.[mcp]'") from exc
    return mcp


class GovernedQueryRejected(SQLRejected):
    """The MCP server refused the query. ``rule`` is the server's guardrail id (e.g. ``table``, ``pii``)."""

    def __init__(self, message: str, rule: str | None = None) -> None:
        super().__init__(f"governed-text2sql-mcp rejected the query ({rule or 'error'}): {message}")
        self.rule = rule


@dataclass
class MCPCall:
    """One ``run_sql`` round trip, kept for the trace and tests."""

    sent: str
    ran: str | None = None
    rows: int = 0
    rejected_by: str | None = None
    error: str | None = None


@dataclass
class MCPWarehouse:
    """A ``Warehouse`` whose ``query`` goes through governed-text2sql-mcp's ``run_sql`` tool."""

    call_tool: ToolCaller
    dialect: str = "sqlite"  # the dialect of the warehouse *behind* the server
    calls: list[MCPCall] = field(default_factory=list)
    _close: Callable[[], None] | None = None

    def query(self, sql: str) -> list[dict[str, Any]]:
        call = MCPCall(sent=sql)
        self.calls.append(call)
        result = self.call_tool("run_sql", {"sql": sql})
        if "clarification" in result:  # only happens when a question is passed; we never pass one
            call.error = "clarification requested"
            raise GovernedQueryRejected(json.dumps(result["clarification"]), "clarification")
        if result.get("error"):
            call.rejected_by, call.error = result.get("guardrail"), str(result["error"])
            raise GovernedQueryRejected(str(result["error"]).removeprefix("Rejected: "), result.get("guardrail"))
        call.ran = result.get("sql")
        rows = result.get("rows")
        if not isinstance(rows, list):
            call.error = "no rows in the tool result"
            raise GovernedQueryRejected(f"unexpected tool result: {json.dumps(result)[:200]}", "protocol")
        call.rows = len(rows)
        return rows

    def close(self) -> None:
        if self._close is not None:
            self._close()
            self._close = None


class MCPSession:
    """A synchronous handle on an ``mcp.Client`` that lives in a background event loop.

    The investigator is synchronous; the MCP SDK is async. One task owns the client for its whole
    life (the SDK's task groups must be entered and exited in the same task) and serves tool calls
    from a queue, so a single server process handles every query of an investigation.
    """

    def __init__(self, server: Any, timeout: float = 60.0) -> None:
        self._client_cls = _mcp().Client
        self._server = server
        self.timeout = timeout
        self._loop = asyncio.new_event_loop()
        self._ready: concurrent.futures.Future[None] = concurrent.futures.Future()
        self._queue: asyncio.Queue[tuple[str, dict[str, Any], concurrent.futures.Future[Any]] | None] | None = None
        self._thread = threading.Thread(target=self._loop.run_until_complete, args=(self._serve(),), daemon=True)
        self._thread.start()
        self._ready.result(timeout)  # raises if the server could not be started or initialized

    async def _serve(self) -> None:
        self._queue = asyncio.Queue()
        try:
            async with self._client_cls(self._server) as client:
                self._ready.set_result(None)
                while (item := await self._queue.get()) is not None:
                    name, args, fut = item
                    try:
                        fut.set_result(await client.call_tool(name, args))
                    except Exception as exc:  # noqa: BLE001 - handed to the caller's thread
                        fut.set_exception(exc)
        except Exception as exc:
            if not self._ready.done():
                self._ready.set_exception(exc)
            else:
                raise

    def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if self._queue is None or not self._thread.is_alive():
            raise RuntimeError("MCP session is closed")
        fut: concurrent.futures.Future[Any] = concurrent.futures.Future()
        self._loop.call_soon_threadsafe(self._queue.put_nowait, (name, args, fut))
        return tool_result_json(fut.result(self.timeout))

    def close(self) -> None:
        if self._queue is not None and self._thread.is_alive():
            self._loop.call_soon_threadsafe(self._queue.put_nowait, None)
            self._thread.join(self.timeout)


def tool_result_json(result: Any) -> dict[str, Any]:
    """The JSON object a tool returned: structured content when present, else the first text block."""
    if getattr(result, "is_error", False):
        text = " ".join(getattr(c, "text", "") for c in getattr(result, "content", []) or [])
        raise RuntimeError(f"MCP tool error: {text.strip() or 'unknown'}")
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    for block in getattr(result, "content", []) or []:
        if getattr(block, "type", None) == "text":
            parsed = json.loads(block.text)
            if isinstance(parsed, dict):
                return parsed
    raise RuntimeError("MCP tool returned no JSON object")


def stdio_server(
    db: Path, project_dir: Path | None = None, command: str | None = None, audit_dir: Path | None = None
) -> Any:
    """Parameters to launch governed-text2sql-mcp as a stdio subprocess over the investigator's tables.

    ``command`` defaults to ``TEXT2SQL_MCP_COMMAND`` or ``governed-text2sql-mcp`` (installed with
    ``pip install 'governed-text2sql-mcp @ git+https://github.com/shubham87in/governed-text2sql-mcp'``).
    The server writes its audit log to ``data/audit.jsonl`` under ``audit_dir`` (default: the cwd).
    """
    project = (project_dir or Path(os.environ.get("TEXT2SQL_MCP_PROJECT", DEFAULT_PROJECT))).resolve()
    cmd, *args = (command or os.environ.get("TEXT2SQL_MCP_COMMAND", "governed-text2sql-mcp")).split()
    env = {
        **os.environ,
        "DBT_PROJECT_DIR": str(project),
        "NIMBUS_DB": str(db.resolve()),
        "TEXT2SQL_CLARIFY": "0",  # the investigator never sends a user question to run_sql
        "MCP_TRANSPORT": "stdio",
    }
    return _mcp().StdioServerParameters(command=cmd, args=args, env=env, cwd=str(audit_dir) if audit_dir else None)


def connect(db: Path, dialect: str | None = None, timeout: float = 60.0) -> MCPWarehouse:
    """An ``MCPWarehouse`` on a server at ``TEXT2SQL_MCP_URL`` (Streamable HTTP), or a stdio subprocess."""
    url = os.environ.get("TEXT2SQL_MCP_URL")
    session = MCPSession(url if url else stdio_server(db), timeout=timeout)
    return MCPWarehouse(
        session.call_tool, dialect=dialect or os.environ.get("TEXT2SQL_MCP_DIALECT", "sqlite"), _close=session.close
    )
