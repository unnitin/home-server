"""The harness's connection to the homelab MCP server (streamable HTTP).

It sends the bearer token, and X-Homelab-Model so the audit log records which
model made each call. What a token may see and call is decided by the server.
"""

from __future__ import annotations

import json
from contextlib import AsyncExitStack
from typing import Any, Optional

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

Json = dict[str, Any]

CLIENT_NAME = "homelab-agent"


class MCPError(RuntimeError):
    pass


def envelope(result: Any) -> Json:
    """A CallToolResult as the server's envelope (status, summary, data...)."""
    text = "".join(getattr(c, "text", "") for c in (result.content or []))
    if getattr(result, "isError", False):
        return {"status": "error", "summary": text[:500] or "the tool failed"}
    structured = getattr(result, "structuredContent", None)
    if isinstance(structured, dict) and "status" in structured:
        return structured
    if isinstance(structured, dict) and isinstance(structured.get("result"), dict):
        return structured["result"]
    try:
        value = json.loads(text)
        if isinstance(value, dict) and "status" in value:
            return value
    except (json.JSONDecodeError, TypeError):
        pass
    # a deprecated text tool: plain text, wrapped so the loop sees one shape
    return {"status": "ok", "summary": text[:200], "data": {"text": text}}


class MCP:
    def __init__(
        self,
        url: str,
        token: Optional[str],
        model_label: str = "",
        timeout: float = 120,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        self.url = url
        self.headers = {}
        if token:
            self.headers["authorization"] = f"Bearer {token}"
        if model_label:
            self.headers["x-homelab-model"] = model_label
        self.timeout = timeout
        self.transport = transport
        self.instructions = ""
        self._stack: Optional[AsyncExitStack] = None
        self._session: Optional[ClientSession] = None
        self._tools: Optional[list[Json]] = None

    async def __aenter__(self) -> "MCP":
        self._stack = AsyncExitStack()
        try:
            http = await self._stack.enter_async_context(
                httpx.AsyncClient(
                    headers=self.headers,
                    timeout=httpx.Timeout(self.timeout, read=self.timeout + 60),
                    transport=self.transport,
                    follow_redirects=True,
                )
            )
            read, write, _ = await self._stack.enter_async_context(
                streamable_http_client(self.url, http_client=http)
            )
            self._session = await self._stack.enter_async_context(
                ClientSession(read, write)
            )
            init = await self._session.initialize()
        except BaseException as err:
            # A failed request inside the transport's task group cancels this task
            # (err is then CancelledError); closing the stack ends the group and
            # raises the real failure, which is what to report.
            cause: BaseException = err
            try:
                await self._stack.aclose()
            except BaseException as closing:
                cause = closing
            if isinstance(err, (KeyboardInterrupt, SystemExit)):
                raise
            raise MCPError(
                f"can't reach the MCP server at {self.url}: {_why(cause)}"
            ) from None
        self.instructions = init.instructions or ""
        return self

    async def __aexit__(self, *exc) -> None:
        if self._stack is not None:
            await self._stack.aclose()

    async def list_tools(self) -> list[Json]:
        """The tools this token may use, as {name, description, inputSchema}."""
        if self._tools is None:
            assert self._session is not None
            listed = await self._session.list_tools()
            self._tools = [
                {
                    "name": t.name,
                    "description": t.description or "",
                    "inputSchema": t.inputSchema
                    or {"type": "object", "properties": {}},
                }
                for t in listed.tools
            ]
        return self._tools

    async def call(self, name: str, args: Json) -> Json:
        assert self._session is not None
        try:
            result = await self._session.call_tool(name, args)
        except Exception as err:  # a protocol error: report it like a tool error
            return {"status": "error", "summary": f"{name}: {_why(err)}"[:500]}
        return envelope(result)


def _why(err: BaseException) -> str:
    """The first useful message inside an exception group."""
    inner = getattr(err, "exceptions", None)
    if inner:
        return _why(inner[0])
    if isinstance(err, httpx.HTTPStatusError):
        code = err.response.status_code
        if code == 401:
            return "401: the token is missing, unknown or revoked"
        return f"HTTP {code}"
    return f"{type(err).__name__}: {err}" if str(err) else type(err).__name__
