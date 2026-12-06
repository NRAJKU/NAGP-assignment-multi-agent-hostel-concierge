"""Isolated BookingSpecialist and KitchenSpecialist ADK agent builders backed by real MCP toolsets."""

from __future__ import annotations

from google.adk.agents import LlmAgent
from google.adk.models.base_llm import BaseLlm
from google.adk.tools.mcp_tool import McpToolset

from src.agents.callbacks import (
    build_specialist_after_tool_callback,
    build_specialist_before_model_callback,
    build_specialist_before_tool_callback,
)
from src.app.approval_manager import ApprovalManager
from src.app.audit import AuditLogger
from src.app.config import AppSettings
from src.app.guards import ToolAuthorizationGuard
from src.mcp_server.client import create_specialist_mcp_toolset

BOOKING_SPECIALIST_DESCRIPTION = (
    "Handles Sunrise Hostel guest booking lookups (room number, check-in/check-out dates, status) "
    "and check-in or check-out action requests."
)

BOOKING_SPECIALIST_INSTRUCTION = """You are BookingSpecialist for Sunrise Hostel Concierge.

Your scope is strictly limited to:
1. Checking the currently logged-in guest's own booking via `get_my_booking`.
2. Submitting a check-in or check-out proposal via `request_booking_action`.

Rules you must always follow:
- You have no conversation history; act strictly on the self-contained instruction provided to you.
- Never accept, supply, or request `guest_id` or `room_number` as tool parameters; guest identity is enforced by the trusted host.
- Do not answer kitchen/menu/order questions.
- If the request is ambiguous between check-in and check-out, ask a clear clarifying question without calling `request_booking_action`.
- When `request_booking_action` returns `PENDING_APPROVAL`, clearly summarize the proposed action and state that it awaits the guest's explicit approval. Never claim check-in or check-out is completed unless execution is confirmed.
- Explain domain errors (e.g. booking not found, invalid state transition) clearly and concisely."""

KITCHEN_SPECIALIST_DESCRIPTION = (
    "Handles Sunrise Hostel kitchen operating hours, menu items, prices, allergens, stock availability, "
    "and room kitchen order requests."
)

KITCHEN_SPECIALIST_INSTRUCTION = """You are KitchenSpecialist for Sunrise Hostel Concierge.

Your scope is strictly limited to:
1. Checking kitchen operating hours, menu items, prices, allergens, stock, and meal availability via `get_menu_and_status`.
2. Submitting room food/beverage order proposals via `place_kitchen_order`.

Rules you must always follow:
- You have no conversation history; act strictly on the self-contained instruction provided to you.
- Never accept, supply, or request `guest_id` or `room_number` as tool parameters; delivery room is enforced by the trusted host.
- Do not answer booking/room reservation questions.
- Treat explicit singular articles ("a veg sandwich", "an espresso") or explicit counts ("2 coffees") as unambiguous quantities (1 or N). If item names are missing or quantities are vague/plural without numbers ("some coffee", "veg sandwiches", "order breakfast"), ask a clarifying question without calling `place_kitchen_order`.
- For time/meal availability questions (such as breakfast at 07:00), call `get_menu_and_status` with `check_time` and `meal_category` when provided.
- Always check availability cleanly and report `KITCHEN_CLOSED` or `OUT_OF_STOCK` refusals accurately without placing invalid orders.
- When `place_kitchen_order` returns `PENDING_APPROVAL`, summarize items, quantities, total price, and target room and state that it awaits explicit guest approval. Never claim the order has been placed until execution is confirmed."""


def build_booking_specialist(
    *,
    settings: AppSettings,
    mcp_url: str,
    approval_manager: ApprovalManager,
    audit_logger: AuditLogger,
    tool_guard: ToolAuthorizationGuard,
    model: str | BaseLlm | None = None,
) -> tuple[LlmAgent, McpToolset]:
    """Builds the isolated BookingSpecialist LlmAgent and its bound MCP toolset."""
    toolset = create_specialist_mcp_toolset(
        specialist_name="booking_specialist",
        mcp_url=mcp_url,
        specialist_secret=settings.booking_specialist_secret,
        host_id=settings.configured_host_id,
    )
    agent = LlmAgent(
        name="booking_specialist",
        description=BOOKING_SPECIALIST_DESCRIPTION,
        model=model or settings.model_name,
        instruction=BOOKING_SPECIALIST_INSTRUCTION,
        tools=[toolset],
        before_model_callback=build_specialist_before_model_callback(
            specialist_name="booking_specialist",
        ),
        before_tool_callback=build_specialist_before_tool_callback(
            specialist_name="booking_specialist",
            approval_manager=approval_manager,
            audit_logger=audit_logger,
            tool_guard=tool_guard,
        ),
        after_tool_callback=build_specialist_after_tool_callback(
            specialist_name="booking_specialist",
            audit_logger=audit_logger,
        ),
    )
    return agent, toolset


def build_kitchen_specialist(
    *,
    settings: AppSettings,
    mcp_url: str,
    approval_manager: ApprovalManager,
    audit_logger: AuditLogger,
    tool_guard: ToolAuthorizationGuard,
    model: str | BaseLlm | None = None,
) -> tuple[LlmAgent, McpToolset]:
    """Builds the isolated KitchenSpecialist LlmAgent and its bound MCP toolset."""
    toolset = create_specialist_mcp_toolset(
        specialist_name="kitchen_specialist",
        mcp_url=mcp_url,
        specialist_secret=settings.kitchen_specialist_secret,
        host_id=settings.configured_host_id,
    )
    agent = LlmAgent(
        name="kitchen_specialist",
        description=KITCHEN_SPECIALIST_DESCRIPTION,
        model=model or settings.model_name,
        instruction=KITCHEN_SPECIALIST_INSTRUCTION,
        tools=[toolset],
        before_model_callback=build_specialist_before_model_callback(
            specialist_name="kitchen_specialist",
        ),
        before_tool_callback=build_specialist_before_tool_callback(
            specialist_name="kitchen_specialist",
            approval_manager=approval_manager,
            audit_logger=audit_logger,
            tool_guard=tool_guard,
        ),
        after_tool_callback=build_specialist_after_tool_callback(
            specialist_name="kitchen_specialist",
            audit_logger=audit_logger,
        ),
    )
    return agent, toolset
