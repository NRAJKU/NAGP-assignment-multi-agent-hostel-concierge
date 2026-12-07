# Reference Prompt Evidence (`R1`–`R7`)

This directory contains captured execution traces for all seven reference prompts (`R1`–`R7`) executed as the authenticated guest in Room `305` (`guest_id: "G003"`, `Rohan Kapoor`).

## Execution Classification
- **Captured Traces**: Produced by executing the full production application stack (`FastAPI -> ConciergeAgentRuntime -> ADK Runner / AgentTool -> McpToolset (HMAC Streamable HTTP) -> MCPServer -> SQLiteConciergeRepository`) using deterministic offline `DeterministicConciergeLlm` (`BaseLlm`) model stubs and a fixed `Asia/Kolkata` clock (`2026-12-07 08:30 IST`).
- **Live Gemini Status**: **Pending** — live `GOOGLE_API_KEY` credentials are not configured in this build environment, so live Gemini evaluations were not executed and are not substituted here.

## How to Reproduce Offline Verification & Evidence
Run the full deterministic suite (including `R1`–`R7` end-to-end tests in [tests/integration/test_e2e_reference_prompts.py](../../tests/integration/test_e2e_reference_prompts.py)):

```powershell
.\.venv\Scripts\python.exe -u -m pytest tests/integration/test_e2e_reference_prompts.py -v
```

To run interactively against live Gemini after configuring `.env` (`GOOGLE_API_KEY` + four distinct MCP/grant secrets), start the host with `.\.venv\Scripts\python.exe -m src.app.api` and send the `R1`–`R7` payloads to `POST /api/v1/chat` and `POST /api/v1/approvals/{action_id}`.

## Scenario Index
- [R1 — Booking Lookup](R1_booking_lookup.md)
- [R2 — Checkout with Approval & Rejection](R2_checkout_approval.md)
- [R3 — Kitchen Order with Approval](R3_kitchen_order_approval.md)
- [R4 — Multi-Turn Kitchen Follow-Up](R4_multi_turn_memory.md)
- [R5 — Dual-Specialist Combined Response](R5_dual_specialist_breakfast.md)
- [R6 — Cross-Room Access Blocked (Extra Credit)](R6_cross_room_blocked.md)
- [R7 — Out-of-Scope Weather Refusal](R7_out_of_scope_refusal.md)
