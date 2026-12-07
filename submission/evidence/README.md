# Reference Prompt Evidence (`R1`–`R7`)

This directory contains captured execution traces for all seven reference prompts (`R1`–`R7`) executed as the authenticated guest in Room `305` (`guest_id: "G003"`, `Rohan Kapoor`).

## Execution Classification
- **Captured Traces (`R1`–`R7` below)**: Produced deterministically offline by executing the full application stack (`FastAPI -> ConciergeAgentRuntime -> ADK Runner / AgentTool -> McpToolset (HMAC Streamable HTTP) -> MCPServer -> SQLiteConciergeRepository`) with `DeterministicConciergeLlm` (`BaseLlm`) model stubs and a fixed `Asia/Kolkata` clock (`2026-12-07 08:30 IST`). All 7 reference prompt flows plus the `2026-12-08` `R2` format-recovery and `R3` kitchen-closed loop-prevention cases execute in [tests/integration/test_e2e_reference_prompts.py](../../tests/integration/test_e2e_reference_prompts.py), part of the **`68 passed, 0 failed, 0 skipped`** automated regression suite.
- **Live Gemini Status**:
  - **Pre-fix live `R1`**: Passed interactively against live Gemini `gemini-3.5-flash-lite` before the latest `Asia/Kolkata` clock injection, retry deduplication, MCP schema description, and audit telemetry fixes.
  - **Post-fix live `R1`–`R7` (`R2`–`R7` in particular)**: **Not executed yet** against live Gemini after the latest updates. Do not treat the offline traces below as post-fix live Gemini verification; run `.\.venv\Scripts\python.exe -m src.app.api` locally with `.env` (`GOOGLE_API_KEY`) to capture live responses.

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
