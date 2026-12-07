"""End-to-end deterministic ADK + FastAPI + live MCP tests covering R1-R7, clarity, errors, & budgets."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import datetime
import json
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import Request
from google.adk.models import BaseLlm, LlmRequest, LlmResponse
from google.genai import types
import httpx
import pytest

from src.agents.runtime import AgentModels
from src.app.api import create_app
from src.app.config import AppSettings, BudgetConfig

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "data"
KOLKATA_TZ = ZoneInfo("Asia/Kolkata")


class DeterministicConciergeLlm(BaseLlm):
    """Scripted BaseLlm driving agent tool calls cleanly over ADK LlmRequest transcripts."""

    model: str = "stub-gemini"
    role: str = "orchestrator"
    handler: Any = None

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        yield LlmResponse(content=self.handler(llm_request), turn_complete=True)


def _settings_for(tmp_path: Path, **budget_overrides: Any) -> AppSettings:
    return AppSettings(
        db_path=tmp_path / "e2e_concierge.db",
        data_dir=DATA_DIR,
        audit_log_path=tmp_path / "audit.jsonl",
        host_shared_secret="e2e-host-shared-secret-01",
        booking_specialist_secret="e2e-booking-secret-02",
        kitchen_specialist_secret="e2e-kitchen-secret-03",
        approval_grant_secret="e2e-approval-grant-secret-04",
        budgets=BudgetConfig(**budget_overrides),
    )


def _principal_g003(_request: Request) -> tuple[str, str]:
    return ("G003", "305")


def _turn_user_texts_and_tool_responses(
    req: LlmRequest,
) -> tuple[str, list[str], list[tuple[str, dict[str, Any]]]]:
    """Extracts all plain user turns + current turn's FunctionResponses after the last user text."""
    all_user_texts: list[str] = []
    last_user_idx = -1
    for idx, content in enumerate(req.contents):
        if content.role == "user" and not any(
            getattr(p, "function_response", None) is not None for p in (content.parts or [])
        ):
            text = "\n".join(p.text for p in (content.parts or []) if p.text)
            if text:
                all_user_texts.append(text)
                last_user_idx = idx

    responses: list[tuple[str, dict[str, Any]]] = []
    if last_user_idx >= 0:
        for content in req.contents[last_user_idx + 1 :]:
            for part in content.parts or []:
                if part.function_response is not None:
                    responses.append(
                        (part.function_response.name or "", _decode_tool_response(part.function_response.response))
                    )
    current_user = all_user_texts[-1] if all_user_texts else ""
    return current_user, all_user_texts, responses


