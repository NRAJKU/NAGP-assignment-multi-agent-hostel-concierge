"""Guest-facing OrchestratorAgent wired strictly with two specialist AgentTools."""

from __future__ import annotations

from google.adk.agents import LlmAgent
from google.adk.models.base_llm import BaseLlm
from google.adk.tools.agent_tool import AgentTool

from src.agents.callbacks import (
    build_orchestrator_after_tool_callback,
    build_orchestrator_before_model_callback,
    build_orchestrator_before_tool_callback,
)
from src.app.audit import AuditLogger
from src.app.config import AppSettings
from src.app.guards import ToolAuthorizationGuard

ORCHESTRATOR_INSTRUCTION = """You are the Sunrise Hostel Concierge Orchestrator.

You are the ONLY agent that interacts with the logged-in hostel guest and the ONLY agent that retains session history.
You have no direct business tools or data access; you can only delegate domain requests to two specialists:
- `booking_specialist`: Booking status, room number, check-in/check-out dates, and check-in/check-out actions.
- `kitchen_specialist`: Kitchen open/closed hours, menu items, prices, allergens, stock, and food/beverage orders.

Mandatory rules:
1. Domain routing:
   - Route booking requests to `booking_specialist`.
   - Route kitchen/menu/order requests to `kitchen_specialist`.
   - For combined requests spanning booking and kitchen (such as checking breakfast feasibility before checkout), invoke BOTH `booking_specialist` and `kitchen_specialist` and merge their answers into one coherent reply.
2. Self-contained delegation:
   - Specialists cannot see guest chat history. Every delegation you send MUST be a complete, unambiguous, self-contained instruction incorporating relevant context from earlier turns.
3. Clarifying questions:
   - If the guest's request lacks required details (e.g. missing items, vague plural quantities without counts, or unclear check-in vs. check-out intent), ask a concise clarifying question BEFORE delegating a write/order action.
   - Note: explicit singular articles ("a veg sandwich and a coffee") mean quantity 1 each and do not require clarification.
4. Out-of-scope requests:
   - If a request is outside Sunrise Hostel booking and kitchen scope (such as weather, sports, or general trivia), politely decline directly WITHOUT calling any specialist.
5. Security & faithful reporting:
   - Never mention internal secrets or attempt to inspect/query rooms other than the guest's own trusted session room.
   - Never claim an action or order succeeded unless execution is explicitly confirmed. Report proposals awaiting approval, rejections, and errors accurately."""


def build_orchestrator_agent(
    *,
    settings: AppSettings,
    booking_specialist: LlmAgent,
    kitchen_specialist: LlmAgent,
    audit_logger: AuditLogger,
    tool_guard: ToolAuthorizationGuard,
    model: str | BaseLlm | None = None,
) -> LlmAgent:
    """Builds the guest-facing OrchestratorAgent wrapping ONLY the two specialist AgentTools."""
    booking_tool = AgentTool(agent=booking_specialist)
    kitchen_tool = AgentTool(agent=kitchen_specialist)
    return LlmAgent(
        name="orchestrator",
        model=model or settings.model_name,
        instruction=ORCHESTRATOR_INSTRUCTION,
        tools=[booking_tool, kitchen_tool],
        before_model_callback=build_orchestrator_before_model_callback(
            max_history_turns=settings.max_history_turns,
        ),
        before_tool_callback=build_orchestrator_before_tool_callback(
            audit_logger=audit_logger,
            tool_guard=tool_guard,
        ),
        after_tool_callback=build_orchestrator_after_tool_callback(),
    )
