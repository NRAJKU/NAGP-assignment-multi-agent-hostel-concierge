"""Phase 1 compatibility tests for ADK ToolContext.request_confirmation + AgentTool + App resumability."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from dataclasses import dataclass
import json
from typing import Any

import pytest
from google.adk.agents import LlmAgent
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.apps import App, ResumabilityConfig
from google.adk.models import BaseLlm, LlmRequest, LlmResponse
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.adk.tools import AgentTool, FunctionTool, ToolContext
from google.adk.tools.mcp_tool import McpToolset
from google.adk.tools.mcp_tool.mcp_session_manager import StreamableHTTPConnectionParams
from google.genai import types

from tests.phase1_poc.mcp_hmac_poc import (
    create_signed_mcp_http_client_factory,
    poc_mcp_context_headers,
)
from tests.phase1_poc.test_mcp_streamable_http_poc import run_poc_mcp_server


class ScriptedStubLlm(BaseLlm):
    """Deterministic offline LLM stub driving exact tool-calling sequences."""

    model: str = "stub-gemini"
    script_name: str = "default"
    handler: Any = None

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        content = self.handler(llm_request)
        yield LlmResponse(content=content, turn_complete=True)


def _extract_last_function_response(llm_request: LlmRequest) -> types.FunctionResponse | None:
    for content in reversed(llm_request.contents):
        for part in reversed(content.parts or []):
            if part.function_response is not None:
                return part.function_response
    return None


@pytest.mark.asyncio
async def test_direct_child_agent_tool_request_confirmation_cannot_resume_in_adk() -> None:
    """Documents factual ADK 2.16.0 behavior: request_confirmation inside AgentTool child is not resumable."""

    def child_tool(value: str, tool_context: ToolContext) -> dict[str, str]:
        tool_context.request_confirmation(hint="Confirm child tool", payload={"value": value})
        return {"status": "waiting"}

    def child_llm_handler(req: LlmRequest) -> types.Content:
        fr = _extract_last_function_response(req)
        if fr is None:
            return types.Content(
                role="model",
                parts=[types.Part(function_call=types.FunctionCall(name="child_tool", id="c1", args={"value": "x"}))],
            )
        return types.Content(role="model", parts=[types.Part.from_text(text=f"child saw {fr.response}")])

    def parent_llm_handler(req: LlmRequest) -> types.Content:
        fr = _extract_last_function_response(req)
        if fr is None:
            return types.Content(
                role="model",
                parts=[types.Part(function_call=types.FunctionCall(name="child_spec", id="p1", args={"request": "go"}))],
            )
        return types.Content(role="model", parts=[types.Part.from_text(text=f"parent got: {fr.response}")])

    child = LlmAgent(
        name="child_spec",
        model=ScriptedStubLlm(handler=child_llm_handler),
        tools=[FunctionTool(child_tool)],
    )
    parent = LlmAgent(
        name="parent_orch",
        model=ScriptedStubLlm(handler=parent_llm_handler),
        tools=[AgentTool(agent=child)],
    )
    app = App(
        name="direct_child_poc",
        root_agent=parent,
        resumability_config=ResumabilityConfig(is_resumable=True),
    )
    session_service = InMemorySessionService()
    runner = Runner(app=app, session_service=session_service)
    session = await session_service.create_session(app_name="direct_child_poc", user_id="u1")

    events = []
    async for ev in runner.run_async(
        user_id="u1",
        session_id=session.id,
        new_message=types.Content(role="user", parts=[types.Part.from_text(text="go")]),
    ):
        events.append(ev)

    # Confirm no adk_request_confirmation bubbled to top-level runner and AgentTool returned its warning string.
    confirmation_calls = [
        fc
        for ev in events
        for fc in ev.get_function_calls()
        if fc.name == "adk_request_confirmation"
    ]
    assert confirmation_calls == []
    final_texts = [
        p.text
        for ev in events
        if ev.content and ev.content.parts
        for p in ev.content.parts
        if p.text
    ]
    assert any("AgentTool cannot resume" in t for t in final_texts)


@dataclass
class _PocRequestState:
    pending_proposal: dict[str, Any] | None = None
    approved_grant: bool = False
    rejected: bool = False
    mcp_execute_calls: int = 0
    mcp_validate_calls: int = 0


@pytest.mark.asyncio
async def test_adk_resumable_app_agent_tool_pause_and_resume_approve_and_reject() -> None:
    """Verifies supported ADK pause/resume across AgentTool + signed McpToolset + App(ResumabilityConfig)."""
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

        # Specialist callback: validates without executing when grant absent; executes once when approved.
        async def specialist_before_tool(tool, args, tool_context: ToolContext):
            req_state: _PocRequestState = tool_context.state["temp:req_state"]
            if not req_state.approved_grant:
                req_state.mcp_validate_calls += 1
                req_state.pending_proposal = {
                    "action_id": "poc_act_001",
                    "tool": tool.name,
                    "args": dict(args),
                }
                return {
                    "status": "PENDING_APPROVAL",
                    "action_id": "poc_act_001",
                    "summary": f"Proposed {tool.name} with {args}",
                }
            req_state.mcp_execute_calls += 1
            return None  # Allow real signed MCP call to proceed.

        def specialist_llm(req: LlmRequest) -> types.Content:
            fr = _extract_last_function_response(req)
            if fr is None:
                return types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                name="poc_echo_action",
                                id="mcp_call_1",
                                args={"message": "approved-payload"},
                            )
                        )
                    ],
                )
            return types.Content(
                role="model",
                parts=[types.Part.from_text(text=json.dumps(fr.response))],
            )

        specialist = LlmAgent(
            name="poc_specialist",
            model=ScriptedStubLlm(handler=specialist_llm),
            tools=[toolset],
            before_tool_callback=specialist_before_tool,
        )

        # Parent Orchestrator callbacks bridging child proposal <-> native ADK ToolContext.request_confirmation.
        async def orch_before_tool(tool, args, tool_context: ToolContext):
            req_state: _PocRequestState = tool_context.state["temp:req_state"]
            if tool_context.tool_confirmation is not None:
                if tool_context.tool_confirmation.confirmed:
                    req_state.approved_grant = True
                    # Update outbound MCP header phase to execute for the approved run.
                    poc_mcp_context_headers.set({
                        "X-Trusted-Request-Id": "req-adk-exec",
                        "X-Trusted-Guest-Id": "G_POC",
                        "X-Trusted-Room-Number": "305",
                        "X-Execution-Phase": "execute",
                    })
                    return None  # Re-run AgentTool to execute real MCP tool once.
                # Rejected: mark rejected, clear pending proposal, do NOT invoke specialist or MCP tool.
                req_state.rejected = True
                req_state.pending_proposal = None
                return {"status": "REJECTED", "message": "Guest rejected action poc_act_001."}
            return None

        async def orch_after_tool(tool, args, tool_context: ToolContext, tool_response):
            req_state: _PocRequestState = tool_context.state["temp:req_state"]
            if (
                tool_context.tool_confirmation is None
                and not req_state.rejected
                and req_state.pending_proposal is not None
                and not req_state.approved_grant
            ):
                tool_context.request_confirmation(
                    hint="Approve poc_echo_action?",
                    payload=req_state.pending_proposal,
                )
                return {
                    "status": "AWAITING_APPROVAL",
                    "proposal": req_state.pending_proposal,
                }
            return None

        def orch_llm(req: LlmRequest) -> types.Content:
            last_content = req.contents[-1] if req.contents else None
            last_user_text = "".join(
                p.text or ""
                for p in (last_content.parts or [])
                if last_content and last_content.role == "user"
            )
            if "follow-up" in last_user_text:
                return types.Content(
                    role="model",
                    parts=[types.Part.from_text(text="Follow-up works on clean session history.")],
                )
            if last_content and any(p.function_response is not None for p in (last_content.parts or [])):
                fr = next(p.function_response for p in last_content.parts if p.function_response is not None)
                return types.Content(
                    role="model",
                    parts=[types.Part.from_text(text=f"Orchestrator final: {fr.response}")],
                )
            return types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            name="poc_specialist",
                            id="orch_spec_1",
                            args={"request": "Run poc_echo_action"},
                        )
                    )
                ],
            )

        orchestrator = LlmAgent(
            name="poc_orchestrator",
            model=ScriptedStubLlm(handler=orch_llm),
            tools=[AgentTool(agent=specialist)],
            before_tool_callback=orch_before_tool,
            after_tool_callback=orch_after_tool,
        )
        app = App(
            name="phase1_resumable_poc",
            root_agent=orchestrator,
            resumability_config=ResumabilityConfig(is_resumable=True),
        )
        session_service = InMemorySessionService()
        runner = Runner(app=app, session_service=session_service)

        try:
            # --- Case 1: Pause -> Approve -> Execute once -> Follow-up turn ---
            session1 = await session_service.create_session(app_name="phase1_resumable_poc", user_id="u1")
            state1 = _PocRequestState()
            tok = poc_mcp_context_headers.set({
                "X-Trusted-Request-Id": "req-adk-val",
                "X-Trusted-Guest-Id": "G_POC",
                "X-Trusted-Room-Number": "305",
                "X-Execution-Phase": "validate",
            })
            try:
                pause_events = []
                async for ev in runner.run_async(
                    user_id="u1",
                    session_id=session1.id,
                    new_message=types.Content(role="user", parts=[types.Part.from_text(text="run gated")]),
                    state_delta={"temp:req_state": state1},
                ):
                    pause_events.append(ev)

                confirm_fc = next(
                    fc
                    for ev in pause_events
                    for fc in ev.get_function_calls()
                    if fc.name == "adk_request_confirmation"
                )
                paused_invocation_id = pause_events[-1].invocation_id
                assert state1.mcp_validate_calls == 1
                assert state1.mcp_execute_calls == 0

                # Resume with explicit approval.
                resume_events = []
                async for ev in runner.run_async(
                    user_id="u1",
                    session_id=session1.id,
                    invocation_id=paused_invocation_id,
                    new_message=types.Content(
                        role="user",
                        parts=[
                            types.Part(
                                function_response=types.FunctionResponse(
                                    name="adk_request_confirmation",
                                    id=confirm_fc.id,
                                    response={"confirmed": True},
                                )
                            )
                        ],
                    ),
                    state_delta={"temp:req_state": state1},
                ):
                    resume_events.append(ev)

                assert state1.mcp_execute_calls == 1
                resumed_text = "\n".join(
                    p.text
                    for ev in resume_events
                    if ev.content and ev.content.parts
                    for p in ev.content.parts
                    if p.text
                )
                assert "approved-payload" in resumed_text
                assert "execute" in resumed_text

                # Verify session history integrity with a subsequent turn.
                followup_events = []
                async for ev in runner.run_async(
                    user_id="u1",
                    session_id=session1.id,
                    new_message=types.Content(role="user", parts=[types.Part.from_text(text="follow-up check")]),
                    state_delta={"temp:req_state": _PocRequestState()},
                ):
                    followup_events.append(ev)
                assert any(
                    "Follow-up works on clean session history." in (p.text or "")
                    for ev in followup_events
                    if ev.content and ev.content.parts
                    for p in ev.content.parts
                )
            finally:
                poc_mcp_context_headers.reset(tok)

            # --- Case 2: Pause -> Reject -> Zero MCP executions ---
            session2 = await session_service.create_session(app_name="phase1_resumable_poc", user_id="u1")
            state2 = _PocRequestState()
            tok2 = poc_mcp_context_headers.set({
                "X-Trusted-Request-Id": "req-adk-rej",
                "X-Trusted-Guest-Id": "G_POC",
                "X-Trusted-Room-Number": "305",
                "X-Execution-Phase": "validate",
            })
            try:
                pause_events_2 = []
                async for ev in runner.run_async(
                    user_id="u1",
                    session_id=session2.id,
                    new_message=types.Content(role="user", parts=[types.Part.from_text(text="run gated")]),
                    state_delta={"temp:req_state": state2},
                ):
                    pause_events_2.append(ev)

                confirm_fc_2 = next(
                    fc
                    for ev in pause_events_2
                    for fc in ev.get_function_calls()
                    if fc.name == "adk_request_confirmation"
                )
                paused_inv_2 = pause_events_2[-1].invocation_id

                reject_events = []
                async for ev in runner.run_async(
                    user_id="u1",
                    session_id=session2.id,
                    invocation_id=paused_inv_2,
                    new_message=types.Content(
                        role="user",
                        parts=[
                            types.Part(
                                function_response=types.FunctionResponse(
                                    name="adk_request_confirmation",
                                    id=confirm_fc_2.id,
                                    response={"confirmed": False},
                                )
                            )
                        ],
                    ),
                    state_delta={"temp:req_state": state2},
                ):
                    reject_events.append(ev)

                assert state2.mcp_execute_calls == 0
                reject_text = "\n".join(
                    p.text
                    for ev in reject_events
                    if ev.content and ev.content.parts
                    for p in ev.content.parts
                    if p.text
                )
                assert "REJECTED" in reject_text
            finally:
                poc_mcp_context_headers.reset(tok2)
        finally:
            await toolset.close()