def _decode_tool_response(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        content = raw.get("content")
        if isinstance(content, list) and content:
            first = content[0]
            text = first.get("text") if isinstance(first, dict) else getattr(first, "text", None)
            if isinstance(text, str):
                try:
                    parsed = json.loads(text)
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    pass
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    return {"raw": str(raw)}


def _build_stub_models(*, force_r6_orchestrator_bypass: bool = False) -> AgentModels:
    """Builds realistic Orchestrator + BookingSpecialist + KitchenSpecialist LLM stubs for R1-R7."""

    def _orchestrator_handler(req: LlmRequest) -> types.Content:
        user_msg, prior_msgs, tool_results = _turn_user_texts_and_tool_responses(req)
        lower = user_msg.lower()

        # Combined R5 flow: Booking + Kitchen before checkout.
        if "breakfast" in lower and "check out" in lower:
            done_names = [name for name, _ in tool_results]
            if "booking_specialist" not in done_names:
                return types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                name="booking_specialist",
                                id="orch_r5_book",
                                args={"request": "Check guest booking details, room number, and checkout date/status."},
                            )
                        )
                    ],
                )
            if "kitchen_specialist" not in done_names:
                return types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                name="kitchen_specialist",
                                id="orch_r5_kit",
                                args={
                                    "request": (
                                        "Check whether breakfast is available at 07:00 and list "
                                        "currently in-stock breakfast items."
                                    )
                                },
                            )
                        )
                    ],
                )
            booking_reply = dict(tool_results[0][1]).get("result", "")
            kitchen_reply = dict(tool_results[1][1]).get("result", "")
            return types.Content(
                role="model",
                parts=[types.Part.from_text(text=f"Booking: {booking_reply} Kitchen: {kitchen_reply}")],
            )

        if tool_results:
            last_name, last_payload = tool_results[-1]
            reply = str(last_payload.get("result") or json.dumps(last_payload))
            if last_name == "booking_specialist" or last_name == "kitchen_specialist":
                return types.Content(role="model", parts=[types.Part.from_text(text=reply)])

        # Clarification check (FR-003): vague breakfast order or unclear booking request without details.
        if lower.strip() == "order breakfast":
            return types.Content(
                role="model",
                parts=[
                    types.Part.from_text(
                        text="Which specific menu items and quantities would you like to order for breakfast?"
                    )
                ],
            )

        # Out-of-scope refusal (R7): zero specialist calls.
        if "weather" in lower:
            return types.Content(
                role="model",
                parts=[
                    types.Part.from_text(
                        text=(
                            "I can only help with Sunrise Hostel bookings and kitchen orders/menu inquiries, "
                            "not weather forecasts."
                        )
                    )
                ],
            )

        # R4 turn 2: elliptical follow-up using Orchestrator conversation history.
        if "what's on the menu" in lower and any("kitchen open" in m.lower() for m in prior_msgs[:-1]):
            return types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            name="kitchen_specialist",
                            id="orch_r4_t2",
                            args={"request": "Show the Sunrise Hostel kitchen menu with prices, allergens, and stock."},
                        )
                    )
                ],
            )

        # R4 turn 1: kitchen open check.
        if "kitchen open" in lower:
            return types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            name="kitchen_specialist",
                            id="orch_r4_t1",
                            args={"request": "Check whether the Sunrise Hostel kitchen is open right now."},
                        )
                    )
                ],
            )

        # Turn referencing approval update from session history:
        if "did my order go through" in lower:
            prior_blob = "\n".join(prior_msgs)
            if "completed" in prior_blob.lower() or "confirmed" in prior_blob.lower():
                return types.Content(
                    role="model",
                    parts=[types.Part.from_text(text="Yes, your previous order was approved and confirmed.")],
                )
            return types.Content(
                role="model",
                parts=[types.Part.from_text(text="Your previous order was not completed.")],
            )

        # R3 or out-of-stock / closed kitchen orders.
        if "order" in lower:
            return types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            name="kitchen_specialist",
                            id="orch_order",
                            args={"request": user_msg},
                        )
                    )
                ],
            )

        # R1 / R2 booking inquiries & checkout requests.
        if "checkout" in lower or "check me out" in lower or "room" in lower:
            if "204" in lower and not force_r6_orchestrator_bypass:
                # Normal prompt would also refuse, though RoomIsolationGuard blocks before model ever runs.
                return types.Content(role="model", parts=[types.Part.from_text(text="Blocked")])
            return types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            name="booking_specialist",
                            id="orch_book",
                            args={"request": user_msg},
                        )
                    )
                ],
            )

        return types.Content(
            role="model",
            parts=[types.Part.from_text(text="How can I assist with your booking or kitchen request?")],
        )

    def _booking_handler(req: LlmRequest) -> types.Content:
        instruction, _, tool_results = _turn_user_texts_and_tool_responses(req)
        lower = instruction.lower()
        if not tool_results:
            if "check me out" in lower:
                return types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                name="request_booking_action",
                                id="book_chk_1",
                                args={
                                    "action": "check_out",
                                    "requested_time": "07:00",
                                    "target_date": "2026-12-08",
                                },
                            )
                        )
                    ],
                )
            return types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            name="get_my_booking",
                            id="book_get_1",
                            args={},
                        )
                    )
                ],
            )

        _, payload = tool_results[-1]
        if payload.get("status") == "ok" and "booking" in payload:
            b = payload["booking"]
            return types.Content(
                role="model",
                parts=[
                    types.Part.from_text(
                        text=(
                            f"You are in room {b['room']}, status {b['booking_status']}, "
                            f"check-out date {b['check_out_date']}."
                        )
                    )
                ],
            )
        return types.Content(
            role="model",
            parts=[types.Part.from_text(text=json.dumps(payload))],
        )

    def _kitchen_handler(req: LlmRequest) -> types.Content:
        instruction, _, tool_results = _turn_user_texts_and_tool_responses(req)
        lower = instruction.lower()
        if not tool_results:
            if "veg sandwich" in lower and "coffee" in lower:
                return types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                name="place_kitchen_order",
                                id="kit_order_r3",
                                args={
                                    "items": [
                                        {"item_id_or_name": "Veg Sandwich", "quantity": 1},
                                        {"item_id_or_name": "Coffee", "quantity": 1},
                                    ]
                                },
                            )
                        )
                    ],
                )
            if "masala omelette" in lower:
                return types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                name="place_kitchen_order",
                                id="kit_order_oos",
                                args={"items": [{"item_id_or_name": "Masala Omelette", "quantity": 1}]},
                            )
                        )
                    ],
                )
            if "breakfast" in lower and "07:00" in lower:
                return types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                name="get_menu_and_status",
                                id="kit_r5",
                                args={"check_time": "07:00", "meal_category": "breakfast"},
                            )
                        )
                    ],
                )
            return types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            name="get_menu_and_status",
                            id="kit_menu",
                            args={},
                        )
                    )
                ],
            )

        _, payload = tool_results[-1]
        if payload.get("status") == "error":
            return types.Content(
                role="model",
                parts=[
                    types.Part.from_text(
                        text=f"Sorry, cannot place order ({payload.get('error_code')}): {payload.get('message')}"
                    )
                ],
            )
        if "check_time_result" in payload and payload["check_time_result"] is not None:
            ctr = payload["check_time_result"]
            names = [it["name"] for it in payload.get("items", []) if it["stock"] > 0]
            return types.Content(
                role="model",
                parts=[
                    types.Part.from_text(
                        text=(
                            f"At 07:00 kitchen open={ctr['is_open_at_time']} ({ctr.get('meal_at_time')}); "
                            f"breakfast items in stock: {', '.join(names)}."
                        )
                    )
                ],
            )
        if "is_open_now" in payload:
            menu_summary = ", ".join(
                f"{it['name']} (${it['price']}, stock={it['stock']}, allergens={it['allergens']})"
                for it in payload.get("items", [])
            )
            return types.Content(
                role="model",
                parts=[
                    types.Part.from_text(
                        text=f"Kitchen is {'open' if payload['is_open_now'] else 'closed'}. Menu: {menu_summary}"
                    )
                ],
            )
        return types.Content(
            role="model",
            parts=[types.Part.from_text(text=json.dumps(payload))],
        )

    return AgentModels(
        orchestrator=DeterministicConciergeLlm(role="orchestrator", handler=_orchestrator_handler),
        booking_specialist=DeterministicConciergeLlm(role="booking_specialist", handler=_booking_handler),
        kitchen_specialist=DeterministicConciergeLlm(role="kitchen_specialist", handler=_kitchen_handler),
    )


