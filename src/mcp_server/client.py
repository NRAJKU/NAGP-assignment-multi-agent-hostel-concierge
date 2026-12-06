"""Specialist-scoped MCP clients and ADK McpToolset factories with allow-list & HMAC enforcement."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import contextlib
from contextvars import ContextVar
import json
from typing import Any

import httpx2
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.tools.mcp_tool import McpToolset
from google.adk.tools.mcp_tool.mcp_session_manager import StreamableHTTPConnectionParams
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from src.mcp_server.security import (
    CONFIGURED_HOST_ID,
    FORBIDDEN_MODEL_ARG_KEYS,
    SPECIALIST_TOOL_ALLOWLISTS,
    SpecialistName,
    sign_host_headers,
)

mcp_client_context_headers: ContextVar[dict[str, str] | None] = ContextVar(
    "mcp_client_context_headers", default=None
)


class ToolAllowListError(PermissionError):
    """Raised when a specialist client attempts to call a tool outside its allow-list."""

    def __init__(self, specialist_name: str, tool_name: str) -> None:
        self.error_code = "TOOL_NOT_ALLOWED"
        super().__init__(f"Specialist {specialist_name!r} is not allowed to invoke tool {tool_name!r}.")


class IdentityOverrideError(PermissionError):
    """Raised when caller/model arguments attempt to inject forbidden identity or control keys."""

    def __init__(self, tool_name: str, forbidden_keys: list[str]) -> None:
        self.error_code = "IDENTITY_OVERRIDE_BLOCKED"
        self.forbidden_keys = forbidden_keys
        super().__init__(
            f"Tool {tool_name!r} rejected forbidden identity/control arguments: {forbidden_keys}."
        )


def assert_no_forbidden_identity_args(tool_name: str, arguments: dict[str, Any] | None) -> None:
    if not arguments:
        return
    present = sorted(k for k in arguments if k in FORBIDDEN_MODEL_ARG_KEYS)
    if present:
        raise IdentityOverrideError(tool_name, present)


def create_signed_mcp_http_client_factory(
    *,
    specialist_name: SpecialistName,
    specialist_secret: str,
    host_id: str = CONFIGURED_HOST_ID,
    context_headers_provider: Callable[[], dict[str, str]] | None = None,
):
    """Creates an httpx2.AsyncClient factory signing requests strictly as specialist_name."""
    if specialist_name not in SPECIALIST_TOOL_ALLOWLISTS:
        raise ValueError(f"Unknown specialist {specialist_name!r}")

    def factory(
        headers: dict[str, str] | None = None,
        timeout: httpx2.Timeout | None = None,
        auth: httpx2.Auth | None = None,
    ) -> httpx2.AsyncClient:
        async def sign_request(request: httpx2.Request) -> None:
            body = await request.aread()
            dynamic_ctx = (
                context_headers_provider()
                if context_headers_provider is not None
                else (mcp_client_context_headers.get() or {})
            )
            merged_ctx = {**(headers or {}), **dynamic_ctx}
            signed = sign_host_headers(
                method=request.method,
                path=request.url.path,
                body=body,
                context_headers=merged_ctx,
                secret=specialist_secret,
                specialist_id=specialist_name,
                host_id=host_id,
            )
            for k, v in signed.items():
                request.headers[k] = v

        client_kwargs: dict[str, Any] = {
            "event_hooks": {"request": [sign_request]},
        }
        if timeout is not None:
            client_kwargs["timeout"] = timeout
        if headers is not None:
            client_kwargs["headers"] = headers
        if auth is not None:
            client_kwargs["auth"] = auth
        return httpx2.AsyncClient(**client_kwargs)

    return factory


class SpecialistMcpClient:
    """Official Python MCP SDK Streamable HTTP client enforcing specialist allow-lists and signed context."""

    def __init__(
        self,
        *,
        specialist_name: SpecialistName,
        mcp_url: str,
        specialist_secret: str,
        host_id: str = CONFIGURED_HOST_ID,
    ) -> None:
        if specialist_name not in SPECIALIST_TOOL_ALLOWLISTS:
            raise ValueError(f"Unknown specialist {specialist_name!r}")
        self.specialist_name = specialist_name
        self.allowed_tools = SPECIALIST_TOOL_ALLOWLISTS[specialist_name]
        self._mcp_url = mcp_url
        self._specialist_secret = specialist_secret
        self._host_id = host_id

    @contextlib.asynccontextmanager
    async def connect(self, *, context_headers: dict[str, str]):
        """Opens an authenticated Streamable HTTP MCP ClientSession with out-of-band context."""
        factory = create_signed_mcp_http_client_factory(
            specialist_name=self.specialist_name,
            specialist_secret=self._specialist_secret,
            host_id=self._host_id,
            context_headers_provider=lambda: context_headers,
        )
        http_client = factory()
        async with http_client:
            async with streamable_http_client(
                url=self._mcp_url,
                http_client=http_client,
            ) as (read_stream, write_stream):
                async with ClientSession(read_stream, write_stream) as session:
                    await session.initialize()
                    yield _AllowedSessionProxy(
                        specialist_name=self.specialist_name,
                        allowed_tools=self.allowed_tools,
                        session=session,
                    )


class _AllowedSessionProxy:
    """Enforces allow-lists at both discovery (list_tools) and execution (call_tool) boundaries."""

    def __init__(
        self,
        *,
        specialist_name: SpecialistName,
        allowed_tools: frozenset[str],
        session: ClientSession,
    ) -> None:
        self._specialist_name = specialist_name
        self._allowed_tools = allowed_tools
        self._session = session

    async def list_raw_server_tools(self) -> list[Any]:
        resp = await self._session.list_tools()
        return list(resp.tools)

    async def list_tools(self) -> list[Any]:
        resp = await self._session.list_tools()
        return [t for t in resp.tools if t.name in self._allowed_tools]

    async def call_tool(self, tool_name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        if tool_name not in self._allowed_tools:
            raise ToolAllowListError(self._specialist_name, tool_name)
        assert_no_forbidden_identity_args(tool_name, arguments)
        result = await self._session.call_tool(tool_name, arguments or {})
        if result.structured_content is not None:
            return dict(result.structured_content)
        is_error = bool(result.is_error)
        if result.content:
            first = result.content[0]
            text = getattr(first, "text", None)
            if isinstance(text, str):
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, dict):
                        return dict(parsed)
                except json.JSONDecodeError:
                    return {
                        "status": "error",
                        "error_code": "MCP_TOOL_ERROR" if is_error else "INVALID_TOOL_RESPONSE",
                        "is_error": is_error,
                        "message": text,
                    }
        return {
            "status": "error",
            "error_code": "MCP_TOOL_ERROR" if is_error else "EMPTY_TOOL_RESPONSE",
            "is_error": is_error,
            "message": "MCP tool error" if is_error else "Empty MCP response",
        }


def create_specialist_mcp_toolset(
    *,
    specialist_name: SpecialistName,
    mcp_url: str,
    specialist_secret: str,
    header_provider: Callable[[ReadonlyContext], dict[str, str] | Awaitable[dict[str, str]]] | None = None,
    host_id: str = CONFIGURED_HOST_ID,
) -> McpToolset:
    """Builds an ADK McpToolset bound exclusively to specialist_name and its own secret."""
    if specialist_name not in SPECIALIST_TOOL_ALLOWLISTS:
        raise ValueError(f"Unknown specialist {specialist_name!r}")

    def _default_header_provider(_ctx: ReadonlyContext) -> dict[str, str]:
        return mcp_client_context_headers.get() or {}

    return McpToolset(
        connection_params=StreamableHTTPConnectionParams(
            url=mcp_url,
            httpx_client_factory=create_signed_mcp_http_client_factory(
                specialist_name=specialist_name,
                specialist_secret=specialist_secret,
                host_id=host_id,
            ),
        ),
        tool_filter=sorted(SPECIALIST_TOOL_ALLOWLISTS[specialist_name]),
        header_provider=header_provider or _default_header_provider,
    )
