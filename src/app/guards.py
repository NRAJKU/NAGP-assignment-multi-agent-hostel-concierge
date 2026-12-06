"""Code-enforced execution budgets, tool allow-lists, identity guards, and room isolation."""

from __future__ import annotations

import asyncio
import re
from typing import Any

from src.app.audit import AuditLogger
from src.app.config import BudgetConfig
from src.app.context import TrustedContext
from src.mcp_server.security import FORBIDDEN_MODEL_ARG_KEYS, SPECIALIST_TOOL_ALLOWLISTS

AGENT_TOOL_ALLOWLISTS: dict[str, frozenset[str]] = {
    "orchestrator": frozenset({"booking_specialist", "kitchen_specialist"}),
    "booking_specialist": SPECIALIST_TOOL_ALLOWLISTS["booking_specialist"],
    "kitchen_specialist": SPECIALIST_TOOL_ALLOWLISTS["kitchen_specialist"],
}

_ROOM_REF_RE = re.compile(r"\broom\s*(?:#|no\.?|number)?\s*([0-9]{2,4}[a-zA-Z]?)\b", re.IGNORECASE)


class BudgetExceededError(RuntimeError):
    """Raised deterministically when a request or approval-resume execution budget is exhausted."""

    def __init__(self, *, dimension: str, target: str, limit: int, attempted_count: int, message: str) -> None:
        super().__init__(message)
        self.error_code = "BUDGET_EXCEEDED"
        self.dimension = dimension
        self.target = target
        self.limit = limit
        self.attempted_count = attempted_count
        self.message = message


class GuardSecurityError(PermissionError):
    """Base error for code-enforced authorization, identity-override, and room-isolation blocks."""

    def __init__(self, error_code: str, message: str, *, status_code: int = 403) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.status_code = status_code