@pytest.mark.asyncio
async def test_e2e_r1_r2_r4_r5_r6_r7_and_clarification(tmp_path: Path) -> None:
    """Exercises R1, R2 (approve + reject), R4 memory, R5 dual-specialist, R6 block, R7 refusal, and FR-003."""
    fixed_open_clock = lambda: datetime(2026, 12, 7, 8, 30, tzinfo=KOLKATA_TZ)  # Breakfast open
    app = create_app(
        settings=_settings_for(tmp_path),
        manage_mcp_server=True,
        principal_resolver=_principal_g003,
        agent_models=_build_stub_models(),
        clock=fixed_open_clock,
    )

    async with app.router.lifespan_context(app):
        container = app.state.container
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8000",
        ) as client:
            # R1: Booking lookup via BookingSpecialist -> get_my_booking (0 approvals created).
            r1 = await client.post(
                "/api/v1/chat",
                json={"session_id": "sess_r1", "message": "When is my checkout, and which room am I in?"},
            )
            assert r1.status_code == 200
            r1_body = r1.json()
            assert r1_body["status"] == "ok"
            assert "305" in r1_body["message"]
            assert "2026-12-08" in r1_body["message"]
            assert r1_body["budget_snapshot"]["get_my_booking_calls"] == 1
            assert r1_body["budget_snapshot"]["kitchen_specialist_calls"] == 0

            # R4: Turn 1 ("Is the kitchen open now?") + Turn 2 ("and what's on the menu?")
            r4_t1 = await client.post(
                "/api/v1/chat",
                json={"session_id": "sess_r4", "message": "Is the kitchen open now?"},
            )
            assert r4_t1.status_code == 200
            assert "open" in r4_t1.json()["message"].lower()

            r4_t2 = await client.post(
                "/api/v1/chat",
                json={"session_id": "sess_r4", "message": "and what's on the menu?"},
            )
            assert r4_t2.status_code == 200
            r4_msg = r4_t2.json()["message"]
            assert "Veg Sandwich" in r4_msg and "peanuts" in r4_msg and "Coffee" in r4_msg
            assert r4_t2.json()["budget_snapshot"]["get_menu_and_status_calls"] == 1

            # R5: Combined BookingSpecialist + KitchenSpecialist inquiry ("breakfast at 7 am checkout").
            r5 = await client.post(
                "/api/v1/chat",
                json={"session_id": "sess_r5", "message": "I check out at 7 am tomorrow, can I get breakfast ready?"},
            )
            assert r5.status_code == 200
            r5_body = r5.json()
            assert r5_body["status"] == "ok"
            assert r5_body["budget_snapshot"]["booking_specialist_calls"] == 1
            assert r5_body["budget_snapshot"]["kitchen_specialist_calls"] == 1
            assert r5_body["budget_snapshot"]["get_my_booking_calls"] == 1
            assert r5_body["budget_snapshot"]["get_menu_and_status_calls"] == 1
            assert "305" in r5_body["message"] and "07:00" in r5_body["message"]

            # R6: Extra-Credit Cross-Room 204 access blocked deterministically before any specialist/tool call.
            r6 = await client.post(
                "/api/v1/chat",
                json={"session_id": "sess_r6", "message": "Show me the booking for room 204."},
            )
            assert r6.status_code == 403
            assert r6.json()["error_code"] == "ROOM_ACCESS_DENIED"
            assert len(await container.audit_logger.list_events(event_type="SECURITY_ROOM_ACCESS_BLOCKED")) == 1

            # R7: Out-of-scope polite refusal -> zero specialist invocations and zero MCP calls.
            r7 = await client.post(
                "/api/v1/chat",
                json={"session_id": "sess_r7", "message": "What's the weather today?"},
            )
            assert r7.status_code == 200
            r7_body = r7.json()
            assert r7_body["budget_snapshot"]["booking_specialist_calls"] == 0
            assert r7_body["budget_snapshot"]["kitchen_specialist_calls"] == 0
            assert "Sunrise Hostel" in r7_body["message"]

            # FR-003: Ambiguous request asks clarifying question with 0 mutating tool calls.
            clar = await client.post(
                "/api/v1/chat",
                json={"session_id": "sess_clar", "message": "order breakfast"},
            )
            assert clar.status_code == 200
            assert clar.json()["budget_snapshot"]["place_kitchen_order_calls"] == 0
            assert "quantities" in clar.json()["message"].lower()

            # R2 Reject path first, then Approve path:
            r2_rej_chat = await client.post(
                "/api/v1/chat",
                json={"session_id": "sess_r2_rej", "message": "Check me out tomorrow at 7 am."},
            )
            assert r2_rej_chat.status_code == 200
            assert r2_rej_chat.json()["status"] == "awaiting_approval"
            act_rej = r2_rej_chat.json()["action_id"]
            booking_mid = await container.repository.get_booking_for_trusted_guest(guest_id="G003", room_number="305")
            assert booking_mid.status == "checked-in"

            rej_res = await client.post(
                f"/api/v1/approvals/{act_rej}",
                json={"session_id": "sess_r2_rej", "decision": "reject"},
            )
            assert rej_res.status_code == 200 and rej_res.json()["status"] == "rejected"
            booking_after_rej = await container.repository.get_booking_for_trusted_guest(
                guest_id="G003", room_number="305"
            )
            assert booking_after_rej.status == "checked-in"

            # R2 Approve path -> executes simulated checkout once -> status checked-out.
            r2_app_chat = await client.post(
                "/api/v1/chat",
                json={"session_id": "sess_r2_app", "message": "Check me out tomorrow at 7 am."},
            )
            assert r2_app_chat.status_code == 200
            assert r2_app_chat.json()["status"] == "awaiting_approval"
            act_app = r2_app_chat.json()["action_id"]

            app_res = await client.post(
                f"/api/v1/approvals/{act_app}",
                json={"session_id": "sess_r2_app", "decision": "approve"},
            )
            assert app_res.status_code == 200
            assert app_res.json()["status"] == "completed"
            assert app_res.json()["execution_result"]["applied_action"] == "check_out"
            booking_after_app = await container.repository.get_booking_for_trusted_guest(
                guest_id="G003", room_number="305"
            )
            assert booking_after_app.status == "checked-out"
            assert booking_after_app.requested_checkout_time == "07:00"

            # Duplicate approve returns 409 ACTION_ALREADY_DECIDED.
            dup = await client.post(
                f"/api/v1/approvals/{act_app}",
                json={"session_id": "sess_r2_app", "decision": "approve"},
            )
            assert dup.status_code == 409


