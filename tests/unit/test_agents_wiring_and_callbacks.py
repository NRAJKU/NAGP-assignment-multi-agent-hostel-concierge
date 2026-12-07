"""Unit & wiring tests for Orchestrator, BookingSpecialist, KitchenSpecialist, and ADK callbacks."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

from google.adk.models import BaseLlm, LlmRequest, LlmResponse
from google.adk.tools.agent_tool import AgentTool
from google.genai import types
import pytest

from src.agents.callbacks import _trim_contents_window
from src.agents.runtime import ADK_APP_NAME, AgentModels
from src.app.api import create_app
from src.app.config import AppSettings, BudgetConfig
from src.app.context import TrustedContext
from src.app.guards import BudgetExceededError, BudgetTracker, GuardSecurityError
from src.mcp_server.client import mcp_client_context_headers

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "data"


class ScriptedStubLlm(BaseLlm):
    """Deterministic BaseLlm stub recording requests and returning scripted ADK Content."""

    model: str = "stub-gemini"
    handler: Any = None
    recorded_requests: list[LlmRequest] = []

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        self.recorded_requests.append(llm_request)
        content = self.handler(llm_request)
        yield LlmResponse(content=content, turn_complete=True)


def _settings_for(tmp_path: Path, **budget_overrides: Any) -> AppSettings:
    return AppSettings(
        db_path=tmp_path / "unit_agents.db",
        data_dir=DATA_DIR,
        audit_log_path=tmp_path / "audit.jsonl",
        host_shared_secret="unit-host-shared-secret-01",
        booking_specialist_secret="unit-booking-secret-02",
        kitchen_specialist_secret="unit-kitchen-secret-03",
        approval_grant_secret="unit-approval-grant-secret-04",
        budgets=BudgetConfig(**budget_overrides),
    )


def _make_context(session_id: str = "sess_unit") -> TrustedContext:
    return TrustedContext(
        guest_id="G003",
        room_number="305",
        session_id=session_id,
        request_id="req_unit_1",
        correlation_id="corr_unit_1",
    )


def _last_user_text(req: LlmRequest) -> str:
    for content in reversed(req.contents):
        if content.role == "user":
            texts = [p.text for p in (content.parts or []) if p.text]
            if texts:
                return "\n".join(texts)
    return ""


def _last_function_response(req: LlmRequest) -> types.FunctionResponse | None:
    for content in reversed(req.contents):
        for part in reversed(content.parts or []):
            if part.function_response is not None:
                return part.function_response
    return None


@pytest.mark.asyncio
async def test_orchestrator_wiring_mcp_allowlists_and_history_isolation(tmp_path: Path) -> None:
    """Verifies FR-006/FR-007/TECH-003/TECH-005: tool separation, MCP allow-lists, and stateless specialists."""
    orch_llm = ScriptedStubLlm(
        handler=lambda req: (
            types.Content(
                role="model",
                parts=[types.Part.from_text(text=f"Summary: {_last_function_response(req).response}")],
            )
            if _last_function_response(req)
            else (
                types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                name="kitchen_specialist",
                                id="call_kit_1",
                                args={"request": "Return the full Sunrise Hostel menu."},
                            )
                        )
                    ],
                )
                if "menu" in _last_user_text(req).lower()
                else types.Content(
                    role="model",
                    parts=[types.Part.from_text(text="Kitchen status checked: open.")],
                )
            )
        )
    )
    kitchen_llm = ScriptedStubLlm(
        handler=lambda req: (
            types.Content(
                role="model",
                parts=[types.Part.from_text(text="Kitchen menu fetched cleanly.")],
            )
            if _last_function_response(req)
            else types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            name="get_menu_and_status",
                            id="kit_mcp_1",
                            args={},
                        )
                    )
                ],
            )
        )
    )
    booking_llm = ScriptedStubLlm(
        handler=lambda _req: types.Content(role="model", parts=[types.Part.from_text(text="Unused")])
    )

    settings = _settings_for(tmp_path)
    app = create_app(
        settings=settings,
        manage_mcp_server=True,
        agent_models=AgentModels(
            orchestrator=orch_llm,
            booking_specialist=booking_llm,
            kitchen_specialist=kitchen_llm,
        ),
    )

    async with app.router.lifespan_context(app):
        container = app.state.container
        runtime = container.agent_runtime
        assert runtime is not None

        # 1. Orchestrator must have ONLY the two specialist AgentTools (zero MCP business tools).
        assert len(runtime.orchestrator.tools) == 2
        assert all(isinstance(t, AgentTool) for t in runtime.orchestrator.tools)
        assert {t.name for t in runtime.orchestrator.tools} == {
            "booking_specialist",
            "kitchen_specialist",
        }

        # 2. Specialist McpToolsets expose only their strict allow-lists.
        booking_tools = await runtime.booking_toolset.get_tools()
        kitchen_tools = await runtime.kitchen_toolset.get_tools()
        assert {t.name for t in booking_tools} == {"get_my_booking", "request_booking_action"}
        assert {t.name for t in kitchen_tools} == {"get_menu_and_status", "place_kitchen_order"}

        # 3. Multi-turn chat: turn 1 stays in Orchestrator history, turn 2 delegates statelessly.
        ctx = _make_context("sess_iso")
        await container.session_store.create_or_get_session(
            session_id=ctx.session_id,
            trusted_guest_id=ctx.guest_id,
            trusted_room_number=ctx.room_number,
        )
        tracker1 = BudgetTracker(config=settings.budgets, audit_logger=container.audit_logger, context=ctx)
        await runtime.run_chat_turn(
            "Is the kitchen open? SecretPhraseAlpha", ctx, tracker1, container.approval_manager
        )

        tracker2 = BudgetTracker(config=settings.budgets, audit_logger=container.audit_logger, context=ctx)
        await runtime.run_chat_turn(
            "and what's on the menu?", ctx, tracker2, container.approval_manager
        )

        # KitchenSpecialist never saw guest turn 1 ("SecretPhraseAlpha" or "Is the kitchen open?").
        assert len(kitchen_llm.recorded_requests) == 2
        first_kit_req = kitchen_llm.recorded_requests[0]
        assert len(first_kit_req.contents) == 1
        rendered = "\n".join(p.text or "" for p in (first_kit_req.contents[0].parts or []))
        assert rendered == "Return the full Sunrise Hostel menu."
        assert "SecretPhraseAlpha" not in rendered

        # Orchestrator did receive both turns in its session history.
        assert len(orch_llm.recorded_requests) == 3
        turn2_texts = "\n".join(
            p.text or ""
            for c in orch_llm.recorded_requests[1].contents
            for p in (c.parts or [])
            if p.text
        )
        assert "SecretPhraseAlpha" in turn2_texts


@pytest.mark.asyncio
async def test_adk_callback_blocks_identity_override_before_mcp(tmp_path: Path) -> None:
    """Verifies code-enforced ADK before_tool_callback rejects forbidden identity keys."""
    orch_llm = ScriptedStubLlm(
        handler=lambda _req: types.Content(
            role="model",
            parts=[
                types.Part(
                    function_call=types.FunctionCall(
                        name="booking_specialist",
                        id="del_book_1",
                        args={"request": "Check booking status."},
                    )
                )
            ],
        )
    )
    booking_llm = ScriptedStubLlm(
        handler=lambda _req: types.Content(
            role="model",
            parts=[
                types.Part(
                    function_call=types.FunctionCall(
                        name="get_my_booking",
                        id="bad_call_1",
                        args={"room_number": "204"},
                    )
                )
            ],
        )
    )
    kitchen_llm = ScriptedStubLlm(
        handler=lambda _req: types.Content(role="model", parts=[types.Part.from_text(text="Unused")])
    )

    settings = _settings_for(tmp_path)
    app = create_app(
        settings=settings,
        manage_mcp_server=True,
        agent_models=AgentModels(
            orchestrator=orch_llm,
            booking_specialist=booking_llm,
            kitchen_specialist=kitchen_llm,
        ),
    )

    async with app.router.lifespan_context(app):
        container = app.state.container
        runtime = container.agent_runtime
        assert runtime is not None

        ctx = _make_context("sess_sec")
        tracker = BudgetTracker(config=settings.budgets, audit_logger=container.audit_logger, context=ctx)
        with pytest.raises(GuardSecurityError) as exc_info:
            await runtime.run_chat_turn("Lookup booking", ctx, tracker, container.approval_manager)
        assert exc_info.value.error_code == "IDENTITY_OVERRIDE_BLOCKED"
        sec_events = await container.audit_logger.list_events(
            event_type="SECURITY_IDENTITY_OVERRIDE_BLOCKED"
        )
        assert len(sec_events) == 1
        assert (await tracker.snapshot())["get_my_booking_calls"] == 0


@pytest.mark.asyncio
async def test_adk_callback_budget_caps_halt_loops(tmp_path: Path) -> None:
    """Verifies model, specialist, and MCP tool budget caps halt runaway ADK loops cleanly."""
    orch_llm = ScriptedStubLlm(
        handler=lambda _req: types.Content(
            role="model",
            parts=[
                types.Part(
                    function_call=types.FunctionCall(
                        name="booking_specialist",
                        id="del_loop_1",
                        args={"request": "Loop get_my_booking."},
                    )
                )
            ],
        )
    )
    call_counter = 0

    def _looping_booking(_req: LlmRequest) -> types.Content:
        nonlocal call_counter
        call_counter += 1
        return types.Content(
            role="model",
            parts=[
                types.Part(
                    function_call=types.FunctionCall(
                        name="get_my_booking",
                        id=f"loop_b_{call_counter}",
                        args={},
                    )
                )
            ],
        )

    settings = _settings_for(tmp_path, max_calls_get_my_booking=1, max_model_calls_booking=4)
    app = create_app(
        settings=settings,
        manage_mcp_server=True,
        agent_models=AgentModels(
            orchestrator=orch_llm,
            booking_specialist=ScriptedStubLlm(handler=_looping_booking),
            kitchen_specialist=ScriptedStubLlm(
                handler=lambda _r: types.Content(role="model", parts=[types.Part.from_text(text="n/a")])
            ),
        ),
    )

    async with app.router.lifespan_context(app):
        container = app.state.container
        runtime = container.agent_runtime
        assert runtime is not None

        ctx = _make_context("sess_budget_loop")
        tracker = BudgetTracker(config=settings.budgets, audit_logger=container.audit_logger, context=ctx)
        with pytest.raises(BudgetExceededError) as exc_info:
            await runtime.run_chat_turn("loop", ctx, tracker, container.approval_manager)
        assert exc_info.value.error_code == "BUDGET_EXCEEDED"
        assert exc_info.value.target == "get_my_booking"
        assert (await tracker.snapshot())["get_my_booking_calls"] == 1
        assert len(await container.audit_logger.list_events(event_type="BUDGET_LIMIT_EXCEEDED")) == 1


def test_trim_contents_window_respects_user_turn_boundary() -> None:
    contents = [
        types.Content(role="user", parts=[types.Part.from_text(text="turn 1")]),
        types.Content(role="model", parts=[types.Part.from_text(text="reply 1")]),
        types.Content(role="user", parts=[types.Part.from_text(text="turn 2")]),
        types.Content(
            role="model",
            parts=[types.Part(function_call=types.FunctionCall(name="booking_specialist", id="1", args={}))],
        ),
        types.Content(
            role="user",
            parts=[
                types.Part(
                    function_response=types.FunctionResponse(
                        name="booking_specialist", id="1", response={"ok": True}
                    )
                )
            ],
        ),
        types.Content(role="model", parts=[types.Part.from_text(text="reply 2")]),
    ]
    trimmed = _trim_contents_window(contents, max_turns=2)
    assert not any(
        getattr(part, "function_response", None) is not None for part in (trimmed[0].parts or [])
    )
    assert len(trimmed) <= 4


@pytest.mark.asyncio
async def test_m1_session_repair_on_budget_security_and_post_tool_model_errors(tmp_path: Path) -> None:
    """Verifies M1: incomplete FunctionCalls are repaired once without duplicating paired responses."""
    import asyncio
    from google.adk.events import Event

    mode = {"scenario": "budget_tool"}

    def _orch(req: LlmRequest) -> types.Content:
        user_text = _last_user_text(req).lower()
        fr = _last_function_response(req)
        if "recover_follow_up" in user_text:
            return types.Content(role="model", parts=[types.Part.from_text(text="Recovered follow-up ok")])
        if fr is not None:
            return types.Content(role="model", parts=[types.Part.from_text(text=f"Done: {fr.name}")])
        return types.Content(
            role="model",
            parts=[
                types.Part(
                    function_call=types.FunctionCall(
                        name="booking_specialist",
                        id=f"fc_{mode['scenario']}",
                        args={"request": f"Run {mode['scenario']}"},
                    )
                )
            ],
        )

    def _booking(req: LlmRequest) -> types.Content:
        if mode["scenario"] == "security_tool":
            return types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            name="get_my_booking",
                            id="b_sec_1",
                            args={"room_number": "204"},
                        )
                    )
                ],
            )
        fr = _last_function_response(req)
        if mode["scenario"] == "budget_model_after_tool" and fr is not None:
            return types.Content(role="model", parts=[types.Part.from_text(text="Room 305 checked")])
        return types.Content(
            role="model",
            parts=[
                types.Part(
                    function_call=types.FunctionCall(
                        name="get_my_booking",
                        id="b_ok_1",
                        args={},
                    )
                )
            ],
        )

    orch_stub = ScriptedStubLlm(handler=_orch)
    app = create_app(
        settings=_settings_for(
            tmp_path,
            max_calls_get_my_booking=1,
            max_model_calls_orchestrator=6,
            max_model_calls_booking=6,
        ),
        manage_mcp_server=True,
        agent_models=AgentModels(
            orchestrator=orch_stub,
            booking_specialist=ScriptedStubLlm(handler=_booking),
            kitchen_specialist=ScriptedStubLlm(
                handler=lambda _r: types.Content(role="model", parts=[types.Part.from_text(text="n/a")])
            ),
        ),
    )

    def _assert_synthetic_fr_attribution(events: list[Any], *, call_id: str, call_name: str) -> None:
        fc_pairs = [(ev, fc) for ev in events for fc in ev.get_function_calls() if fc.id == call_id]
        fr_pairs = [(ev, fr) for ev in events for fr in ev.get_function_responses() if fr.id == call_id]
        assert len(fc_pairs) == 1
        assert len(fr_pairs) == 1
        fc_ev, fc = fc_pairs[0]
        fr_ev, fr = fr_pairs[0]
        assert fr_ev.author == "orchestrator"
        assert fr_ev.content is not None and fr_ev.content.role == "user"
        assert fr.name == fc.name == call_name
        assert fr.id == fc.id == call_id
        assert fr_ev.invocation_id == fc_ev.invocation_id
        assert fr_ev.branch == fc_ev.branch

    async with app.router.lifespan_context(app):
        container = app.state.container
        runtime = container.agent_runtime
        assert runtime is not None

        # A. BudgetExceededError inside specialist before_tool_callback -> repair unmatched orchestrator FC
        ctx_a = TrustedContext(
            guest_id="G003", room_number="305", session_id="sess_m1_budget", request_id="r_a", correlation_id="c_a"
        )
        t_a = BudgetTracker(
            config=BudgetConfig(max_calls_get_my_booking=1, max_model_calls_booking=6),
            audit_logger=container.audit_logger,
            context=ctx_a,
        )
        with pytest.raises(BudgetExceededError):
            await runtime.run_chat_turn("trigger budget", ctx_a, t_a, container.approval_manager)

        sess_a = await runtime.session_service.get_session(
            app_name=ADK_APP_NAME, user_id="G003", session_id="sess_m1_budget"
        )
        assert sess_a is not None
        _assert_synthetic_fr_attribution(sess_a.events, call_id="fc_budget_tool", call_name="booking_specialist")
        assert sess_a.events[-1].content is not None and sess_a.events[-1].content.role == "model"

        # Subsequent turn on repaired session receives paired history and succeeds cleanly
        res_a2 = await runtime.run_chat_turn(
            "recover_follow_up",
            TrustedContext(
                guest_id="G003", room_number="305", session_id="sess_m1_budget", request_id="r_a2", correlation_id="c_a2"
            ),
            BudgetTracker(config=container.settings.budgets, context=ctx_a),
            container.approval_manager,
        )
        assert res_a2["status"] == "ok" and res_a2["message"] == "Recovered follow-up ok"
        replayed_names_a = [
            p.function_response.name
            for c in orch_stub.recorded_requests[-1].contents
            for p in (c.parts or [])
            if p.function_response is not None
        ]
        assert "booking_specialist" in replayed_names_a

        # B. GuardSecurityError inside specialist before_tool_callback -> repair unmatched FC safely
        mode["scenario"] = "security_tool"
        ctx_b = TrustedContext(
            guest_id="G003", room_number="305", session_id="sess_m1_sec", request_id="r_b", correlation_id="c_b"
        )
        with pytest.raises(GuardSecurityError):
            await runtime.run_chat_turn(
                "trigger security",
                ctx_b,
                BudgetTracker(config=container.settings.budgets, audit_logger=container.audit_logger, context=ctx_b),
                container.approval_manager,
            )

        sess_b = await runtime.session_service.get_session(
            app_name=ADK_APP_NAME, user_id="G003", session_id="sess_m1_sec"
        )
        assert sess_b is not None
        _assert_synthetic_fr_attribution(sess_b.events, call_id="fc_security_tool", call_name="booking_specialist")
        assert sess_b.events[-1].content is not None and sess_b.events[-1].content.role == "model"

        res_b2 = await runtime.run_chat_turn(
            "recover_follow_up",
            TrustedContext(
                guest_id="G003", room_number="305", session_id="sess_m1_sec", request_id="r_b2", correlation_id="c_b2"
            ),
            BudgetTracker(config=container.settings.budgets, context=ctx_b),
            container.approval_manager,
        )
        assert res_b2["message"] == "Recovered follow-up ok"
        replayed_names_b = [
            p.function_response.name
            for c in orch_stub.recorded_requests[-1].contents
            for p in (c.parts or [])
            if p.function_response is not None
        ]
        assert "booking_specialist" in replayed_names_b

        # C. Orchestrator before_model_callback fails AFTER tool completed -> zero duplicate FunctionResponse!
        mode["scenario"] = "budget_model_after_tool"
        ctx_c = TrustedContext(
            guest_id="G003", room_number="305", session_id="sess_m1_post", request_id="r_c", correlation_id="c_c"
        )
        t_c = BudgetTracker(
            config=BudgetConfig(max_model_calls_orchestrator=1, max_model_calls_booking=4),
            audit_logger=container.audit_logger,
            context=ctx_c,
        )
        with pytest.raises(BudgetExceededError) as exc_c:
            await runtime.run_chat_turn("post tool cap", ctx_c, t_c, container.approval_manager)
        assert exc_c.value.dimension == "model_calls" and exc_c.value.target == "orchestrator"

        sess_c = await runtime.session_service.get_session(
            app_name=ADK_APP_NAME, user_id="G003", session_id="sess_m1_post"
        )
        assert sess_c is not None
        fr_c = [fr for ev in sess_c.events for fr in ev.get_function_responses() if fr.id == "fc_budget_model_after_tool"]
        assert len(fr_c) == 1  # Already paired by real ADK runner; never duplicated!
        assert sess_c.events[-1].content is not None and sess_c.events[-1].content.role == "model"

        # Repair called idempotently produces no extra events
        count_before = len(sess_c.events)
        await runtime._repair_incomplete_session_history(
            session_id="sess_m1_post", guest_id="G003", exc=exc_c.value
        )
        assert len(sess_c.events) == count_before

        res_c2 = await runtime.run_chat_turn(
            "recover_follow_up",
            TrustedContext(
                guest_id="G003", room_number="305", session_id="sess_m1_post", request_id="r_c2", correlation_id="c_c2"
            ),
            BudgetTracker(config=container.settings.budgets, context=ctx_c),
            container.approval_manager,
        )
        assert res_c2["message"] == "Recovered follow-up ok"

        # Booking row untouched across all three error tests
        booking = await container.repository.get_booking_for_trusted_guest(guest_id="G003", room_number="305")
        assert booking.status == "checked-in"


@pytest.mark.asyncio
async def test_contextvar_isolation_across_nested_agent_tools_and_concurrent_requests(tmp_path: Path) -> None:
    """Verifies L1: nested AgentTool calls inherit trusted headers and reset cleanly across requests."""
    import asyncio

    def _orch(req: LlmRequest) -> types.Content:
        fr = _last_function_response(req)
        if fr is not None:
            return types.Content(role="model", parts=[types.Part.from_text(text=f"{fr.response}")])
        return types.Content(
            role="model",
            parts=[
                types.Part(
                    function_call=types.FunctionCall(
                        name="booking_specialist",
                        id="ctx_del_1",
                        args={"request": "Get my booking"},
                    )
                )
            ],
        )

    def _book(req: LlmRequest) -> types.Content:
        fr = _last_function_response(req)
        if fr is not None:
            return types.Content(role="model", parts=[types.Part.from_text(text=f"{fr.response}")])
        return types.Content(
            role="model",
            parts=[types.Part(function_call=types.FunctionCall(name="get_my_booking", id="ctx_mcp_1", args={}))],
        )

    app = create_app(
        settings=_settings_for(tmp_path),
        manage_mcp_server=True,
        agent_models=AgentModels(
            orchestrator=ScriptedStubLlm(handler=_orch),
            booking_specialist=ScriptedStubLlm(handler=_book),
            kitchen_specialist=ScriptedStubLlm(
                handler=lambda _r: types.Content(role="model", parts=[types.Part.from_text(text="n/a")])
            ),
        ),
    )

    async with app.router.lifespan_context(app):
        container = app.state.container
        runtime = container.agent_runtime
        assert runtime is not None
        assert mcp_client_context_headers.get() is None

        ctx_305 = TrustedContext(
            guest_id="G003", room_number="305", session_id="sess_ctx_305", request_id="req_305", correlation_id="c1"
        )
        ctx_204 = TrustedContext(
            guest_id="G004", room_number="204", session_id="sess_ctx_204", request_id="req_204", correlation_id="c2"
        )
        res_305, res_204 = await asyncio.gather(
            runtime.run_chat_turn(
                "booking", ctx_305, BudgetTracker(config=container.settings.budgets, context=ctx_305), container.approval_manager
            ),
            runtime.run_chat_turn(
                "booking", ctx_204, BudgetTracker(config=container.settings.budgets, context=ctx_204), container.approval_manager
            ),
        )
        assert "G003" in res_305["message"] and "305" in res_305["message"]
        assert "G004" in res_204["message"] and "204" in res_204["message"]
        assert "G004" not in res_305["message"]
        assert "G003" not in res_204["message"]
        assert mcp_client_context_headers.get() is None


@pytest.mark.asyncio
async def test_m1_partial_parallel_batch_repair_preserves_completed_sibling_and_repairs_failed(
    tmp_path: Path,
) -> None:
    """Verifies M1: when 1 parallel sibling completes and 1 raises, kept FR stays intact and failed gets 1 FR."""
    import asyncio

    sibling_finished = asyncio.Event()

    class AsyncDelayedStubLlm(BaseLlm):
        model: str = "stub-gemini"
        handler: Any = None
        recorded_requests: list[LlmRequest] = []

        async def generate_content_async(
            self, llm_request: LlmRequest, stream: bool = False
        ) -> AsyncGenerator[LlmResponse, None]:
            self.recorded_requests.append(llm_request)
            result = self.handler(llm_request)
            if asyncio.iscoroutine(result):
                result = await result
            yield LlmResponse(content=result, turn_complete=True)

    def _orch(req: LlmRequest) -> types.Content:
        user_text = _last_user_text(req).lower()
        if "follow_up" in user_text:
            return types.Content(role="model", parts=[types.Part.from_text(text="Partial batch recovered cleanly")])
        return types.Content(
            role="model",
            parts=[
                types.Part(
                    function_call=types.FunctionCall(
                        name="booking_specialist",
                        id="par_ok_book",
                        args={"request": "Get my booking."},
                    )
                ),
                types.Part(
                    function_call=types.FunctionCall(
                        name="kitchen_specialist",
                        id="par_fail_kit",
                        args={"request": "Trigger guard failure."},
                    )
                ),
            ],
        )

    def _book(req: LlmRequest) -> types.Content:
        fr = _last_function_response(req)
        if fr is not None:
            sibling_finished.set()
            return types.Content(role="model", parts=[types.Part.from_text(text="Room 305 retrieved cleanly")])
        return types.Content(
            role="model",
            parts=[types.Part(function_call=types.FunctionCall(name="get_my_booking", id="mcp_ok_b", args={}))],
        )

    async def _kit(_req: LlmRequest) -> types.Content:
        # Ensure booking_specialist finishes its real MCP call & AgentTool returns before kitchen raises.
        await asyncio.wait_for(sibling_finished.wait(), timeout=5.0)
        await asyncio.sleep(0.05)
        return types.Content(
            role="model",
            parts=[
                types.Part(
                    function_call=types.FunctionCall(
                        name="get_menu_and_status",
                        id="mcp_bad_k",
                        args={"room_number": "204"},
                    )
                )
            ],
        )

    orch_stub = ScriptedStubLlm(handler=_orch)
    app = create_app(
        settings=_settings_for(tmp_path),
        manage_mcp_server=True,
        agent_models=AgentModels(
            orchestrator=orch_stub,
            booking_specialist=ScriptedStubLlm(handler=_book),
            kitchen_specialist=AsyncDelayedStubLlm(handler=_kit),
        ),
    )

    async with app.router.lifespan_context(app):
        container = app.state.container
        runtime = container.agent_runtime
        assert runtime is not None

        ctx = TrustedContext(
            guest_id="G003",
            room_number="305",
            session_id="sess_par_partial",
            request_id="req_par_1",
            correlation_id="corr_par_1",
        )
        with pytest.raises(GuardSecurityError) as exc_info:
            await runtime.run_chat_turn(
                "parallel partial",
                ctx,
                BudgetTracker(config=container.settings.budgets, audit_logger=container.audit_logger, context=ctx),
                container.approval_manager,
            )
        assert exc_info.value.error_code == "IDENTITY_OVERRIDE_BLOCKED"

        sess = await runtime.session_service.get_session(
            app_name=ADK_APP_NAME, user_id="G003", session_id="sess_par_partial"
        )
        assert sess is not None

        fc_events = [(ev, fc) for ev in sess.events for fc in ev.get_function_calls()]
        assert len(fc_events) == 2
        orig_fc_ev = fc_events[0][0]

        book_frs = [(ev, fr) for ev in sess.events for fr in ev.get_function_responses() if fr.id == "par_ok_book"]
        kit_frs = [(ev, fr) for ev in sess.events for fr in ev.get_function_responses() if fr.id == "par_fail_kit"]
        assert len(book_frs) == 1
        assert len(kit_frs) == 1

        book_fr_ev, book_fr = book_frs[0]
        kit_fr_ev, kit_fr = kit_frs[0]
        assert book_fr.name == "booking_specialist"
        assert "Room 305 retrieved cleanly" in str(book_fr.response)
        assert kit_fr.name == "kitchen_specialist"
        assert isinstance(kit_fr.response, dict) and kit_fr.response.get("error_code") == "IDENTITY_OVERRIDE_BLOCKED"

        for fr_ev in (book_fr_ev, kit_fr_ev):
            assert fr_ev.author == "orchestrator"
            assert fr_ev.content is not None and fr_ev.content.role == "user"
            assert fr_ev.invocation_id == orig_fc_ev.invocation_id
            assert fr_ev.branch == orig_fc_ev.branch

        # Repair idempotency: running repair again adds 0 events.
        pre_len = len(sess.events)
        await runtime._repair_incomplete_session_history(
            session_id="sess_par_partial", guest_id="G003", exc=exc_info.value
        )
        assert len(sess.events) == pre_len

        # Subsequent real ADK Runner turn succeeds using the same session and receives both paired FRs.
        follow = await runtime.run_chat_turn(
            "follow_up",
            TrustedContext(
                guest_id="G003",
                room_number="305",
                session_id="sess_par_partial",
                request_id="req_par_2",
                correlation_id="corr_par_2",
            ),
            BudgetTracker(config=container.settings.budgets, context=ctx),
            container.approval_manager,
        )
        assert follow["status"] == "ok" and follow["message"] == "Partial batch recovered cleanly"
        replayed_names = [
            p.function_response.name
            for c in orch_stub.recorded_requests[-1].contents
            for p in (c.parts or [])
            if p.function_response is not None
        ]
        assert replayed_names == ["booking_specialist", "kitchen_specialist"]

        # Zero unintended DB mutations or pending actions.
        booking = await container.repository.get_booking_for_trusted_guest(guest_id="G003", room_number="305")
        assert booking.status == "checked-in"
        assert await container.repository.count_orders_for_guest("G003") == 0
        assert await container.repository.get_active_pending_action_for_session("sess_par_partial") is None


def test_create_app_from_env_builds_runnable_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verifies the env-driven FastAPI host factory builds cleanly from configured env vars."""
    from src.app.api import create_app_from_env

    monkeypatch.setenv("CONCIERGE_DB_PATH", str(tmp_path / "env.db"))
    monkeypatch.setenv("CONCIERGE_DATA_DIR", str(DATA_DIR))
    monkeypatch.setenv("CONCIERGE_AUDIT_LOG_PATH", str(tmp_path / "audit.jsonl"))
    monkeypatch.setenv("MCP_HOST_SHARED_SECRET", "env-test-host-shared-secret-01")
    monkeypatch.setenv("MCP_BOOKING_SPECIALIST_SECRET", "env-test-booking-secret-02")
    monkeypatch.setenv("MCP_KITCHEN_SPECIALIST_SECRET", "env-test-kitchen-secret-03")
    monkeypatch.setenv("MCP_APPROVAL_GRANT_SECRET", "env-test-approval-grant-secret-04")
    monkeypatch.setenv("CONCIERGE_MANAGE_MCP_SERVER", "false")
    app = create_app_from_env()
    assert app.title == "Sunrise Hostel Concierge Host"
