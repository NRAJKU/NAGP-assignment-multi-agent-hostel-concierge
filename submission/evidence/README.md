# Reference Prompt Evidence (`R1`–`R7`)

This directory contains captured execution traces for all seven reference prompts (`R1`–`R7`) executed as the authenticated guest in Room `305` (`guest_id: "G003"`, `Rohan Kapoor`).

## Execution Classification
- **Captured Traces (`R1`–`R7` below)**: Produced deterministically offline by executing the full application stack (`FastAPI -> ConciergeAgentRuntime -> ADK Runner / AgentTool -> McpToolset (HMAC Streamable HTTP) -> MCPServer -> SQLiteConciergeRepository`) with `DeterministicConciergeLlm` (`BaseLlm`) model stubs and a fixed `Asia/Kolkata` clock (`2026-12-07 08:30 IST`). All 7 reference prompt flows plus `2026-12-08` `R2` format recovery, `R3` kitchen-closed loop prevention, and parallel `R5` checkout proposal + `07:00`/`breakfast` synthesis (`test_e2e_r5_parallel_checkout_proposal_and_breakfast_check`) execute in [tests/integration/test_e2e_reference_prompts.py](../../tests/integration/test_e2e_reference_prompts.py), part of the **`71 passed, 0 failed, 0 skipped`** automated regression suite (`35.45s`, `49` ADK deprecation warnings).
- **Live Gemini Status (`gemini-3.5-flash-lite`)**:
  - **Earlier live runs (pre-`R5`-fix)**: Live `R1`–`R4` (`sess_45ad0b426efc`, `sess_391f70a62b3a`, `live-r4-session`) passed interactively, and an initial pre-fix `R5` run (`live-r5-session`) exposed parallel read suppression while creating `act_c196a0d7218b`.
  - **Post-`R5`-fix live runs**: Live audit logs (`logs/audit.jsonl`) confirm `R5` (`live-r5-retest-02` invoking `get_menu_and_status(check_time="07:00", meal_category="breakfast")` + `request_booking_action` -> `act_596e77643504` `awaiting_approval`), `R6` (`live-r6-session` blocked Room `204`), and `R7` (`live-r7-session` refused with `0` tools). Separate post-fix live re-runs of `R1`–`R4` were not re-executed. Do not confuse the deterministic trace files below with live API transcripts.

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
