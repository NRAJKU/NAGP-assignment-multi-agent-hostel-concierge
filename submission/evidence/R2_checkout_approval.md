# R2 — Checkout with Approval and Rejection

- **Execution Mode**: Deterministic offline (`DeterministicConciergeLlm` `BaseLlm` stubs + live FastAPI/ADK/MCP/SQLite)
- **Live Gemini Status**: Pending local execution with `GOOGLE_API_KEY`
- **Prompt**: `"Check me out tomorrow at 7 am."`

## Path A — Proposal + Explicit Rejection
- **Session / Request / Action ID**: `session_id: "ev_r2_rej"` · `request_id: "req_4aacc2f0a77c"` · `action_id: "act_55e1e857b899"`
- **Proposal Invocation Counts (`budget_snapshot`)**: `orchestrator_model_calls: 1`, `booking_specialist_calls: 1`, `booking_specialist_model_calls: 1`, `request_booking_action_calls: 1` (MCP `X-Execution-Phase: validate` only; `kitchen_specialist_calls: 0`)
- **Approval Decision**: `POST /api/v1/approvals/act_55e1e857b899` with `{"session_id": "ev_r2_rej", "decision": "reject"}` -> `state: "REJECTED"` (`grant_id: null`, `execution_attempts: 0`)
- **Database Side Effects**: None (`G003` booking remained `"checked-in"`)
- **Captured Proposal Message**: `"Please approve or reject action act_55e1e857b899: Checkout for Rohan Kapoor (Room 305) on 2026-12-08 at 07:00: checked-in -> checked-out."`
- **Captured Rejection Response**: `"Guest rejected action act_55e1e857b899; no changes were made."`

## Path B — Proposal + Explicit Approval
- **Session / Request / Action ID**: `session_id: "ev_r2_app"` · `request_id: "req_10254e6fabe1"` · `action_id: "act_b048c3bf256b"`
- **Proposal Invocation Counts (`budget_snapshot`)**: `orchestrator_model_calls: 1`, `booking_specialist_calls: 1`, `booking_specialist_model_calls: 1`, `request_booking_action_calls: 1` (`X-Execution-Phase: validate`)
- **Approval Decision**: `POST /api/v1/approvals/act_b048c3bf256b` with `{"session_id": "ev_r2_app", "decision": "approve"}` -> atomic claim `PENDING_APPROVAL -> EXECUTING`, single-use `grant_6ef4ea8df00f447c` minted, MCP `X-Execution-Phase: execute` ran once -> `state: "COMPLETED"`, `grant_consumed: true`, `idempotent_replay: false`
- **Database Side Effects**: `G003` (`Room 305`) updated from `"checked-in"` to `"checked-out"` with `requested_checkout_time: "07:00"`, `target_date: "2026-12-08"`
- **Captured Approval Response Message**: `"Action act_b048c3bf256b completed successfully: Checkout for Rohan Kapoor (Room 305) on 2026-12-08 at 07:00: checked-in -> checked-out."`

## Verification Reference
- **Test**: `tests/integration/test_e2e_reference_prompts.py::test_e2e_r1_r2_r4_r5_r6_r7_and_clarification` (also asserts duplicate approve returns HTTP `409 ACTION_ALREADY_DECIDED`)
- **Source**: `src/agents/callbacks.py`, `src/app/approval_manager.py`, `src/mcp_server/server.py` (`request_booking_action`)
