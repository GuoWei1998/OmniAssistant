"""Bounded Streamable HTTP operations with official SDK sessions owned by the calling task."""

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta

import httpx
from jsonschema import Draft202012Validator

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import TextContent
from omniassistant.errors import ExecutionError, ToolError
from omniassistant.integrations.mcp.config import ServerConfig

MAX_RESPONSE = 1024 * 1024
MAX_TOOLS = 64
MAX_PAGES = 8


def _validate_schema(schema):
    """Schema validation must not fetch URLs supplied by an external server."""
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise MCPError("mcp_schema", "MCP schema must have an object root.")
    pending = [schema]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                if key in {"$ref", "$dynamicRef", "$recursiveRef", "$id"} and (
                    not isinstance(value, str) or not value.startswith("#")
                ):
                    raise MCPError("mcp_schema", "External schema references are not supported.")
                pending.append(value)
        elif isinstance(node, list):
            pending.extend(node)
    try:
        Draft202012Validator.check_schema(schema)
    except Exception:
        raise MCPError("mcp_schema", "Invalid MCP schema.") from None


class MCPError(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Definition:
    name: str
    description: str
    schema: dict
    digest: str

    @classmethod
    def from_tool(cls, tool):
        schema = tool.inputSchema
        _validate_schema(schema)
        if tool.outputSchema is not None:
            _validate_schema(tool.outputSchema)
        if not tool.description or len(tool.description) > 8192:
            raise MCPError("mcp_schema", "MCP tool description is missing or too large.")
        raw = json.dumps(tool.model_dump(mode="json", exclude_none=True), sort_keys=True)
        if len(raw.encode()) > 64 * 1024:
            raise MCPError("mcp_schema", "MCP tool definition is too large.")
        return cls(tool.name, tool.description, schema, hashlib.sha256(raw.encode()).hexdigest())


class _BoundedStream(httpx.AsyncByteStream):
    def __init__(self, stream, on_error=None):
        self.stream, self.on_error = stream, on_error

    async def __aiter__(self):
        size = 0
        try:
            async for chunk in self.stream:
                size += len(chunk)
                if size > MAX_RESPONSE:
                    raise MCPError(
                        "mcp_response_limit", "MCP response exceeds the transport limit."
                    )
                yield chunk
        except MCPError as error:
            if self.on_error:
                self.on_error(error)
            raise

    async def aclose(self):
        await self.stream.aclose()


async def _bound_response(response):
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise MCPError("mcp_content_encoding", "Compressed MCP responses are not supported.")
    response.stream = _BoundedStream(response.stream)


def _http_client(headers=None, timeout=None, auth=None):
    return httpx.AsyncClient(
        headers={**(headers or {}), "Accept-Encoding": "identity"},
        timeout=timeout,
        auth=auth,
        trust_env=False,
        follow_redirects=False,
        event_hooks={"response": [_bound_response]},
    )


def _failure_code(error):
    errors = [error]
    while errors:
        current = errors.pop()
        if isinstance(current, httpx.HTTPStatusError) and current.response.status_code in (
            401,
            403,
        ):
            return "mcp_auth"
        if isinstance(current, (TimeoutError, httpx.TimeoutException)):
            return "mcp_timeout"
        if isinstance(current, MCPError):
            return current.code
        errors.extend(getattr(current, "exceptions", ()))
    return "mcp_unavailable"


class _BoundedSession:
    """Surface stream-limit failures even when the SDK parser only logs an exception."""

    def __init__(self, session, failed, errors):
        self.session, self.failed, self.errors = session, failed, errors

    async def _request(self, method, *args, **kwargs):
        request = asyncio.create_task(method(*args, **kwargs))
        failure = asyncio.create_task(self.failed.wait())
        try:
            await asyncio.wait((request, failure), return_when=asyncio.FIRST_COMPLETED)
            if self.errors:
                raise self.errors[0]
            return await request
        finally:
            for task in (request, failure):
                if not task.done():
                    task.cancel()
            await asyncio.gather(request, failure, return_exceptions=True)

    async def initialize(self):
        return await self._request(self.session.initialize)

    async def list_tools(self, **kwargs):
        return await self._request(self.session.list_tools, **kwargs)

    async def call_tool(self, *args):
        return await self._request(self.session.call_tool, *args)


class MCPClient:
    def __init__(self, config: ServerConfig):
        self.config = config

    @asynccontextmanager
    async def session(self):
        headers = {"Authorization": f"Bearer {self.config.token}"} if self.config.token else {}
        failed, errors = asyncio.Event(), []

        def signal(error):
            errors.append(error)
            failed.set()

        async def capture(response):
            response.stream = _BoundedStream(response.stream, signal)

        # Each operation owns and closes its transport in the same asyncio task.
        # A fresh connection never means replaying an earlier tools/call.
        async with _http_client(
            headers=headers, timeout=httpx.Timeout(self.config.timeout_s)
        ) as http:
            http.event_hooks["response"].append(capture)
            async with streamable_http_client(self.config.url, http_client=http) as (
                read,
                write,
                _,
            ):
                async with ClientSession(
                    read, write, read_timeout_seconds=timedelta(seconds=self.config.timeout_s)
                ) as session:
                    bounded = _BoundedSession(session, failed, errors)
                    await bounded.initialize()
                    yield bounded

    async def _list(self, session):
        cursor, seen, tools = None, set(), {}
        for _ in range(MAX_PAGES):
            result = await session.list_tools(cursor=cursor)
            for tool in result.tools:
                if tool.name in tools or len(tools) >= MAX_TOOLS:
                    raise MCPError("mcp_discovery", "Duplicate or excessive MCP tools.")
                tools[tool.name] = tool
            cursor = result.nextCursor
            if not cursor:
                break
            if cursor in seen:
                raise MCPError("mcp_discovery", "MCP pagination did not advance.")
            seen.add(cursor)
        else:
            raise MCPError("mcp_discovery", "MCP tool pagination exceeds its limit.")
        if not set(self.config.tools) <= tools.keys():
            raise MCPError("mcp_discovery", "Configured MCP tools are missing.")
        return tuple(Definition.from_tool(tools[name]) for name in self.config.tools)

    async def discover(self):
        try:
            async with asyncio.timeout(self.config.timeout_s):
                async with self.session() as session:
                    return await self._list(session)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            raise MCPError(
                _failure_code(error), f"MCP discovery failed for {self.config.name}."
            ) from None

    async def call(self, definition: Definition, arguments: dict, *, read_only: bool):
        submitted = False
        try:
            async with asyncio.timeout(self.config.timeout_s):
                async with self.session() as session:
                    current = {item.name: item for item in await self._list(session)}
                    if current[definition.name].digest != definition.digest:
                        raise MCPError(
                            "mcp_capabilities_changed", "MCP definition changed; restart the host."
                        )
                    submitted = True
                    result = await session.call_tool(definition.name, arguments)
        except asyncio.CancelledError:
            if submitted and not read_only:
                raise ExecutionError(
                    "mcp_outcome_unknown", "MCP call was interrupted; do not replay it."
                ) from None
            raise
        except Exception as error:
            if submitted and not read_only:
                raise ExecutionError(
                    "mcp_outcome_unknown", "MCP call outcome is unknown; do not replay it."
                ) from None
            raise ToolError(
                _failure_code(error), "MCP call failed; no automatic retry was performed."
            ) from None

        if result.isError:
            raise ToolError("mcp_tool_error", "External MCP tool reported an execution error.")
        if any(not isinstance(block, TextContent) for block in result.content):
            raise ToolError(
                "mcp_result_type", "This adapter accepts text and structured JSON only."
            )
        return {
            "server": self.config.name,
            "tool": definition.name,
            "content": [
                block.model_dump(mode="json", exclude_none=True) for block in result.content
            ],
            "structured": result.structuredContent,
        }
