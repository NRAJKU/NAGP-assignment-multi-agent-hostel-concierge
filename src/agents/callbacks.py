"""ADK before/after model and tool callbacks enforcing budgets, allow-lists, and HITL approvals."""

from __future__ import annotations

import json
from typing import Any

from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types

from src.app.approval_manager import ApprovalError, ApprovalManager
from src.app.audit import AuditLogger
from src.app.context import RequestState, active_request_state
from src.app.guards import BudgetExceededError, GuardSecurityError, ToolAuthorizationGuard
from src.mcp_server.security import SpecialistName


def _require_request_state() -> RequestState:
    state = active_request_state.get()
    if state is None:
        raise RuntimeError("No active RequestState bound for agent execution.")
    return state


def _trim_contents_window(contents: list[types.Content], max_turns: int) -> list[types.Content]:
    max_entries = max_turns * 2
    if len(contents) <= max_entries:
        return contents
    trimmed = contents[-max_entries:]
    # Start on a user text turn rather than mid-function-response so role alternation stays valid.
    for idx, content in enumerate(trimmed):
        if content.role == "user" and not any(
            getattr(part, "function_response", None) is not None for part in (content.parts or [])
        ):
            return trimmed[idx:]
    return trimmed


def _extract_mcp_status_fields(tool_response: Any) -> tuple[str | None, str | None]:
    if isinstance(tool_response, dict):
        content = tool_response.get("content")
        if isinstance(content, list) and content:
            first = content[0]
            text = first.get("text") if isinstance(first, dict) else getattr(first, "text", None)
            if isinstance(text, str):
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, dict):
                        return parsed.get("status"), parsed.get("error_code")
                except json.JSONDecodeError:
                    pass
        return tool_response.get("status"), tool_response.get("error_code")
    return None, None