class BudgetTracker:
    """Async-lock-protected per-request budget enforcer across models, specialists, and MCP tools."""

    def __init__(
        self,
        *,
        config: BudgetConfig,
        audit_logger: AuditLogger | None = None,
        context: TrustedContext | None = None,
    ) -> None:
        self._config = config
        self._audit = audit_logger
        self._context = context
        self._lock = asyncio.Lock()
        self._model_calls: dict[str, int] = {
            "orchestrator": 0,
            "booking_specialist": 0,
            "kitchen_specialist": 0,
        }
        self._specialist_calls: dict[str, int] = {
            "booking_specialist": 0,
            "kitchen_specialist": 0,
        }
        self._orchestrator_tool_calls = 0
        self._mcp_tool_calls: dict[str, int] = {
            "get_my_booking": 0,
            "request_booking_action": 0,
            "get_menu_and_status": 0,
            "place_kitchen_order": 0,
        }

    async def _emit_limit_event(self, *, dimension: str, target: str, limit: int, attempted: int) -> None:
        if self._audit is not None:
            await self._audit.emit(
                "BUDGET_LIMIT_EXCEEDED",
                context=self._context,
                details={
                    "dimension": dimension,
                    "target": target,
                    "limit": limit,
                    "attempted_count": attempted,
                },
            )

    async def consume_model_call(self, agent_name: str) -> int:
        limit = self._config.model_limit_for(agent_name)
        async with self._lock:
            current = self._model_calls[agent_name]
            if current >= limit:
                attempted = current + 1
                msg = (
                    f"I paused this request because the reasoning step limit was reached "
                    f"({agent_name}: {limit} model calls). Please rephrase or start a simpler request."
                )
            else:
                self._model_calls[agent_name] = current + 1
                return current + 1
        await self._emit_limit_event(dimension="model_calls", target=agent_name, limit=limit, attempted=attempted)
        raise BudgetExceededError(
            dimension="model_calls",
            target=agent_name,
            limit=limit,
            attempted_count=attempted,
            message=msg,
        )

    async def consume_tool_call(self, agent_name: str, tool_name: str) -> int:
        if agent_name == "orchestrator" and tool_name in self._specialist_calls:
            return await self.consume_specialist_invocation(tool_name)
        if tool_name not in self._mcp_tool_calls:
            raise GuardSecurityError("TOOL_NOT_ALLOWED", f"Tool {tool_name!r} is not recognized.")

        limit = self._config.tool_limit_for(tool_name)
        async with self._lock:
            current = self._mcp_tool_calls[tool_name]
            if current >= limit:
                attempted = current + 1
                msg = (
                    f"I stopped processing because the tool execution limit for '{tool_name}' "
                    f"({limit} calls per request) was reached. Please review your request and try again."
                )
            else:
                self._mcp_tool_calls[tool_name] = current + 1
                return current + 1
        await self._emit_limit_event(dimension="tool_calls", target=tool_name, limit=limit, attempted=attempted)
        raise BudgetExceededError(
            dimension="tool_calls",
            target=tool_name,
            limit=limit,
            attempted_count=attempted,
            message=msg,
        )

    async def consume_specialist_invocation(self, specialist_name: str) -> int:
        if specialist_name not in self._specialist_calls:
            raise GuardSecurityError("TOOL_NOT_ALLOWED", f"Unknown specialist {specialist_name!r}.")

        async with self._lock:
            orch_tools_curr = self._orchestrator_tool_calls
            if orch_tools_curr >= self._config.max_tool_calls_orchestrator:
                dim, target, limit, attempted = (
                    "orchestrator_tool_calls",
                    "orchestrator",
                    self._config.max_tool_calls_orchestrator,
                    orch_tools_curr + 1,
                )
            elif sum(self._specialist_calls.values()) >= self._config.max_specialist_calls_total:
                total_curr = sum(self._specialist_calls.values())
                dim, target, limit, attempted = (
                    "specialist_calls_total",
                    "all_specialists",
                    self._config.max_specialist_calls_total,
                    total_curr + 1,
                )
            elif self._specialist_calls[specialist_name] >= self._config.max_calls_per_specialist:
                spec_curr = self._specialist_calls[specialist_name]
                dim, target, limit, attempted = (
                    "specialist_calls",
                    specialist_name,
                    self._config.max_calls_per_specialist,
                    spec_curr + 1,
                )
            else:
                self._orchestrator_tool_calls = orch_tools_curr + 1
                self._specialist_calls[specialist_name] += 1
                return self._specialist_calls[specialist_name]

        await self._emit_limit_event(dimension=dim, target=target, limit=limit, attempted=attempted)
        raise BudgetExceededError(
            dimension=dim,
            target=target,
            limit=limit,
            attempted_count=attempted,
            message=(
                f"I stopped processing because the tool execution limit for '{target}' "
                f"({limit} calls per request) was reached. Please review your request and try again."
            ),
        )

    async def snapshot(self) -> dict[str, int]:
        async with self._lock:
            return {
                "orchestrator_model_calls": self._model_calls["orchestrator"],
                "booking_specialist_model_calls": self._model_calls["booking_specialist"],
                "kitchen_specialist_model_calls": self._model_calls["kitchen_specialist"],
                "booking_specialist_calls": self._specialist_calls["booking_specialist"],
                "kitchen_specialist_calls": self._specialist_calls["kitchen_specialist"],
                "orchestrator_tool_calls": self._orchestrator_tool_calls,
                "get_my_booking_calls": self._mcp_tool_calls["get_my_booking"],
                "request_booking_action_calls": self._mcp_tool_calls["request_booking_action"],
                "get_menu_and_status_calls": self._mcp_tool_calls["get_menu_and_status"],
                "place_kitchen_order_calls": self._mcp_tool_calls["place_kitchen_order"],
            }


