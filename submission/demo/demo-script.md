# Demo Script — Sunrise Hostel Concierge (3:30 Target, 3–4 Minutes)

- Target duration: **3 minutes 30 seconds** (within the assignment's 3–4 minute requirement).
- Target output path: `submission/demo/sunrise-hostel-concierge-demo.mp4`

---

## Segment 1 — Introduction & Architecture Setup (0:00 – 0:30)
- **Visual**: Terminal showing `README.md` architecture diagram / active `.\.venv\Scripts\python.exe -m src.app.api` server log (`Uvicorn running on http://127.0.0.1:8000`) + `/ready` returning `db_ok: true`.
- **Narration**:
  "This is Sunrise Hostel Concierge, built with Google ADK, MCP Streamable HTTP, and FastAPI. The orchestrator holds guest session history and delegates domain work to two stateless specialists—BookingSpecialist and KitchenSpecialist—each bound to two MCP tools via per-specialist allow-lists and HMAC credentials. Guest identity comes strictly from the server's TrustedContext for Room 305, never from prompts or model tool arguments."

## Segment 2 — Demo A: `R3` Kitchen Order with HITL Approval Pause & Resume (0:30 – 1:45)
- **Visual**: Split PowerShell terminal calling `POST /api/v1/sessions` (`demo-live-1`), then `POST /api/v1/chat` with `"Order a veg sandwich and a coffee to my room."`, and inspecting `runtime/concierge.db` stock before and after approval.
- **Narration & Actions**:
  1. Create session `demo-live-1` (`G003`, Room `305`).
  2. Send `R3` prompt to `POST /api/v1/chat`. Highlight the response: `status: "awaiting_approval"`, returned `action_id`, item breakdown (`1x Veg Sandwich`, `1x Coffee`, total `$9.50`, allergens `dairy, gluten`), and `budget_snapshot`.
  3. Query SQLite (`SELECT item_id, name, stock FROM menu_items WHERE item_id IN ('M001','M002')`) to show stock is still `8` and `15`—zero mutation happened during validation (`X-Execution-Phase: validate`).
  4. Send another `/chat` message (`"go ahead"`) to show the conversation stays paused without consuming model or tool budgets.
  5. Call `POST /api/v1/approvals/<action_id>` with `{"session_id": "demo-live-1", "decision": "approve"}`. Show `status: "completed"`, `order_id`, and re-query SQLite confirming stock decremented once (`M001: 7`, `M002: 14`).

## Segment 3 — Demo B: `R5` Both Specialists Invoked & Unified Output (1:45 – 2:35)
- **Visual**: Send `POST /api/v1/chat` (`session_id: "demo-live-2"`) with `"I check out at 7 am tomorrow, can I get breakfast ready?"`, plus server audit logs side by side.
- **Narration & Actions**:
  1. Show the server logs emitting two separate `SPECIALIST_DELEGATED` events (`booking_specialist`, then `kitchen_specialist`), plus `get_my_booking` and `get_menu_and_status(check_time="07:00", meal_category="breakfast")`.
  2. Point out `budget_snapshot` in the HTTP response (`booking_specialist_calls: 1`, `kitchen_specialist_calls: 1`, `orchestrator_tool_calls: 2`) and the single merged guest-facing response covering Room `305` checkout eligibility plus breakfast availability starting at `07:00`—with zero guesses or unrequested mutations.

## Segment 4 — Demo C: Execution Budget Limit Halting a Loop Cleanly (2:35 – 3:20)
- **Visual**: Run the tightened budget demonstration (`MAX_CALLS_GET_MY_BOOKING=1`) showing `test_e2e_adk_budget_exceeded_returns_limit_reached_over_http` (or live server configured with tight cap) terminating cleanly with `status: "limit_reached"`.
- **Narration & Actions**:
  1. Show `BudgetTracker` running inside ADK `before_model_callback` and `before_tool_callback`.
  2. Trigger the capped request; highlight the clean `HTTP 200` / `status: "limit_reached"`, `error_code: "BUDGET_EXCEEDED"`, `dimension: "tool_calls"`, `budget_snapshot.get_my_booking_calls: 1`, and the `BUDGET_LIMIT_EXCEEDED` audit event.
  3. Point out `_repair_incomplete_session_history` keeping ADK session history valid even after mid-turn cancellation.

## Segment 5 — Closing Summary (3:20 – 3:40)
- **Visual**: Repository layout (`src/agents/`, `src/app/`, `src/mcp_server/`, `src/domain/`, `submission/`) and final passing pytest summary (`68 passed, 0 failed, 0 skipped`).
- **Narration**:
  "To recap: tool allow-lists, human approval pause/resume with single-use grants, execution budgets with duplicate-retry blocking, Asia/Kolkata date grounding, and Room 305 trusted identity isolation are all enforced deterministically in Python code outside the prompts. Thank you."