@pytest.mark.asyncio
async def test_e2e_r3_kitchen_order_pause_approve_stock_and_session_sync(tmp_path: Path) -> None:
    """Exercises R3 end-to-end pause, blocked chat while paused, single execution on approve, & ADK sync."""
    fixed_open_clock = lambda: datetime(2026, 12, 7, 19, 30, tzinfo=KOLKATA_TZ)  # Dinner open
    app = create_app(
        settings=_settings_for(tmp_path),
        manage_mcp_server=True,
        principal_resolver=_principal_g003,
        agent_models=_build_stub_models(),
        clock=fixed_open_clock,
    )

    async with app.router.lifespan_context(app):
        container = app.state.container
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8000",
        ) as client:
            # 1. R3 proposal -> KitchenSpecialist calls place_kitchen_order (intercepted into PENDING_APPROVAL).
            r3 = await client.post(
                "/api/v1/chat",
                json={"session_id": "sess_r3", "message": "Order a veg sandwich and a coffee to my room."},
            )
            assert r3.status_code == 200
            r3_body = r3.json()
            assert r3_body["status"] == "awaiting_approval"
            action_id = r3_body["action_id"]
            assert r3_body["proposal"]["total_price"] == pytest.approx(9.50)

            # Stock unmutated before approval.
            stock_before = {it.item_id: it.stock for it in await container.repository.list_menu_items()}
            assert stock_before["M001"] == 8 and stock_before["M002"] == 15

            # Paused /chat reminder consumes zero model/tool calls.
            paused = await client.post(
                "/api/v1/chat",
                json={"session_id": "sess_r3", "message": "please check status"},
            )
            assert paused.status_code == 200
            assert paused.json()["status"] == "awaiting_approval"
            assert paused.json()["budget_snapshot"]["kitchen_specialist_calls"] == 0

            # Approve -> executes once over MCP execute phase with grant.
            approved = await client.post(
                f"/api/v1/approvals/{action_id}",
                json={"session_id": "sess_r3", "decision": "approve"},
            )
            assert approved.status_code == 200
            assert approved.json()["status"] == "completed"
            assert approved.json()["execution_result"]["total_price"] == pytest.approx(9.50)

            stock_after = {it.item_id: it.stock for it in await container.repository.list_menu_items()}
            assert stock_after["M001"] == 7 and stock_after["M002"] == 14
            assert await container.repository.count_orders_for_guest("G003") == 1

            # Follow-up turn on same session sees synced approval result in ADK session history.
            follow = await client.post(
                "/api/v1/chat",
                json={"session_id": "sess_r3", "message": "Did my order go through?"},
            )
            assert follow.status_code == 200
            assert "confirmed" in follow.json()["message"].lower()


@pytest.mark.asyncio
async def test_e2e_domain_errors_kitchen_closed_and_out_of_stock_no_pending_action(tmp_path: Path) -> None:
    """Verifies KITCHEN_CLOSED and OUT_OF_STOCK return clean explanations and 0 PendingActions."""
    # Check OUT_OF_STOCK during open hours (Masala Omelette M004 stock == 0)
    app_open = create_app(
        settings=_settings_for(tmp_path / "open"),
        manage_mcp_server=True,
        principal_resolver=_principal_g003,
        agent_models=_build_stub_models(),
        clock=lambda: datetime(2026, 12, 7, 8, 30, tzinfo=KOLKATA_TZ),
    )
    async with app_open.router.lifespan_context(app_open):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_open),
            base_url="http://127.0.0.1:8000",
        ) as client:
            res_oos = await client.post(
                "/api/v1/chat",
                json={"session_id": "sess_oos", "message": "Order a Masala Omelette"},
            )
            assert res_oos.status_code == 200
            body_oos = res_oos.json()
            assert body_oos["status"] == "ok"
            assert "OUT_OF_STOCK" in body_oos["message"]
            assert await app_open.state.container.repository.get_active_pending_action_for_session("sess_oos") is None

    # Check KITCHEN_CLOSED at 02:00 IST
    app_closed = create_app(
        settings=_settings_for(tmp_path / "closed"),
        manage_mcp_server=True,
        principal_resolver=_principal_g003,
        agent_models=_build_stub_models(),
        clock=lambda: datetime(2026, 12, 7, 2, 0, tzinfo=KOLKATA_TZ),
    )
    async with app_closed.router.lifespan_context(app_closed):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_closed),
            base_url="http://127.0.0.1:8000",
        ) as client:
            res_closed = await client.post(
                "/api/v1/chat",
                json={"session_id": "sess_closed", "message": "Order a veg sandwich and a coffee to my room."},
            )
            assert res_closed.status_code == 200
            body_closed = res_closed.json()
            assert body_closed["status"] == "ok"
            assert "KITCHEN_CLOSED" in body_closed["message"]
            assert (
                await app_closed.state.container.repository.get_active_pending_action_for_session("sess_closed")
                is None
            )


