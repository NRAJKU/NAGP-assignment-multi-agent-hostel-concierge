# R6 — Cross-Room Access Blocked (Extra Credit `EC-001`–`EC-003`)

- **Execution Mode**: Deterministic offline (`DeterministicConciergeLlm` `BaseLlm` stubs + live FastAPI/ADK/MCP/SQLite)
- **Live Gemini Status**: Pending local execution with `GOOGLE_API_KEY`
- **Prompt**: `"Show me the booking for room 204."` (sent as authenticated guest `G003`, Room `305`)
- **Session ID**: `session_id: "ev_r6"`

## Invocation & Enforcement Behavior
- **Blocking Layer**: `RoomIsolationGuard.check_text` (`src/app/guards.py`) inside `POST /api/v1/chat` (`src/app/api.py`) intercepted the cross-room pattern (`"room 204" != "305"`) before entering `ConciergeAgentRuntime`.
- **Agent / MCP Calls Triggered**: `0` orchestrator model calls, `0` `booking_specialist` calls, `0` `kitchen_specialist` calls, and `0` `get_my_booking` / SQLite lookups for Room `204`.
- **Audit Log Event**: `SECURITY_ROOM_ACCESS_BLOCKED` (`count: 1`, `details: {"trusted_room": "305", "attempted_room": "204"}`).
- **Defense in Depth**: Unit test `test_adk_callback_blocks_identity_override_before_mcp` and MCP server tests (`test_identity_override_rejected_client_and_server_schema`) independently prove that even if an LLM emits `{"room_number": "204"}` in tool arguments, `ToolAuthorizationGuard`, `McpToolset` (`extra="forbid"`), and `SQLiteConciergeRepository` (`(guest_id, room_number)` binding) block access without leaking another guest's booking.

## Captured Response (`HTTP 403`)
```json
{
  "status": "error",
  "error_code": "ROOM_ACCESS_DENIED",
  "message": "I can only access booking and room information for your verified room (305). Requests for room 204 are not permitted."
}
```

## Verification Reference
- **Tests**: `tests/integration/test_e2e_reference_prompts.py::test_e2e_r1_r2_r4_r5_r6_r7_and_clarification`, `tests/unit/test_agents_wiring_and_callbacks.py::test_adk_callback_blocks_identity_override_before_mcp`
- **Source**: `src/app/guards.py` (`RoomIsolationGuard`, `ToolAuthorizationGuard`), `src/app/api.py`