def build_orchestrator_before_model_callback(*, max_history_turns: int):
    """Creates before_model_callback enforcing orchestrator model budget and pause short-circuit."""

    async def _before_model(
        _callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> LlmResponse | None:
        req_state = _require_request_state()
        if req_state.paused_action is not None:
            message = req_state.paused_message or req_state.paused_action.proposal_summary
            return LlmResponse(
                content=types.Content(role="model", parts=[types.Part.from_text(text=message)])
            )

        if llm_request.contents:
            llm_request.contents = _trim_contents_window(list(llm_request.contents), max_history_turns)

        try:
            await req_state.budget_tracker.consume_model_call("orchestrator")
        except BudgetExceededError as exc:
            req_state.terminal_error = exc
            raise
        return None

    return _before_model


def build_orchestrator_before_tool_callback(
    *,
    audit_logger: AuditLogger,
    tool_guard: ToolAuthorizationGuard,
):
    """Creates before_tool_callback enforcing delegation allow-lists and specialist call budgets."""

    async def _before_tool(
        tool: BaseTool,
        args: dict[str, Any],
        _tool_context: ToolContext,
    ) -> dict[str, Any] | None:
        req_state = _require_request_state()
        ctx = req_state.trusted_context
        if req_state.paused_action is not None:
            return {
                "status": "PENDING_APPROVAL",
                "action_id": req_state.paused_action.action_id,
                "proposal_summary": req_state.paused_action.proposal_summary,
            }

        try:
            await tool_guard.validate_call(
                agent_name="orchestrator",
                tool_name=tool.name,
                arguments=args,
                context=ctx,
            )
            await req_state.budget_tracker.consume_tool_call("orchestrator", tool.name)
        except (BudgetExceededError, GuardSecurityError) as exc:
            req_state.terminal_error = exc
            raise

        await audit_logger.emit(
            "SPECIALIST_DELEGATED",
            context=ctx,
            details={"specialist": tool.name},
        )
        return None

    return _before_tool


def build_orchestrator_after_tool_callback():
    """Creates after_tool_callback surfacing paused approval metadata cleanly to the parent turn."""

    async def _after_tool(
        _tool: BaseTool,
        _args: dict[str, Any],
        _tool_context: ToolContext,
        _tool_response: dict[str, Any],
    ) -> dict[str, Any] | None:
        req_state = _require_request_state()
        if req_state.paused_action is not None:
            pa = req_state.paused_action
            return {
                "status": "PENDING_APPROVAL",
                "action_id": pa.action_id,
                "proposal_summary": pa.proposal_summary,
                "proposal": pa.proposal_details,
                "message": req_state.paused_message or pa.proposal_summary,
            }
        return None

    return _after_tool


def build_specialist_before_model_callback(*, specialist_name: SpecialistName):
    """Creates before_model_callback enforcing per-specialist model budget and pause short-circuit."""

    async def _before_model(
        _callback_context: CallbackContext,
        _llm_request: LlmRequest,
    ) -> LlmResponse | None:
        req_state = _require_request_state()
        if req_state.paused_action is not None:
            message = req_state.paused_message or req_state.paused_action.proposal_summary
            return LlmResponse(
                content=types.Content(role="model", parts=[types.Part.from_text(text=message)])
            )
        try:
            await req_state.budget_tracker.consume_model_call(specialist_name)
        except BudgetExceededError as exc:
            req_state.terminal_error = exc
            raise
        return None

    return _before_model


def build_specialist_before_tool_callback(
    *,
    specialist_name: SpecialistName,
    approval_manager: ApprovalManager,
    audit_logger: AuditLogger,
    tool_guard: ToolAuthorizationGuard,
):
    """Creates before_tool_callback enforcing allow-lists, budgets, trusted headers, and HITL gating."""

    async def _before_tool(
        tool: BaseTool,
        args: dict[str, Any],
        tool_context: ToolContext,
    ) -> dict[str, Any] | None:
        req_state = _require_request_state()
        ctx = req_state.trusted_context
        if req_state.paused_action is not None:
            return {
                "status": "PENDING_APPROVAL",
                "action_id": req_state.paused_action.action_id,
                "proposal_summary": req_state.paused_action.proposal_summary,
            }

        try:
            await tool_guard.validate_call(
                agent_name=specialist_name,
                tool_name=tool.name,
                arguments=args,
                context=ctx,
            )
        except GuardSecurityError as exc:
            req_state.terminal_error = exc
            raise

        if tool.name in approval_manager._settings.approval_gated_tools:
            async with req_state.proposal_lock:
                if req_state.paused_action is not None:
                    pa = req_state.paused_action
                    return {
                        "status": "error",
                        "error_code": "PENDING_APPROVAL_ALREADY_ACTIVE",
                        "active_action_id": pa.action_id,
                        "message": (
                            f"Action {pa.action_id} is already awaiting guest approval for this request. "
                            "At most one pending approval proposal may be created per turn."
                        ),
                    }
                try:
                    outcome = await approval_manager.propose_action(
                        tool_name=tool.name,
                        tool_arguments=dict(args),
                        trusted_context=ctx,
                        budget_tracker=req_state.budget_tracker,
                        invocation_id=tool_context.invocation_id,
                    )
                except (BudgetExceededError, GuardSecurityError) as exc:
                    req_state.terminal_error = exc
                    raise
                except (ApprovalError, KeyError, TypeError, ValueError) as exc:
                    error_code = (
                        exc.error_code if isinstance(exc, ApprovalError) else "INVALID_TOOL_ARGUMENTS"
                    )
                    msg = exc.message if isinstance(exc, ApprovalError) else f"Invalid tool arguments: {exc}"
                    return {"status": "error", "error_code": error_code, "message": msg}

                if outcome.status == "awaiting_approval" and outcome.pending_action is not None:
                    req_state.paused_action = outcome.pending_action
                    req_state.paused_message = outcome.message
                    return {
                        "status": "PENDING_APPROVAL",
                        "action_id": outcome.pending_action.action_id,
                        "proposal_summary": outcome.pending_action.proposal_summary,
                        "proposal": outcome.proposal or {},
                    }
                return {
                    "status": "error",
                    "error_code": outcome.error_code or "VALIDATION_FAILED",
                    "message": outcome.message,
                }

        try:
            await req_state.budget_tracker.consume_tool_call(specialist_name, tool.name)
        except BudgetExceededError as exc:
            req_state.terminal_error = exc
            raise

        await audit_logger.emit(
            "MCP_TOOL_CALLED",
            context=ctx,
            details={
                "agent_name": specialist_name,
                "tool_name": tool.name,
                "execution_phase": "read",
            },
        )
        return None

    return _before_tool


def build_specialist_after_tool_callback(
    *,
    specialist_name: SpecialistName,
    audit_logger: AuditLogger,
):
    """Emits MCP_TOOL_RESULT audit events after non-gated MCP tool execution."""

    async def _after_tool(
        tool: BaseTool,
        _args: dict[str, Any],
        _tool_context: ToolContext,
        tool_response: dict[str, Any],
    ) -> dict[str, Any] | None:
        req_state = _require_request_state()
        if req_state.paused_action is not None:
            return None
        status, error_code = _extract_mcp_status_fields(tool_response)
        await audit_logger.emit(
            "MCP_TOOL_RESULT",
            context=req_state.trusted_context,
            details={
                "agent_name": specialist_name,
                "tool_name": tool.name,
                "execution_phase": "read",
                "status": status,
                "error_code": error_code,
            },
        )
        return None

    return _after_tool