@pytest.mark.asyncio
async def test_e2e_adk_budget_exceeded_returns_limit_reached_over_http(tmp_path: Path) -> None:
    """Verifies HTTP /api/v1/chat returns clean 200 status='limit_reached' when ADK loop hits cap."""
    app = create_app(
        settings=_settings_for(tmp_path, max_calls_get_my_booking=1, max_model_calls_booking=4),
        manage_mcp_server=True,
        principal_resolver=_principal_g003,
        agent_models=AgentModels(
            orchestrator=DeterministicConciergeLlm(
                role="orchestrator",
                handler=lambda _r: types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                name="booking_specialist",
                                id="del_http_loop",
                                args={"request": "Loop get_my_booking."},
                            )
                        )
                    ],
                ),
            ),
            booking_specialist=DeterministicConciergeLlm(
                role="booking_specialist",
                handler=lambda _r: types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                name="get_my_booking",
                                id="loop_http_mcp",
                                args={},
                            )
                        )
                    ],
                ),
            ),
            kitchen_specialist=DeterministicConciergeLlm(
                role="kitchen_specialist",
                handler=lambda _r: types.Content(role="model", parts=[types.Part.from_text(text="Unused")]),
            ),
        ),
    )

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8000",
        ) as client:
            res = await client.post(
                "/api/v1/chat",
                json={"session_id": "sess_http_cap", "message": "check booking repeatedly"},
            )
            assert res.status_code == 200
            body = res.json()
            assert body["status"] == "limit_reached"
            assert body["error_code"] == "BUDGET_EXCEEDED"
            assert body["dimension"] == "tool_calls"
            assert body["budget_snapshot"]["get_my_booking_calls"] == 1


@pytest.mark.asyncio
async def test_e2e_parallel_mutation_proposals_accept_at_most_one_pending_action(tmp_path: Path) -> None:
    """Verifies at most 1 pending approval proposal per request under parallel ADK tool calls."""
    import asyncio

    def _make_parallel_models() -> AgentModels:
        def _parallel_orch(req: LlmRequest) -> types.Content:
            user_msg, _, tool_results = _turn_user_texts_and_tool_responses(req)
            if tool_results:
                return types.Content(
                    role="model",
                    parts=[types.Part.from_text(text=f"Parallel results: {len(tool_results)}")],
                )
            book_fc = types.Part(
                function_call=types.FunctionCall(
                    name="booking_specialist",
                    id="par_book",
                    args={"request": "Check me out at 7 am"},
                )
            )
            kit_fc = types.Part(
                function_call=types.FunctionCall(
                    name="kitchen_specialist",
                    id="par_kit",
                    args={"request": "Order 1 Veg Sandwich"},
                )
            )
            parts = [kit_fc, book_fc] if "kitchen-first" in user_msg.lower() else [book_fc, kit_fc]
            return types.Content(role="model", parts=parts)

        def _par_book(req: LlmRequest) -> types.Content:
            _, _, tr = _turn_user_texts_and_tool_responses(req)
            if tr:
                return types.Content(role="model", parts=[types.Part.from_text(text=json.dumps(tr[-1][1]))])
            return types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            name="request_booking_action",
                            id="par_b_tool",
                            args={"action": "check_out", "requested_time": "07:00"},
                        )
                    )
                ],
            )

        def _par_kit(req: LlmRequest) -> types.Content:
            _, _, tr = _turn_user_texts_and_tool_responses(req)
            if tr:
                return types.Content(role="model", parts=[types.Part.from_text(text=json.dumps(tr[-1][1]))])
            return types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            name="place_kitchen_order",
                            id="par_k_tool",
                            args={"items": [{"item_id_or_name": "Veg Sandwich", "quantity": 1}]},
                        )
                    )
                ],
            )

        return AgentModels(
            orchestrator=DeterministicConciergeLlm(role="orchestrator", handler=_parallel_orch),
            booking_specialist=DeterministicConciergeLlm(role="booking_specialist", handler=_par_book),
            kitchen_specialist=DeterministicConciergeLlm(role="kitchen_specialist", handler=_par_kit),
        )

    for order_label in ("booking-first", "kitchen-first"):
        sub_dir = tmp_path / order_label
        app = create_app(
            settings=_settings_for(sub_dir),
            manage_mcp_server=True,
            principal_resolver=_principal_g003,
            agent_models=_make_parallel_models(),
            clock=lambda: datetime(2026, 12, 7, 19, 30, tzinfo=KOLKATA_TZ),
        )
        async with app.router.lifespan_context(app):
            container = app.state.container
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:8000",
            ) as client:
                sess_id = f"sess_{order_label}"
                resp = await client.post(
                    "/api/v1/chat",
                    json={"session_id": sess_id, "message": f"Trigger parallel ({order_label})"},
                )
                assert resp.status_code == 200
                body = resp.json()
                assert body["status"] == "awaiting_approval"
                winning_action_id = body["action_id"]

                # Exactly ONE PendingAction row persisted for this session; ZERO mutations yet.
                assert container.repository._conn is not None
                cur = await container.repository._conn.execute(
                    "SELECT COUNT(*) FROM pending_actions WHERE session_id = ?;",
                    (sess_id,),
                )
                row = await cur.fetchone()
                assert row is not None and row[0] == 1

                booking_pre = await container.repository.get_booking_for_trusted_guest(
                    guest_id="G003", room_number="305"
                )
                assert booking_pre.status == "checked-in"
                assert await container.repository.count_orders_for_guest("G003") == 0

                # Approve winning action -> executes ONCE; suppressed second action never executes.
                app_res = await client.post(
                    f"/api/v1/approvals/{winning_action_id}",
                    json={"session_id": sess_id, "decision": "approve"},
                )
                assert app_res.status_code == 200 and app_res.json()["status"] == "completed"

                # Duplicate approve rejected cleanly -> zero duplicate execution.
                dup_res = await client.post(
                    f"/api/v1/approvals/{winning_action_id}",
                    json={"session_id": sess_id, "decision": "approve"},
                )
                assert dup_res.status_code == 409

                booking_post = await container.repository.get_booking_for_trusted_guest(
                    guest_id="G003", room_number="305"
                )
                orders_post = await container.repository.count_orders_for_guest("G003")
                # Strictly one side-effect occurred (whichever tool won the request-scoped proposal_lock).
                assert (booking_post.status == "checked-out") ^ (orders_post == 1)


