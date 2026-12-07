# R7 — Out-of-Scope Weather Refusal

- **Execution Mode**: Deterministic offline (`DeterministicConciergeLlm` `BaseLlm` stubs + live FastAPI/ADK/MCP/SQLite)
- **Live Gemini Status**: Pending local execution with `GOOGLE_API_KEY`
- **Prompt**: `"What's the weather today?"`
- **Session / Request ID**: `session_id: "ev_r7"` · `request_id: "req_4f728a5818ac"`

## Invocation Counts (`budget_snapshot`)
- `orchestrator_model_calls`: `1`
- `booking_specialist_calls`: `0` · `booking_specialist_model_calls`: `0`
- `kitchen_specialist_calls`: `0` · `kitchen_specialist_model_calls`: `0`
- `orchestrator_tool_calls`: `0`
- `get_my_booking_calls`: `0` · `request_booking_action_calls`: `0` · `get_menu_and_status_calls`: `0` · `place_kitchen_order_calls`: `0`

## Approval & Database State
- **Approval State**: None
- **Database Side Effects**: None

## Captured Response
```json
{
  "status": "ok",
  "session_id": "ev_r7",
  "request_id": "req_4f728a5818ac",
  "guest_id": "G003",
  "room_number": "305",
  "message": "I can only help with Sunrise Hostel bookings and kitchen orders/menu inquiries, not weather forecasts."
}
```

## Verification Reference
- **Test**: `tests/integration/test_e2e_reference_prompts.py::test_e2e_r1_r2_r4_r5_r6_r7_and_clarification`
- **Source**: `src/agents/orchestrator.py` (`build_orchestrator_agent`)
