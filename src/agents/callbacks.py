"""ADK before/after model and tool callbacks enforcing budgets, allow-lists, and HITL approvals."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
import json
from typing import Any
from zoneinfo import ZoneInfo

from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types

from src.app.approval_manager import (
    TERMINAL_DOMAIN_ERROR_CODES,
    TOOL_OWNER_SPECIALIST,
    ApprovalError,
    ApprovalManager,
    canonicalize_gated_tool_arguments,
    sanitize_validation_diagnostic,
)
from src.app.audit import AuditLogger
from src.app.config import APPROVAL_GATED_TOOLS_DEFAULT
from src.app.context import RequestState, active_request_state
from src.app.guards import BudgetExceededError, GuardSecurityError, ToolAuthorizationGuard
from src.domain.models import compute_payload_hash
from src.mcp_server.security import SPECIALIST_TOOL_ALLOWLISTS, SpecialistName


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


def resolve_hotel_now(
    clock: Callable[[], datetime] | None,
    *,
    timezone_name: str = "Asia/Kolkata",
) -> datetime:
    """Resolves the current or injected clock datetime strictly into the hotel timezone."""
    tz = ZoneInfo(timezone_name)
    raw = clock() if clock is not None else datetime.now(tz)
    if raw.tzinfo is None:
        return raw.replace(tzinfo=tz)
    return raw.astimezone(tz)


def format_hotel_date_context(
    clock: Callable[[], datetime] | None,
    *,
    timezone_name: str = "Asia/Kolkata",
) -> str:
    """Formats deterministic current date/time and today/tomorrow ISO mapping for prompts."""
    now_dt = resolve_hotel_now(clock, timezone_name=timezone_name)
    today = now_dt.date()
    tomorrow = today + timedelta(days=1)
    return (
        f"Current hotel local date/time ({timezone_name}): "
        f"{today.isoformat()} {now_dt.strftime('%H:%M')}. "
        f"Relative date mapping: today={today.isoformat()}, tomorrow={tomorrow.isoformat()}."
    )


def _inject_hotel_date_instruction(
    llm_request: LlmRequest,
    *,
    clock: Callable[[], datetime] | None,
    timezone_name: str,
) -> None:
    marker = f"Current hotel local date/time ({timezone_name}):"
    existing_sys = str(getattr(llm_request.config, "system_instruction", None) or "")
    if marker not in existing_sys:
        llm_request.append_instructions(
            [format_hotel_date_context(clock, timezone_name=timezone_name)]
        )


def _is_clean_read_tool_text(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            if parsed.get("error_code") or parsed.get("status") in {
                "error",
                "PENDING_APPROVAL",
                "PENDING_APPROVAL_ALREADY_ACTIVE",
            }:
                return False
    except json.JSONDecodeError:
        pass
    return True


def build_orchestrator_before_model_callback(
    *,
    max_history_turns: int,
    clock: Callable[[], datetime] | None = None,
    timezone_name: str = "Asia/Kolkata",
):
    """Creates before_model_callback enforcing orchestrator model budget, date context, and pause short-circuit."""

    async def _before_model(
        _callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> LlmResponse | None:
        req_state = _require_request_state()
        if req_state.paused_action is not None:
            if req_state.parallel_read_outputs and not req_state.paused_synthesis_done:
                req_state.paused_synthesis_done = True
                _inject_hotel_date_instruction(
                    llm_request,
                    clock=clock,
                    timezone_name=timezone_name,
                )
                if llm_request.contents:
                    llm_request.contents = _trim_contents_window(
                        list(llm_request.contents), max_history_turns
                    )
                if llm_request.config is None:
                    llm_request.config = types.GenerateContentConfig()
                llm_request.config.tool_config = types.ToolConfig(
                    function_calling_config=types.FunctionCallingConfig(
                        mode=types.FunctionCallingConfigMode.NONE
                    )
                )
                llm_request.append_instructions([
                    (
                        f"Approval-gated action {req_state.paused_action.action_id} is now PENDING_APPROVAL "
                        "and requires explicit guest approval before execution. "
                        "Provide ONE unified final answer that clearly includes BOTH: "
                        "(1) the verified read-only kitchen/breakfast result, AND "
                        f"(2) the pending approval details including action ID {req_state.paused_action.action_id}. "
                        "Do not claim the pending action has executed, and do not call any tools."
                    )
                ])
                try:
                    await req_state.budget_tracker.consume_model_call("orchestrator")
                except BudgetExceededError as exc:
                    req_state.terminal_error = exc
                    raise
                return None

            message = req_state.paused_message or req_state.paused_action.proposal_summary
            return LlmResponse(
                content=types.Content(role="model", parts=[types.Part.from_text(text=message)])
            )

        _inject_hotel_date_instruction(
            llm_request,
            clock=clock,
            timezone_name=timezone_name,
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
    """Creates before_tool_callback enforcing allow-lists, refusal loop blocks, and specialist call budgets."""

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
        except GuardSecurityError as exc:
            req_state.terminal_error = exc
            raise

        for (refusal_agent, refusal_tool), refusal in req_state.terminal_tool_refusals.items():
            if refusal_agent == tool.name:
                req_state.duplicate_retries_blocked += 1
                await audit_logger.emit(
                    "DUPLICATE_VALIDATION_BLOCKED",
                    context=ctx,
                    details={
                        "agent_name": "orchestrator",
                        "specialist": tool.name,
                        "tool_name": refusal_tool,
                        "original_error_code": refusal["error_code"],
                        "error_reason": refusal.get("error_reason"),
                        "reason": "terminal_domain_refusal_cross_delegation",
                    },
                )
                return {
                    "status": "error",
                    "error_code": refusal["error_code"],
                    "message": (
                        f"{refusal['message']} Do not delegate again; "
                        "report this refusal directly to the guest."
                    ),
                }

        try:
            await req_state.budget_tracker.consume_tool_call("orchestrator", tool.name)
        except BudgetExceededError as exc:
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
    """Preserves valid read-only parallel specialist outputs while surfacing paused proposal metadata."""

    async def _after_tool(
        tool: BaseTool,
        _args: dict[str, Any],
        _tool_context: ToolContext,
        tool_response: dict[str, Any],
    ) -> dict[str, Any] | None:
        req_state = _require_request_state()
        if (
            req_state.paused_action is not None
            and req_state.paused_specialist is not None
            and tool.name == req_state.paused_specialist
        ):
            pa = req_state.paused_action
            return {
                "status": "PENDING_APPROVAL",
                "action_id": pa.action_id,
                "proposal_summary": pa.proposal_summary,
                "proposal": pa.proposal_details,
                "message": req_state.paused_message or pa.proposal_summary,
            }

        if (
            tool.name in SPECIALIST_TOOL_ALLOWLISTS
            and tool.name != req_state.paused_specialist
            and tool.name not in req_state.specialist_gated_attempted
            and tool.name not in req_state.specialist_errors_seen
        ):
            allowed_read = SPECIALIST_TOOL_ALLOWLISTS[tool.name] - APPROVAL_GATED_TOOLS_DEFAULT
            ok_tools = req_state.specialist_read_tools_ok.get(tool.name, set())
            if ok_tools and ok_tools.issubset(allowed_read):
                raw_text: str | None = None
                if isinstance(tool_response, str):
                    raw_text = tool_response
                elif isinstance(tool_response, dict) and (
                    "action_id" not in tool_response
                    and "error_code" not in tool_response
                    and tool_response.get("status") not in {"error", "PENDING_APPROVAL"}
                ):
                    cand = tool_response.get("result")
                    if isinstance(cand, str):
                        raw_text = cand
                if raw_text is not None and _is_clean_read_tool_text(raw_text):
                    req_state.parallel_read_outputs[tool.name] = raw_text.strip()

        if req_state.paused_action is not None and req_state.paused_specialist is None:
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


def build_specialist_before_model_callback(
    *,
    specialist_name: SpecialistName,
    clock: Callable[[], datetime] | None = None,
    timezone_name: str = "Asia/Kolkata",
):
    """Creates before_model_callback enforcing per-specialist model budget, date context, and pause short-circuit."""

    async def _before_model(
        _callback_context: CallbackContext,
        llm_request: LlmRequest,
    ) -> LlmResponse | None:
        req_state = _require_request_state()
        if req_state.paused_action is not None and (
            specialist_name == req_state.paused_specialist
            or specialist_name in req_state.specialist_gated_attempted
        ):
            message = req_state.paused_message or req_state.paused_action.proposal_summary
            return LlmResponse(
                content=types.Content(role="model", parts=[types.Part.from_text(text=message)])
            )

        _inject_hotel_date_instruction(
            llm_request,
            clock=clock,
            timezone_name=timezone_name,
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
        if req_state.paused_action is not None and (
            specialist_name == req_state.paused_specialist
            or specialist_name in req_state.specialist_gated_attempted
        ):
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
            req_state.specialist_errors_seen.add(specialist_name)
            req_state.terminal_error = exc
            raise

        if tool.name in approval_manager._settings.approval_gated_tools:
            async with req_state.proposal_lock:
                req_state.specialist_gated_attempted.add(specialist_name)
                if req_state.paused_action is not None:
                    pa = req_state.paused_action
                    req_state.specialist_errors_seen.add(specialist_name)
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
                    canonical_args = canonicalize_gated_tool_arguments(tool.name, dict(args))
                    payload_hash = compute_payload_hash(canonical_args)
                except (KeyError, TypeError, ValueError) as exc:
                    req_state.specialist_errors_seen.add(specialist_name)
                    return {
                        "status": "error",
                        "error_code": "INVALID_TOOL_ARGUMENTS",
                        "message": f"Invalid tool arguments: {exc}",
                    }

                owner_key = (TOOL_OWNER_SPECIALIST.get(tool.name, specialist_name), tool.name)
                prior_terminal = req_state.terminal_tool_refusals.get(owner_key)
                if prior_terminal is not None:
                    req_state.specialist_errors_seen.add(specialist_name)
                    req_state.duplicate_retries_blocked += 1
                    await audit_logger.emit(
                        "DUPLICATE_VALIDATION_BLOCKED",
                        context=ctx,
                        details={
                            "agent_name": specialist_name,
                            "tool_name": tool.name,
                            "payload_hash": payload_hash,
                            "original_error_code": prior_terminal["error_code"],
                            "error_reason": prior_terminal.get("error_reason"),
                            "reason": "terminal_domain_refusal",
                        },
                    )
                    return {
                        "status": "error",
                        "error_code": prior_terminal["error_code"],
                        "message": (
                            f"{prior_terminal['message']} "
                            "Do not retry; explain this domain refusal directly to the guest."
                        ),
                    }

                dedup_key = (owner_key[0], tool.name, payload_hash)
                prior_failure = req_state.failed_validation_outcomes.get(dedup_key)
                if prior_failure is not None:
                    req_state.specialist_errors_seen.add(specialist_name)
                    req_state.duplicate_retries_blocked += 1
                    await audit_logger.emit(
                        "DUPLICATE_VALIDATION_BLOCKED",
                        context=ctx,
                        details={
                            "agent_name": specialist_name,
                            "tool_name": tool.name,
                            "payload_hash": payload_hash,
                            "original_error_code": prior_failure["error_code"],
                            "error_reason": prior_failure.get("error_reason"),
                            "reason": "identical_invalid_payload",
                        },
                    )
                    return {
                        "status": "error",
                        "error_code": "DUPLICATE_INVALID_CALL",
                        "original_error_code": prior_failure["error_code"],
                        "message": (
                            f"Identical parameters already failed validation "
                            f"({prior_failure['error_code']}: {prior_failure['message']}). "
                            "Correct the invalid parameter or explain the error directly to the guest without retrying."
                        ),
                    }

                req_state.validation_attempts += 1
                try:
                    outcome = await approval_manager.propose_action(
                        tool_name=tool.name,
                        tool_arguments=dict(args),
                        trusted_context=ctx,
                        budget_tracker=req_state.budget_tracker,
                        invocation_id=tool_context.invocation_id,
                    )
                except (BudgetExceededError, GuardSecurityError) as exc:
                    req_state.specialist_errors_seen.add(specialist_name)
                    req_state.terminal_error = exc
                    raise
                except (ApprovalError, KeyError, TypeError, ValueError) as exc:
                    req_state.specialist_errors_seen.add(specialist_name)
                    req_state.validation_failures += 1
                    error_code = (
                        exc.error_code if isinstance(exc, ApprovalError) else "INVALID_TOOL_ARGUMENTS"
                    )
                    msg = exc.message if isinstance(exc, ApprovalError) else f"Invalid tool arguments: {exc}"
                    return {"status": "error", "error_code": error_code, "message": msg}

                if outcome.status == "awaiting_approval" and outcome.pending_action is not None:
                    req_state.proposals_created += 1
                    req_state.paused_specialist = specialist_name
                    req_state.paused_action = outcome.pending_action
                    req_state.paused_message = outcome.message
                    return {
                        "status": "PENDING_APPROVAL",
                        "action_id": outcome.pending_action.action_id,
                        "proposal_summary": outcome.pending_action.proposal_summary,
                        "proposal": outcome.proposal or {},
                    }

                req_state.specialist_errors_seen.add(specialist_name)
                req_state.validation_failures += 1
                err_code = outcome.error_code or "VALIDATION_FAILED"
                err_reason = sanitize_validation_diagnostic(err_code, outcome.message) or ""
                failure_entry = {
                    "error_code": err_code,
                    "message": outcome.message,
                    "error_reason": err_reason,
                }
                req_state.failed_validation_outcomes[dedup_key] = failure_entry
                if err_code in TERMINAL_DOMAIN_ERROR_CODES:
                    req_state.terminal_tool_refusals[owner_key] = failure_entry
                return {
                    "status": "error",
                    "error_code": err_code,
                    "message": outcome.message,
                }

        try:
            await req_state.budget_tracker.consume_tool_call(specialist_name, tool.name)
        except BudgetExceededError as exc:
            req_state.specialist_errors_seen.add(specialist_name)
            req_state.terminal_error = exc
            raise

        call_details: dict[str, Any] = {
            "agent_name": specialist_name,
            "tool_name": tool.name,
            "execution_phase": "read",
        }
        if tool.name == "get_menu_and_status":
            if args.get("check_time") is not None:
                call_details["check_time"] = str(args["check_time"])[:16]
            if args.get("meal_category") is not None:
                call_details["meal_category"] = str(args["meal_category"])[:32]

        await audit_logger.emit(
            "MCP_TOOL_CALLED",
            context=ctx,
            details=call_details,
        )
        return None

    return _before_tool


def build_specialist_after_tool_callback(
    *,
    specialist_name: SpecialistName,
    audit_logger: AuditLogger,
    approval_gated_tools: frozenset[str] = APPROVAL_GATED_TOOLS_DEFAULT,
):
    """Emits MCP_TOOL_RESULT audit events strictly for non-gated read MCP tool execution."""

    async def _after_tool(
        tool: BaseTool,
        _args: dict[str, Any],
        _tool_context: ToolContext,
        tool_response: dict[str, Any],
    ) -> dict[str, Any] | None:
        req_state = _require_request_state()
        if tool.name in approval_gated_tools or (
            req_state.paused_action is not None and specialist_name == req_state.paused_specialist
        ):
            return None
        status, error_code = _extract_mcp_status_fields(tool_response)
        allowed_read = SPECIALIST_TOOL_ALLOWLISTS.get(specialist_name, frozenset()) - approval_gated_tools
        if tool.name in allowed_read and status == "ok" and error_code is None:
            req_state.specialist_read_tools_ok.setdefault(specialist_name, set()).add(tool.name)
        else:
            req_state.specialist_errors_seen.add(specialist_name)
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