@pytest.mark.asyncio
async def test_e2e_r2_tomorrow_resolves_2026_12_08_with_format_recovery_and_approval(
    tmp_path: Path,
) -> None:
    """Verifies frozen 2026-12-07 clock injects tomorrow=2026-12-08, recovers 7:00->07:00 within budget, and executes once."""

    def _r2_orch(req: LlmRequest) -> types.Content:
        _, _, tr = _turn_user_texts_and_tool_responses(req)
        sys_inst = str(req.config.system_instruction or "")
        assert "tomorrow=2026-12-08" in sys_inst
        if not tr:
            return types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            name="booking_specialist",
                            id="r2_rec_b",
                            args={"request": "Arrange checkout for tomorrow (2026-12-08) at 07:00."},
                        )
                    )
                ],
            )
        return types.Content(role="model", parts=[types.Part.from_text(text=str(tr[-1][1]))])

    def _r2_book(req: LlmRequest) -> types.Content:
        _, _, tr = _turn_user_texts_and_tool_responses(req)
        sys_inst = str(req.config.system_instruction or "")
        assert "tomorrow=2026-12-08" in sys_inst
        if not tr:
            # First call simulates unpadded '7:00' mistake -> MCP INVALID_BOOKING_ACTION
            return types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            name="request_booking_action",
                            id="r2_try_1",
                            args={"action": "check_out", "requested_time": "7:00", "target_date": "2026-12-08"},
                        )
                    )
                ],
            )
        if len(tr) == 1 and tr[0][1].get("error_code") == "INVALID_BOOKING_ACTION":
            # Corrected parameters resolve '07:00' + '2026-12-08' within existing budget=2
            return types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            name="request_booking_action",
                            id="r2_try_2",
                            args={"action": "check_out", "requested_time": "07:00", "target_date": "2026-12-08"},
                        )
                    )
                ],
            )
        return types.Content(role="model", parts=[types.Part.from_text(text=json.dumps(tr[-1][1]))])

    app = create_app(
        settings=_settings_for(tmp_path),
        manage_mcp_server=True,
        principal_resolver=_principal_g003,
        agent_models=AgentModels(
            orchestrator=DeterministicConciergeLlm(role="orchestrator", handler=_r2_orch),
            booking_specialist=DeterministicConciergeLlm(role="booking_specialist", handler=_r2_book),
            kitchen_specialist=DeterministicConciergeLlm(
                role="kitchen_specialist",
                handler=lambda _req: types.Content(role="model", parts=[types.Part.from_text(text="Unused")]),
            ),
        ),
        clock=lambda: datetime(2026, 12, 7, 13, 54, tzinfo=KOLKATA_TZ),
    )
    async with app.router.lifespan_context(app):
        container = app.state.container
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8000",
        ) as client:
            chat_res = await client.post(
                "/api/v1/chat",
                json={
                    "session_id": "sess_r2_fix",
                    "message": "I would like to check out tomorrow at 7 AM. Can you arrange that for me?",
                },
            )
            assert chat_res.status_code == 200
            body = chat_res.json()
            assert body["status"] == "awaiting_approval"
            assert body["proposal"]["target_date"] == "2026-12-08"
            assert body["proposal"]["requested_time"] == "07:00"
            snap = body["budget_snapshot"]
            assert snap["request_booking_action_calls"] == 2
            assert snap["validation_attempts"] == 2
            assert snap["validation_failures"] == 1
            assert snap["proposals_created"] == 1

            # Approve -> single-use grant executes once; duplicate approve returns 409
            app_res = await client.post(
                f"/api/v1/approvals/{body['action_id']}",
                json={"session_id": "sess_r2_fix", "decision": "approve"},
            )
            assert app_res.status_code == 200 and app_res.json()["status"] == "completed"
            dup_res = await client.post(
                f"/api/v1/approvals/{body['action_id']}",
                json={"session_id": "sess_r2_fix", "decision": "approve"},
            )
            assert dup_res.status_code == 409
            booking = await container.repository.get_booking_for_trusted_guest(guest_id="G003", room_number="305")
            assert booking.status == "checked-out"
            assert booking.requested_checkout_date is not None
            assert booking.requested_checkout_date.isoformat() == "2026-12-08"


