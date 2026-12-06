"""Deterministic Phase 4 unit tests for BudgetTracker, guards, audit logging, and TrustedContext."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from src.app.audit import AuditLogger
from src.app.config import BudgetConfig
from src.app.context import (
    TrustedContext,
    active_trusted_context,
    bind_trusted_context,
)
from src.app.guards import (
    ApprovalExecutionBudget,
    BudgetExceededError,
    BudgetTracker,
    GuardSecurityError,
    RoomIsolationGuard,
    ToolAuthorizationGuard,
)


def _ctx(guest_id: str = "G003", room_number: str = "305", session_id: str = "sess_1") -> TrustedContext:
    return TrustedContext(
        guest_id=guest_id,
        room_number=room_number,
        session_id=session_id,
        request_id=f"req_{session_id}",
        correlation_id=f"corr_{session_id}",
    )


@pytest.mark.asyncio
async def test_budget_tracker_enforces_all_model_specialist_and_tool_caps() -> None:
    audit = AuditLogger(log_path=None)
    cfg = BudgetConfig(
        max_model_calls_orchestrator=2,
        max_model_calls_booking=2,
        max_model_calls_kitchen=2,
        max_specialist_calls_total=3,
        max_calls_per_specialist=2,
        max_tool_calls_orchestrator=3,
        max_calls_get_my_booking=2,
        max_calls_request_booking_action=1,
        max_calls_get_menu_and_status=2,
        max_calls_place_kitchen_order=1,
    )
    tracker = BudgetTracker(config=cfg, audit_logger=audit, context=_ctx())

    # Model call limits per agent
    await tracker.consume_model_call("orchestrator")
    await tracker.consume_model_call("orchestrator")
    with pytest.raises(BudgetExceededError) as exc_orch:
        await tracker.consume_model_call("orchestrator")
    assert exc_orch.value.dimension == "model_calls" and exc_orch.value.target == "orchestrator"

    await tracker.consume_model_call("booking_specialist")
    await tracker.consume_model_call("booking_specialist")
    with pytest.raises(BudgetExceededError):
        await tracker.consume_model_call("booking_specialist")

    await tracker.consume_model_call("kitchen_specialist")
    await tracker.consume_model_call("kitchen_specialist")
    with pytest.raises(BudgetExceededError):
        await tracker.consume_model_call("kitchen_specialist")

    # Per-specialist cap (2) and total specialist / orchestrator tool cap (3)
    await tracker.consume_tool_call("orchestrator", "booking_specialist")
    await tracker.consume_tool_call("orchestrator", "booking_specialist")
    with pytest.raises(BudgetExceededError) as exc_spec:
        await tracker.consume_tool_call("orchestrator", "booking_specialist")
    assert exc_spec.value.dimension == "specialist_calls"

    await tracker.consume_tool_call("orchestrator", "kitchen_specialist")  # total now 3/3
    with pytest.raises(BudgetExceededError) as exc_total:
        await tracker.consume_tool_call("orchestrator", "kitchen_specialist")
    assert exc_total.value.dimension in ("orchestrator_tool_calls", "specialist_calls_total")

    # Individual MCP tool caps
    await tracker.consume_tool_call("booking_specialist", "request_booking_action")
    with pytest.raises(BudgetExceededError) as exc_tool:
        await tracker.consume_tool_call("booking_specialist", "request_booking_action")
    assert exc_tool.value.dimension == "tool_calls" and exc_tool.value.target == "request_booking_action"

    await tracker.consume_tool_call("kitchen_specialist", "place_kitchen_order")
    with pytest.raises(BudgetExceededError):
        await tracker.consume_tool_call("kitchen_specialist", "place_kitchen_order")

    snap = await tracker.snapshot()
    assert snap["orchestrator_model_calls"] == 2
    assert snap["booking_specialist_calls"] == 2
    assert snap["kitchen_specialist_calls"] == 1
    assert snap["orchestrator_tool_calls"] == 3
    events = await audit.list_events(event_type="BUDGET_LIMIT_EXCEEDED")
    assert len(events) >= 6


@pytest.mark.asyncio
async def test_budget_tracker_concurrency_and_approval_execution_budget() -> None:
    cfg = BudgetConfig(
        max_calls_get_my_booking=3,
        max_execution_attempts_per_action=1,
        max_approval_resume_model_calls=1,
    )
    tracker = BudgetTracker(config=cfg)
    results = await asyncio.gather(
        *[tracker.consume_tool_call("booking_specialist", "get_my_booking") for _ in range(6)],
        return_exceptions=True,
    )
    ok = [r for r in results if isinstance(r, int)]
    exceeded = [r for r in results if isinstance(r, BudgetExceededError)]
    assert sorted(ok) == [1, 2, 3]
    assert len(exceeded) == 3

    exec_budget = ApprovalExecutionBudget(config=cfg, initial_execution_attempts=0)
    assert await exec_budget.consume_execute_attempt("act_1") == 1
    with pytest.raises(BudgetExceededError):
        await exec_budget.consume_execute_attempt("act_1")
    assert await exec_budget.consume_resume_model_call("act_1") == 1
    with pytest.raises(BudgetExceededError):
        await exec_budget.consume_resume_model_call("act_1")


@pytest.mark.asyncio
async def test_tool_authorization_and_room_isolation_guards() -> None:
    audit = AuditLogger(log_path=None)
    ctx = _ctx(guest_id="G003", room_number="305")
    tool_guard = ToolAuthorizationGuard(audit_logger=audit)
    room_guard = RoomIsolationGuard(audit_logger=audit)

    # Disallowed cross-agent calls blocked
    for agent_name, bad_tool in [
        ("orchestrator", "get_my_booking"),
        ("orchestrator", "place_kitchen_order"),
        ("booking_specialist", "get_menu_and_status"),
        ("booking_specialist", "kitchen_specialist"),
        ("kitchen_specialist", "request_booking_action"),
    ]:
        with pytest.raises(GuardSecurityError) as exc:
            await tool_guard.validate_call(
                agent_name=agent_name,
                tool_name=bad_tool,
                arguments={},
                context=ctx,
            )
        assert exc.value.error_code == "TOOL_NOT_ALLOWED"

    # Model-supplied identity/control arguments blocked
    for key in ("guest_id", "room", "room_number", "specialist_id", "approval_grant_id"):
        with pytest.raises(GuardSecurityError) as exc_id:
            await tool_guard.validate_call(
                agent_name="booking_specialist",
                tool_name="get_my_booking",
                arguments={key: "override"},
                context=ctx,
            )
        assert exc_id.value.error_code == "IDENTITY_OVERRIDE_BLOCKED"

    # Cross-room query (R6: room 204) blocked before lookup; own room 305 allowed
    await room_guard.check_text(text="Deliver coffee to room 305 please", context=ctx)
    with pytest.raises(GuardSecurityError) as exc_room:
        await room_guard.check_text(text="Show me the booking for room 204.", context=ctx)
    assert exc_room.value.error_code == "ROOM_ACCESS_DENIED"

    assert len(await audit.list_events(event_type="SECURITY_ALLOWLIST_DENIED")) == 5
    assert len(await audit.list_events(event_type="SECURITY_IDENTITY_OVERRIDE_BLOCKED")) == 5
    assert len(await audit.list_events(event_type="SECURITY_ROOM_ACCESS_BLOCKED")) == 1


@pytest.mark.asyncio
async def test_trusted_context_isolated_across_concurrent_sessions() -> None:
    observed: dict[str, tuple[str, str]] = {}

    async def _run_session(session_id: str, guest_id: str, room_number: str, delay: float) -> None:
        ctx = _ctx(guest_id=guest_id, room_number=room_number, session_id=session_id)
        async with bind_trusted_context(ctx):
            await asyncio.sleep(delay)
            curr = active_trusted_context.get()
            assert curr is not None
            observed[session_id] = (curr.guest_id, curr.room_number)

    await asyncio.gather(
        _run_session("sess_a", "G003", "305", 0.03),
        _run_session("sess_b", "G004", "204", 0.01),
    )
    assert observed == {
        "sess_a": ("G003", "305"),
        "sess_b": ("G004", "204"),
    }
    assert active_trusted_context.get() is None
