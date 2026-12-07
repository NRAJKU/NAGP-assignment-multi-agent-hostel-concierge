# Reference Prompt Evidence (`R1`–`R7`)

This directory contains captured execution traces for all seven reference prompts (`R1`–`R7`) executed as the authenticated guest (`guest_id: "G003"`, Room `305`).

## Evidence File Inventory & Execution Classification
- **Deterministic Offline Reference Prompt Traces ([R1](R1_booking_lookup.md)–[R7](R7_out_of_scope_refusal.md))**:
  - Files: [R1_booking_lookup.md](R1_booking_lookup.md), [R2_checkout_approval.md](R2_checkout_approval.md), [R3_kitchen_order_approval.md](R3_kitchen_order_approval.md), [R4_multi_turn_memory.md](R4_multi_turn_memory.md), [R5_dual_specialist_breakfast.md](R5_dual_specialist_breakfast.md), [R6_cross_room_blocked.md](R6_cross_room_blocked.md), and [R7_out_of_scope_refusal.md](R7_out_of_scope_refusal.md).
  - Provenance: Produced deterministically offline by executing the full application stack (`FastAPI -> ConciergeAgentRuntime -> ADK Runner / AgentTool -> McpToolset (HMAC Streamable HTTP) -> MCPServer -> SQLiteConciergeRepository`) with `DeterministicConciergeLlm` (`BaseLlm`) model stubs and a fixed `Asia/Kolkata` clock (`2026-12-07 08:30 IST`). All 7 reference prompt flows plus `2026-12-08` `R2` format recovery, `R3` kitchen-closed loop prevention, and parallel `R5` checkout proposal + `07:00`/`breakfast` synthesis (`test_e2e_r5_parallel_checkout_proposal_and_breakfast_check`) execute in [tests/integration/test_e2e_reference_prompts.py](../../tests/integration/test_e2e_reference_prompts.py), part of the **`71 passed, 0 failed, 0 skipped`** automated regression suite (`35.45s`, `49` ADK deprecation warnings).
- **Live Gemini Audit Telemetry Evidence ([live-execution-report.md](live-execution-report.md))**:
  - File: [live-execution-report.md](live-execution-report.md) — sanitized summary extracted directly from `logs/audit.jsonl` (103 events) and read-only `runtime/concierge.db` state, with session IDs, request IDs, action IDs, tool arguments/outcomes, and timestamps.
  - **Pre-`R5`-fix live runs (`R1`–`R4`, initial `R5`)**: Live `R1`–`R4` (`sess_45ad0b426efc`, `sess_391f70a62b3a`, `live-r4-session`) passed interactively prior to the `R5` parallel-specialist fix, and `live-r5-session` (`req_8ef0c1cac335` / `act_c196a0d7218b`) exposed parallel read suppression. Separate post-fix live re-runs of `R1`–`R4` were **not** re-executed.
  - **Post-`R5`-fix live runs (`R5`–`R7`)**: Post-fix telemetry confirms `R5` (`live-r5-retest-02`, `req_4c212d10bd5a` invoking `get_menu_and_status(check_time="07:00", meal_category="breakfast")` + `get_my_booking` + `request_booking_action` -> `act_596e77643504` `awaiting_approval`), `R6` (`live-r6-session`, `req_303ba196f606` blocked Room `204` with `0` specialist/MCP calls), and `R7` (`live-r7-session`, `req_f980982ee0ae` refused with `0` specialist/MCP calls).
- **Important Distinction**: Deterministic `R1`–`R7` files (`R1_*.md`–`R7_*.md`) verify reproducible code paths using offline model stubs with full captured HTTP/tool traces, whereas [live-execution-report.md](live-execution-report.md) documents real `gemini-3.5-flash-lite` server telemetry from `logs/audit.jsonl` (audit logs do not contain full conversational HTTP transcripts).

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
