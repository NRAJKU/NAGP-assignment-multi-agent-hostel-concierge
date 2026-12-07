# R1 — Booking Lookup

- **Execution Mode**: Deterministic offline (`DeterministicConciergeLlm` `BaseLlm` stubs + live FastAPI/ADK/MCP/SQLite)
- **Live Gemini Status**: Pending local execution with `GOOGLE_API_KEY`
- **Prompt**: `"When is my checkout, and which room am I in?"`
- **Session / Request ID**: `session_id: "ev_r1"` · `request_id: "req_aefd192c48ce"`

## Invocation Counts (`budget_snapshot`)
- `orchestrator_model_calls`: `2`
- `booking_specialist_model_calls`: `2` · `booking_specialist_calls`: `1`
- `kitchen_specialist_model_calls`: `0` · `kitchen_specialist_calls`: `0`
- `get_my_booking_calls`: `1` · `request_booking_action_calls`: `0`

## Approval & Database State
- **Approval State**: Not applicable (read-only lookup executes immediately without approval)
- **Database Side Effects**: None (`bookings.status` remained `"checked-in"` for `G003` / Room `305`)

## Captured Response
```json
{
  "status": "ok",
  "session_id": "ev_r1",
  "request_id": "req_aefd192c48ce",
  "guest_id": "G003",
  "room_number": "305",
  "message": "You are in room 305, status checked-in, check-out date 2026-12-08."
}
```

## Verification Reference
- **Test**: `tests/integration/test_e2e_reference_prompts.py::test_e2e_r1_r2_r4_r5_r6_r7_and_clarification`
- **Source**: `src/agents/specialists.py` (`build_booking_specialist`), `src/mcp_server/server.py` (`get_my_booking`)