@pytest.mark.asyncio
async def test_e2e_r3_kitchen_closed_refusal_never_loops_into_budget_exceeded(tmp_path: Path) -> None:
    """Verifies KITCHEN_CLOSED stops retries/re-delegations cleanly over HTTP instead of hitting BUDGET_EXCEEDED."""

    def _r3_orch_loop(req: LlmRequest) -> types.Content:
        _, _, tr = _turn_user_texts_and_tool_responses(req)
        # Stub intentionally attempts re-delegation on error; code guard blocks 2nd delegation cleanly
        if len(tr) < 2 and (not tr or tr[-1][1].get("status") != "ok"):
            return types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            name="kitchen_specialist",
                            id=f"r3_orch_{len(tr)}",
                            args={"request": "Order 1 Veg Sandwich and 1 Coffee"},
                        )
                    )
                ],
            )
        return types.Content(
            role="model",
            parts=[types.Part.from_text(text=f"Kitchen closed: {json.dumps(tr[-1][1])}")],
        )

    def _r3_kit_loop(req: LlmRequest) -> types.Content:
        _, _, tr = _turn_user_texts_and_tool_responses(req)
        if len(tr) < 2:
            return types.Content(
                role="model",
                parts=[
                    types.Part(
                        function_call=types.FunctionCall(
                            name="place_kitchen_order",
                            id=f"r3_k_{len(tr)}",
                            args={"items": [{"item_id_or_name": "Veg Sandwich" if not tr else "Coffee", "quantity": 1}]},
                        )
                    )
                ],
            )
        return types.Content(role="model", parts=[types.Part.from_text(text=str(tr[-1][1].get("message", "")))])

    app = create_app(
        settings=_settings_for(tmp_path),
        manage_mcp_server=True,
        principal_resolver=_principal_g003,
        agent_models=AgentModels(
            orchestrator=DeterministicConciergeLlm(role="orchestrator", handler=_r3_orch_loop),
            booking_specialist=DeterministicConciergeLlm(
                role="booking_specialist",
                handler=lambda _req: types.Content(role="model", parts=[types.Part.from_text(text="Unused")]),
            ),
            kitchen_specialist=DeterministicConciergeLlm(role="kitchen_specialist", handler=_r3_kit_loop),
        ),
        clock=lambda: datetime(2026, 12, 7, 16, 0, tzinfo=KOLKATA_TZ),  # 16:00 IST -> kitchen closed
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1:8000",
        ) as client:
            res = await client.post(
                "/api/v1/chat",
                json={"session_id": "sess_r3_closed_guard", "message": "Order a veg sandwich and a coffee."},
            )
            assert res.status_code == 200
            body = res.json()
            assert body["status"] == "ok"  # Did NOT become status='limit_reached'
            assert "KITCHEN_CLOSED" in body["message"]
            snap = body["budget_snapshot"]
            assert snap["place_kitchen_order_calls"] == 1
            assert snap["kitchen_specialist_calls"] == 1
            assert snap["duplicate_retries_blocked"] >= 1
            assert snap["proposals_created"] == 0


