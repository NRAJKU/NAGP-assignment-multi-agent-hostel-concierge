"""TRACK C: Actual McpToolset + MCPServer Streamable HTTP wire integration test."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import contextlib
import json
import socket
import time

import pytest
import uvicorn
from google.adk.agents import LlmAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.models import BaseLlm
from google.adk.sessions import InMemorySessionService
from google.adk.tools.mcp_tool import McpToolset
from google.adk.tools.mcp_tool.mcp_session_manager import StreamableHTTPConnectionParams
from google.adk.tools.tool_context import ToolContext

from tests.phase1_poc.mcp_hmac_poc import (
    CONFIGURED_HOST_ID,
    NonceReplayCache,
    build_poc_mcp_asgi_app,
    create_signed_mcp_http_client_factory,
    last_server_observed_context,
    poc_mcp_context_headers,
)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextlib.asynccontextmanager
async def run_poc_mcp_server(
    *,
    clock=None,
) -> AsyncIterator[tuple[str, NonceReplayCache]]:
    clock_fn = clock if clock is not None else time.time
    replay_cache = NonceReplayCache(clock=clock_fn)
    _mcp_server, asgi_app = build_poc_mcp_asgi_app(
        replay_cache=replay_cache,
        clock=clock_fn,
    )
    port = _find_free_port()
    config = uvicorn.Config(
        asgi_app,
        host="127.0.0.1",
        port=port,
        log_level="error",
        lifespan="on",
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        for _ in range(50):
            try:
                _, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.close()
                await writer.wait_closed()
                break
            except OSError:
                await asyncio.sleep(0.05)
        yield f"http://127.0.0.1:{port}/mcp", replay_cache
    finally:
        server.should_exit = True
        await task


@pytest.mark.asyncio
async def test_mcp_toolset_dynamic_hmac_header_signing_over_streamable_http() -> None:
    """Verifies real ADK McpToolset connects to MCPServer over Streamable HTTP with dynamic HMAC headers."""
    async with run_poc_mcp_server() as (url, _cache):
        def header_provider(_ctx: ReadonlyContext) -> dict[str, str]:
            return poc_mcp_context_headers.get() or {}

        toolset = McpToolset(
            connection_params=StreamableHTTPConnectionParams(
                url=url,
                httpx_client_factory=create_signed_mcp_http_client_factory(),
            ),
            header_provider=header_provider,
            tool_filter=["poc_echo_action"],
        )

        token = poc_mcp_context_headers.set({
            "X-Trusted-Request-Id": "req-poc-1",
            "X-Trusted-Guest-Id": "G_POC",
            "X-Trusted-Room-Number": "305",
            "X-Execution-Phase": "validate",
        })
        try:
            tools = await toolset.get_tools()
            assert [t.name for t in tools] == ["poc_echo_action"]

            class _NoopLlm(BaseLlm):
                model: str = "noop"

                async def generate_content_async(self, llm_request, stream=False):
                    raise NotImplementedError
                    yield

            session_svc = InMemorySessionService()
            session = await session_svc.create_session(app_name="poc", user_id="u1")
            inv_ctx = InvocationContext(
                session_service=session_svc,
                invocation_id="inv-1",
                agent=LlmAgent(name="poc_agent", model=_NoopLlm()),
                session=session,
            )
            tool_ctx = ToolContext(inv_ctx)
            result = await tools[0].run_async(args={"message": "hello-mcp"}, tool_context=tool_ctx)
            text_payload = result["content"][0]["text"]
            parsed = json.loads(text_payload)
            assert parsed["status"] == "ok"
            assert parsed["echo"] == "hello-mcp"
            assert parsed["observed_host"] == CONFIGURED_HOST_ID
            assert parsed["observed_guest"] == "G_POC"
            assert parsed["observed_phase"] == "validate"
            assert last_server_observed_context["host_id"] == CONFIGURED_HOST_ID
        finally:
            poc_mcp_context_headers.reset(token)
            await toolset.close()