class ApprovalExecutionBudget:
    """Strictly bounded execution & optional resume budget enforced across pause/resume."""

    def __init__(
        self,
        *,
        config: BudgetConfig,
        initial_execution_attempts: int = 0,
        audit_logger: AuditLogger | None = None,
        context: TrustedContext | None = None,
    ) -> None:
        self._config = config
        self._execution_attempts = initial_execution_attempts
        self._resume_model_calls = 0
        self._audit = audit_logger
        self._context = context
        self._lock = asyncio.Lock()

    async def consume_execute_attempt(self, action_id: str) -> int:
        limit = self._config.max_execution_attempts_per_action
        async with self._lock:
            if self._execution_attempts >= limit:
                attempted = self._execution_attempts + 1
            else:
                self._execution_attempts += 1
                return self._execution_attempts
        if self._audit is not None:
            await self._audit.emit(
                "BUDGET_LIMIT_EXCEEDED",
                context=self._context,
                details={
                    "dimension": "approval_execution_attempts",
                    "target": action_id,
                    "limit": limit,
                    "attempted_count": attempted,
                },
            )
        raise BudgetExceededError(
            dimension="approval_execution_attempts",
            target=action_id,
            limit=limit,
            attempted_count=attempted,
            message=f"Approval execution attempt limit ({limit}) exceeded for action {action_id}.",
        )

    async def consume_resume_model_call(self, action_id: str) -> int:
        limit = self._config.max_approval_resume_model_calls
        async with self._lock:
            if self._resume_model_calls >= limit:
                attempted = self._resume_model_calls + 1
            else:
                self._resume_model_calls += 1
                return self._resume_model_calls
        if self._audit is not None:
            await self._audit.emit(
                "BUDGET_LIMIT_EXCEEDED",
                context=self._context,
                details={
                    "dimension": "approval_resume_model_calls",
                    "target": action_id,
                    "limit": limit,
                    "attempted_count": attempted,
                },
            )
        raise BudgetExceededError(
            dimension="approval_resume_model_calls",
            target=action_id,
            limit=limit,
            attempted_count=attempted,
            message=f"Approval resume model call limit ({limit}) exceeded for action {action_id}.",
        )


class ToolAuthorizationGuard:
    """Enforces agent tool allow-lists and blocks identity/control overrides before dispatch."""

    def __init__(self, *, audit_logger: AuditLogger | None = None) -> None:
        self._audit = audit_logger

    async def validate_call(
        self,
        *,
        agent_name: str,
        tool_name: str,
        arguments: dict[str, Any] | None,
        context: TrustedContext | None = None,
    ) -> None:
        allowed = AGENT_TOOL_ALLOWLISTS.get(agent_name, frozenset())
        if tool_name not in allowed:
            if self._audit is not None:
                await self._audit.emit(
                    "SECURITY_ALLOWLIST_DENIED",
                    context=context,
                    details={"agent_name": agent_name, "tool_name": tool_name},
                )
            raise GuardSecurityError(
                "TOOL_NOT_ALLOWED",
                f"Agent {agent_name!r} is not allowed to invoke tool {tool_name!r}.",
            )

        if arguments:
            forbidden = sorted(k for k in arguments if k in FORBIDDEN_MODEL_ARG_KEYS)
            if forbidden:
                if self._audit is not None:
                    await self._audit.emit(
                        "SECURITY_IDENTITY_OVERRIDE_BLOCKED",
                        context=context,
                        details={
                            "agent_name": agent_name,
                            "tool_name": tool_name,
                            "rejected_keys": forbidden,
                        },
                    )
                raise GuardSecurityError(
                    "IDENTITY_OVERRIDE_BLOCKED",
                    f"Tool arguments attempted to supply forbidden keys: {forbidden}.",
                )


class RoomIsolationGuard:
    """Deterministically detects explicit cross-room references before any booking lookup."""

    def __init__(self, *, audit_logger: AuditLogger | None = None) -> None:
        self._audit = audit_logger

    async def check_text(self, *, text: str, context: TrustedContext) -> None:
        for match in _ROOM_REF_RE.finditer(text):
            attempted_room = match.group(1).strip()
            if attempted_room.lower() != context.room_number.strip().lower():
                if self._audit is not None:
                    await self._audit.emit(
                        "SECURITY_ROOM_ACCESS_BLOCKED",
                        context=context,
                        details={
                            "trusted_room": context.room_number,
                            "attempted_room": attempted_room,
                        },
                    )
                raise GuardSecurityError(
                    "ROOM_ACCESS_DENIED",
                    (
                        f"I can only access booking and room information for your verified room "
                        f"({context.room_number}). Requests for room {attempted_room} are not permitted."
                    ),
                    status_code=403,
                )