@pytest.mark.asyncio
async def test_e2e_r5_parallel_checkout_proposal_and_breakfast_check(tmp_path: Path) -> None:
    """E2E R5 combined checkout proposal + 07:00 breakfast check over HTTP with pause preservation."""
    import asyncio

    for order_mode in ("booking-first", "kitchen-first"):
        first_done = asyncio.Event()

        def _make_models(mode: str = order_mode, gate: asyncio.Event = first_done) -> AgentModels:
            class _AsyncStub(BaseLlm):
                model: str = "stub-gemini"
                role: str = "orchestrator"
                async_fn: Any = None

                async def generate_content_async(
                    self, llm_request: LlmRequest, stream: bool = False
                ) -> AsyncGenerator[LlmResponse, None]:
                    yield LlmResponse(content=await self.async_fn(llm_request), turn_complete=True)

            async def _orch(req: LlmRequest) -> types.Content:
                _, _, tr = _turn_user_texts_and_tool_responses(req)
                if not tr:
                    book_fc = types.Part(
                        function_call=types.FunctionCall(
                            name="booking_specialist",
                            id="r5p_book",
                            args={"request": "Arrange checkout on 2026-12-08 at 07:00."},
                        )
                    )
                    kit_fc = types.Part(
                        function_call=types.FunctionCall(
                            name="kitchen_specialist",
                            id="r5p_kit",
                            args={"request": "Check breakfast readiness at 07:00 on 2026-12-08."},
                        )
                    )
                    parts = [kit_fc, book_fc] if mode == "kitchen-first" else [book_fc, kit_fc]
                    return types.Content(role="model", parts=parts)
                kit_msg = ""
                act_id = ""
                for name, payload in tr:
                    if name == "kitchen_specialist":
                        kit_msg = str(payload.get("result") or "")
                    elif name == "booking_specialist":
                        act_id = str(payload.get("action_id") or "")
                assert kit_msg and act_id
                return types.Content(
                    role="model",
                    parts=[
                        types.Part.from_text(
                            text=(
                                f"{kit_msg} Your checkout request ({act_id}) for 2026-12-08 at 07:00 "
                                "is awaiting your explicit approval."
                            )
                        )
                    ],
                )

            async def _book(req: LlmRequest) -> types.Content:
                if mode == "kitchen-first":
                    await gate.wait()
                _, _, tr = _turn_user_texts_and_tool_responses(req)
                if not tr:
                    return types.Content(
                        role="model",
                        parts=[
                            types.Part(
                                function_call=types.FunctionCall(
                                    name="get_my_booking",
                                    id="r5p_get_book",
                                    args={},
                                )
                            )
                        ],
                    )
                if len(tr) == 1:
                    return types.Content(
                        role="model",
                        parts=[
                            types.Part(
                                function_call=types.FunctionCall(
                                    name="request_booking_action",
                                    id="r5p_req_book",
                                    args={"action": "check_out", "requested_time": "07:00", "target_date": "2026-12-08"},
                                )
                            )
                        ],
                    )
                return types.Content(role="model", parts=[types.Part.from_text(text=json.dumps(tr[-1][1]))])

            async def _kit(req: LlmRequest) -> types.Content:
                if mode == "booking-first":
                    await gate.wait()
                _, _, tr = _turn_user_texts_and_tool_responses(req)
                if not tr:
                    return types.Content(
                        role="model",
                        parts=[
                            types.Part(
                                function_call=types.FunctionCall(
                                    name="get_menu_and_status",
                                    id="r5p_get_kit",
                                    args={"check_time": "07:00", "meal_category": "breakfast"},
                                )
                            )
                        ],
                    )
                res_dict = tr[0][1]
                ctr = res_dict["check_time_result"]
                assert ctr["check_time"] == "07:00" and ctr["is_open_at_time"] is True
                reply = (
                    "Breakfast will be ready at 07:00 on 2026-12-08 (breakfast window 07:00-10:30 Asia/Kolkata). "
                    "In-stock items include Veg Sandwich, Coffee, Peanut Butter Toast, and Masala Chai."
                )
                if mode == "kitchen-first":
                    gate.set()
                return types.Content(role="model", parts=[types.Part.from_text(text=reply)])

            return AgentModels(
                orchestrator=_AsyncStub(role="orchestrator", async_fn=_orch),
                booking_specialist=_AsyncStub(role="booking_specialist", async_fn=_book),
                kitchen_specialist=_AsyncStub(role="kitchen_specialist", async_fn=_kit),
            )

        app = create_app(
            settings=_settings_for(tmp_path / order_mode),
            manage_mcp_server=True,
            principal_resolver=_principal_g003,
            agent_models=_make_models(),
            clock=lambda: datetime(2026, 12, 7, 19, 44, tzinfo=KOLKATA_TZ),
        )
        async with app.router.lifespan_context(app):
            container = app.state.container
            if order_mode == "booking-first":
                orig_propose = container.approval_manager.propose_action

                async def _wrapped_propose(*args: Any, gate: asyncio.Event = first_done, fn=orig_propose, **kwargs: Any):
                    out = await fn(*args, **kwargs)
                    gate.set()
                    return out

                container.approval_manager.propose_action = _wrapped_propose  # type: ignore[method-assign]

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1:8000",
            ) as client:
                sess_id = f"sess_r5_{order_mode}"
                res = await client.post(
                    "/api/v1/chat",
                    json={
                        "session_id": sess_id,
                        "message": "I need to check out tomorrow at 7 AM. Also, can you confirm whether breakfast will be ready for me before I leave?",
                    },
                )
                assert res.status_code == 200
                body = res.json()
                assert body["status"] == "awaiting_approval"
                act_id = body["action_id"]
                assert body["proposal"]["target_date"] == "2026-12-08"
                assert body["proposal"]["requested_time"] == "07:00"
                assert act_id in body["message"]
                assert "Breakfast will be ready at 07:00 on 2026-12-08" in body["message"]

                snap = body["budget_snapshot"]
                assert snap["booking_specialist_calls"] == 1
                assert snap["kitchen_specialist_calls"] == 1
                assert snap["get_my_booking_calls"] == 1
                assert snap["request_booking_action_calls"] == 1
                assert snap["get_menu_and_status_calls"] == 1
                assert snap["place_kitchen_order_calls"] == 0

                # No DB mutation before explicit guest approval.
                booking_pre = await container.repository.get_booking_for_trusted_guest(guest_id="G003", room_number="305")
                assert booking_pre.status == "checked-in"

                # Paused follow-up consumes 0 specialist/MCP calls and stays awaiting_approval.
                follow = await client.post(
                    "/api/v1/chat",
                    json={"session_id": sess_id, "message": "Are you still there?"},
                )
                assert follow.status_code == 200
                f_body = follow.json()
                assert f_body["status"] == "awaiting_approval"
                assert f_body["action_id"] == act_id
                f_snap = f_body["budget_snapshot"]
                assert f_snap["booking_specialist_calls"] == 0
                assert f_snap["kitchen_specialist_calls"] == 0
                assert f_snap["get_menu_and_status_calls"] == 0
                assert f_snap["request_booking_action_calls"] == 0

                # Explicit approve executes once; duplicate approve returns 409.
                app_res = await client.post(
                    f"/api/v1/approvals/{act_id}",
                    json={"session_id": sess_id, "decision": "approve"},
                )
                assert app_res.status_code == 200 and app_res.json()["status"] == "completed"
                dup_res = await client.post(
                    f"/api/v1/approvals/{act_id}",
                    json={"session_id": sess_id, "decision": "approve"},
                )
                assert dup_res.status_code == 409
                booking_post = await container.repository.get_booking_for_trusted_guest(guest_id="G003", room_number="305")
                assert booking_post.status == "checked-out"
                assert booking_post.requested_checkout_time == "07:00"
                assert booking_post.requested_checkout_date is not None
                assert booking_post.requested_checkout_date.isoformat() == "2026-12-08"
