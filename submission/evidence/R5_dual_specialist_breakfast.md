# R5 — Dual-Specialist Breakfast Before Checkout

- **Execution Mode**: Deterministic offline (`DeterministicConciergeLlm` `BaseLlm` stubs + live FastAPI/ADK/MCP/SQLite; clock pinned to `2026-12-07 08:30 IST`)
- **Live Gemini Status**: Pending local execution with `GOOGLE_API_KEY`
- **Prompt**: `"I check out at 7 am tomorrow, can I get breakfast ready?"`
- **Session / Request ID**: `session_id: "ev_r5"` · `request_id: "req_e54e9d1da57e"`

## Invocation Counts (`budget_snapshot`)
- `orchestrator_model_calls`: `3` (initial routing -> post-booking routing -> merged final reply)
- `booking_specialist_calls`: `1` · `booking_specialist_model_calls`: `2`
- `kitchen_specialist_calls`: `1` · `kitchen_specialist_model_calls`: `2`
- `orchestrator_tool_calls`: `2`
- `get_my_booking_calls`: `1`
- `get_menu_and_status_calls`: `1` (called with `check_time="07:00"`, `meal_category="breakfast"`)
- `request_booking_action_calls`: `0` · `place_kitchen_order_calls`: `0`

## Approval & Database State
- **Approval State**: Not applicable (both specialist tool calls are read-only lookups; no order or checkout mutation is guessed)
- **Database Side Effects**: None

## Captured Response
```json
{
  "status": "ok",
  "session_id": "ev_r5",
  "request_id": "req_e54e9d1da57e",
  "guest_id": "G003",
  "room_number": "305",
  "message": "Booking: You are in room 305, status checked-in, check-out date 2026-12-08. Kitchen: At 07:00 kitchen open=True (breakfast); breakfast items in stock: Veg Sandwich, Coffee, Peanut Butter Toast, Masala Chai."
}
```

## Verification Reference
- **Test**: `tests/integration/test_e2e_reference_prompts.py::test_e2e_r1_r2_r4_r5_r6_r7_and_clarification`
- **Source**: `src/agents/orchestrator.py`, `src/agents/specialists.py`, `src/domain/kitchen_service.py` (`get_menu_and_status`)
