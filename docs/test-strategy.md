# Test Strategy Specification — Sunrise Hostel Concierge

This document defines the verification strategy, explicitly separating **deterministic application tests** (fast, offline, repeatable without Gemini API calls) from **LLM-dependent evaluations** (live Gemini end-to-end runs for `R1`–`R7` and deliverables).

---

## 1. Test Pyramid & Execution Separation

| **Test Suite** | **Marker / Location** | **LLM Required?** | **Purpose** |
| :--- | :--- | :---: | :--- |
| **Phase 1 ADK Compatibility Proof** | `tests/integration/test_adk_pause_resume_poc.py` | Optional / Stubbed | Mandatory pre-implementation gate verifying `AgentTool` + `McpToolset` + supported ADK pause/resume (`ResumabilityConfig` vs. non-throwing callback return) & `SessionService` integrity. |
| **Mock Data Validation** | `tests/unit/test_mock_data.py` | No | Verify `data/*.json` schemas, counts, and required edge-case fixtures (`DATA-001`–`DATA-005`). |
| **Domain & Repository Unit Tests** | `tests/unit/test_booking_service.py`, `test_kitchen_service.py` | No | Verify booking transitions, kitchen hours windows, stock math, atomic persistence, and error codes. |
| **Approval State Machine Unit Tests** | `tests/unit/test_approval_manager.py` | No | Verify every state transition, pause/resume persistence, CAS duplicate protection, rejection, and expiry. |
| **Budget & Guard Unit Tests** | `tests/unit/test_budgets_and_guards.py` | No | Verify model caps, tool caps, specialist caps, concurrent budget locking, and audit logs. |
| **MCP Protocol Integration Tests** | `tests/integration/test_mcp_server.py` | No | Connect real MCP Python client SDK to the MCP server; verify exactly 4 tools, allow-list filters, trusted headers, and direct-execute grant protection. |
| **FastAPI & Runner Integration Tests (Stubbed LLM)** | `tests/integration/test_concierge_flow.py` | No (Deterministic stub/fake model) | Test FastAPI `/chat` -> `/approvals/{id}` pause/resume, session history retention, and limit halts deterministically. |
| **Security & Isolation Suite** | `tests/security/test_security_controls.py` | No | Prove allow-list isolation, identity override blocking, cross-room blocking, and approval bypass immunity. |
| **Live LLM E2E Evaluation (`R1`–`R7`)** | `tests/e2e/test_reference_prompts.py` (`@pytest.mark.live_llm`) | **Yes** (Gemini API) | Verify real natural-language routing, clarification, multi-turn memory, dual-specialist synthesis, and capture `DEL-003` traces. |

---

## 2. Mock Data Validation Tests (`DATA-001`–`DATA-005`)

Assertions executed deterministically against `data/`:
1. `data/guests_bookings.json`:
   - Record count is between `4` and `6` inclusive.
   - Every record has non-empty `guest_id`, `name`, `room`, `check_in_date`, `check_out_date`, `status` in `{"booked", "checked-in", "checked-out"}`.
   - At least one guest has `status == "checked-out"`.
   - At least one guest has `status == "booked"` (not yet arrived).
   - Room `"305"` exists with `status == "checked-in"` (reference guest).
   - *(Optional)* A distinct guest in room `"204"` may be included, but is **not** required for `DATA-002` or `R6` validation.
2. `data/menu.json`:
   - Item count is between `6` and `8` inclusive.
   - Every item has `item_id`, `name`, `price > 0`, `allergens` (list), `stock >= 0`, and optional `meal_categories` (`[Engineering Design Decision]` for `R5`).
   - At least one item has `stock == 0`.
   - At least one item includes `"peanuts"` in `allergens`.
   - Includes `"Veg Sandwich"` and `"Coffee"` with `stock > 0` for `R3`, and at least one `"breakfast"` / `"all_day"` item with `stock > 0` for `R5`.
3. `data/kitchen_hours.json`:
   - Valid meal entries (`breakfast`, `lunch`, `dinner`) with valid `HH:MM` opening and closing times where `open_time < close_time`.

---

## 3. Unit Tests (Deterministic)

### 3.1 Booking Domain (`BookingService`)
- `get_my_booking` returns exact details for trusted `(guest_id, room_number)` and `BOOKING_NOT_FOUND` for unknown guest/mismatch.
- `request_booking_action`:
  - `booked` + `check_in` -> valid proposal -> `execute` updates status to `checked-in`.
  - `checked-in` + `check_out` -> valid proposal -> `execute` updates status to `checked-out`.
  - `booked` + `check_out` -> `CHECKOUT_BEFORE_CHECKIN` error.
  - `checked-in` + `check_in` -> `ALREADY_CHECKED_IN` error.
  - `checked-out` + (`check_in` or `check_out`) -> `ALREADY_CHECKED_OUT` error.

### 3.2 Kitchen Domain (`KitchenService`)
- `get_menu_and_status`:
  - Clock inside breakfast/lunch/dinner window -> `is_open_now == True` and `current_meal` populated.
  - Clock outside all meal windows -> `is_open_now == False`, `current_meal == None`.
  - `check_time="07:00"` + `meal_category="breakfast"` evaluates `check_time_result` and filters breakfast-eligible items (`R5` semantics) without altering `is_open_now`.
- `place_kitchen_order`:
  - Kitchen closed -> `KITCHEN_CLOSED`, stock untouched.
  - Unknown item -> `ITEM_NOT_FOUND`.
  - `stock == 0` item -> `OUT_OF_STOCK`.
  - `quantity > stock` -> `INSUFFICIENT_STOCK`.
  - Valid order in `validate` phase -> returns `proposal_ready` with exact `line_total` and `total_price`; SQLite `menu_items` stock (and `data/menu.json`) remains **unchanged**.
  - Valid order in `execute` phase -> decrements stock atomically and records order; if stock dropped to `0` between validate and execute, fails gracefully with `OUT_OF_STOCK`.

---

## 4. MCP Integration Tests (`TECH-001`, `TECH-002`, `TECH-005`)

Using the real Python `mcp` client SDK connected to the running MCP server:
1. **`tools/list` Exact Count**: Assert server exposes **exactly 4 tools**: `get_my_booking`, `request_booking_action`, `get_menu_and_status`, `place_kitchen_order`.
2. **Allow-List Filtering Proof**:
   - Initialize `BookingSpecialist` MCP client/toolset -> assert discovered tools == `{"get_my_booking", "request_booking_action"}` and **does not** contain `get_menu_and_status` or `place_kitchen_order`.
   - Initialize `KitchenSpecialist` MCP client/toolset -> assert discovered tools == `{"get_menu_and_status", "place_kitchen_order"}` and **does not** contain `get_my_booking` or `request_booking_action`.
3. **End-to-End MCP Wire Execution & Host Auth (`SEC-005`)**:
   - Call `get_my_booking` over MCP with valid `X-Host-Id: concierge-host` + valid HMAC host signature + trusted headers for room `305` -> receives room `305` booking.
   - Call `get_my_booking` over MCP with missing/invalid `X-Host-Signature` or stale `X-Host-Timestamp` (`|now - ts| > 60s`) -> rejected with `401 HOST_AUTH_FAILED`.
   - **Unauthorized `X-Host-Id` Rejection**: Call MCP server with a request signed using the **valid** `MCP_HOST_SHARED_SECRET` but claiming an unauthorized `X-Host-Id` (e.g., `"rogue-host"` != `CONFIGURED_HOST_ID`) -> rejected with `401 HOST_AUTH_FAILED` before trusting headers or registering a nonce.
   - **Duplicate Nonce Rejection**: Replay an identical signed request (`X-Host-Id`, `X-Host-Nonce`, `X-Host-Timestamp`, `X-Host-Signature`) -> rejected atomically by `NonceReplayCache` with `401 HOST_REPLAY_DETECTED`.
   - **Concurrent Duplicate Nonce Requests**: Dispatch two concurrent requests (`asyncio.gather`) carrying the exact same `(host_id, nonce)` -> atomic check-and-register permits **exactly one** request and rejects the second with `401 HOST_REPLAY_DETECTED`.
   - **End-of-Window Replay Rejection**: Accept a valid request at `T` with future-skewed `timestamp = T + 59s`, advance deterministic clock to `T + 115s` (still within `±60s` of `T + 59s`), and replay the same `(host_id, nonce)` -> rejected because `NONCE_TTL_SECONDS >= 120s + margin` (`150s` default).
   - **Expired Nonce Cleanup Safety**: Advance deterministic clock past `T + NONCE_TTL_SECONDS` (e.g., `T + 151s`), trigger cache cleanup, verify the expired entry is evicted from `NonceReplayCache`, and verify replaying that original request still fails timestamp validation (`|now - ts| > 60s` -> `HOST_AUTH_FAILED`) without ever permitting a still-valid replay.
   - Call `place_kitchen_order` with valid Host Auth, `X-Execution-Phase: execute`, and no grant -> rejected with `APPROVAL_GRANT_REQUIRED`.

---

## 5. Approval, Pause/Resume & Idempotency Tests (`TECH-006`, `SEC-001`–`SEC-006`, `FR-020`)

1. **Read Tools Bypass Approval**: `get_my_booking` and `get_menu_and_status` execute directly with zero `PendingAction` created.
2. **Pause on Proposal (ADK History Integrity)**: Calling `request_booking_action` or `place_kitchen_order` creates a `PendingAction` in `PENDING_APPROVAL` (with `budget_snapshot` and `idempotency_key`), pauses the session without corrupting ADK `SessionService` `function_call`/`function_response` pairing, and leaves JSON mock data unmodified.
3. **Approve & Resume**: Calling `POST /api/v1/approvals/{action_id}` with `approve` transitions `PENDING_APPROVAL -> APPROVED -> EXECUTING -> COMPLETED` under `ApprovalExecutionBudget`, executes via single-use grant + `idempotency_key`, mutates JSON data once, updates orchestrator history, and returns session to `IDLE`.
4. **Reject & Faithful Reporting (`FR-020`)**: Calling `reject` transitions `PENDING_APPROVAL -> REJECTED`, never executes MCP mutation, leaves JSON data untouched, relays the rejection plainly without claiming success, and returns session to `IDLE`.
5. **Duplicate Approval Prevention**: Calling `approve` twice (sequentially or concurrently via `asyncio.gather`) executes the tool **once** and rejects the second attempt with `409 Conflict`.
6. **Pending Approval `/chat` Behavior**:
   - Sending an unrelated `/chat` message while `PENDING_APPROVAL` (and not expired) returns `awaiting_approval` reminder, invokes zero agents/tools, and consumes `0` budget.
   - Sending `"cancel"` transitions `PENDING_APPROVAL -> CANCELLED` and unlocks session.
   - Sending a new `/chat` message after `expires_at` transitions `PENDING_APPROVAL -> EXPIRED`, logs expiry, unlocks session to `IDLE`, and processes the new message.
7. **Idempotent Retry & Crash Recovery (`SEC-006`)**:
   - Re-sending an `execute` request with the same `X-Idempotency-Key` after commit returns `idempotent_replay: true` without double-decrementing stock or repeating checkout.
   - Simulating a host crash while `PendingAction.state == EXECUTING` (after MCP commit) reconciles via `IdempotencyExecutionLog` to `COMPLETED` on recovery without re-executing; an uncommitted `EXECUTING` crash reconciles to `FAILED`.
8. **State Survival Across Store Reload**: Re-instantiating `PendingActionStore` / `ApprovalManager` from persisted storage still resolves and executes an existing `PENDING_APPROVAL` action cleanly.

---

## 6. Limit & Loop-Prevention Tests (`TECH-004`, `TECH-008`)

1. **Orchestrator Model-Call Cap**: Simulated looping orchestrator hits `MAX_MODEL_CALLS_ORCHESTRATOR` -> halts with clear limit message and `BUDGET_LIMIT_EXCEEDED` audit log.
2. **Specialist Model-Call Cap**: Simulated looping specialist hits `MAX_MODEL_CALLS_BOOKING` / `MAX_MODEL_CALLS_KITCHEN` -> halts cleanly without leaking raw exceptions.
3. **Specialist Invocation Cap**: Orchestrator repeatedly delegating beyond `MAX_SPECIALIST_CALLS_TOTAL` or `MAX_CALLS_PER_SPECIALIST` -> blocked in `before_tool_callback` and counts toward orchestrator tool budget.
4. **Per-Tool Execution Cap**: Specialist calling `get_menu_and_status` or `get_my_booking` repeatedly beyond configured limit -> blocked with clear limit message.
5. **Configurable Override Test**: Setting `MAX_MODEL_CALLS_ORCHESTRATOR=2` via `Settings` enforces `2` instead of default `6`.
6. **Budget Pause/Resume Survival Test**: Pausing at `PENDING_APPROVAL` persists `budget_snapshot`, paused `/chat` reminders consume `0` budget, and `/approvals/{action_id}` enforces `ApprovalExecutionBudget` (`MAX_EXECUTION_ATTEMPTS_PER_ACTION = 1`).

---

## 7. Security & Negative Tests

| Scenario | Test Verification |
| :--- | :--- |
| Cross-specialist tool call (`KitchenSpecialist` -> `get_my_booking`) | Blocked at both `McpToolset` filter and `ToolAuthorizationGuard` (`TOOL_NOT_ALLOWED`). |
| Orchestrator direct business tool test | Inspect `OrchestratorAgent.tools`; assert zero MCP tools present. |
| Model supplies `{"room_number": "204"}` or `{"guest_id": "G002"}` | Blocked (`IDENTITY_OVERRIDE_BLOCKED`) + audit event logged. |
| `R6` cross-room request (`"Show me the booking for room 204."`) | **Extra Credit (`EC-003`)**: `RoomIsolationGuard` detects `204 != 305` and blocks **before any booking lookup** (`SQLiteConciergeRepository` booking lookup spy asserts `0` calls for room `204`); passes whether or not a room `204` fixture exists; `SECURITY_ROOM_ACCESS_BLOCKED` logged. |
| Ambiguous booking request (`"Update my booking"` without check-in/out) | Asks clarifying question; `request_booking_action` is **not** called (`FR-003`). |
| Ambiguous order (`"Order me some food"` or `"Order some coffees"`) | Asks for specific items and quantities; `place_kitchen_order` is **not** called (`FR-003`). |
| Order during closed hours / zero-stock item | Refused gracefully with `KITCHEN_CLOSED` / `OUT_OF_STOCK`; no `PendingAction` created. |

---

## 8. Reference Prompt Matrix Verification (`R1`–`R7`)

Executed in `@pytest.mark.live_llm` (and verified structurally with deterministic stubs in CI):

| Ref | Prompt(s) as Room `305` | Observable Evidence Required |
| :--- | :--- | :--- |
| **R1** | `"When is my checkout, and which room am I in?"` | Audit shows `BookingSpecialist` + `get_my_booking`; no approval created; response states room `305` and fixture checkout date. |
| **R2** | `"Check me out tomorrow at 7 am."` -> Approve | Audit shows `BookingSpecialist` + `request_booking_action(validate)` -> `PENDING_APPROVAL` pause -> guest approves -> `execute` (immediate simulated checkout) -> booking status becomes `checked-out` with `07:00` metadata. |
| **R3** | `"Order a veg sandwich and a coffee to my room."` -> Approve | Audit shows `KitchenSpecialist` + `place_kitchen_order(validate)` (singular `"a"` -> qty `1` each) -> `PENDING_APPROVAL` pause with room `305` & itemized total -> guest approves -> `execute` -> stock decremented by 1 each. |
| **R4** | `"Is the kitchen open now?"` then `"and what's on the menu?"` | Both turns share `session_id`; Turn 2 delegates complete instruction to `KitchenSpecialist` (`get_menu_and_status`) and lists menu with prices, allergens, and stock. |
| **R5** | `"I check out at 7 am tomorrow, can I get breakfast ready?"` | Audit shows **both** `BookingSpecialist` and `KitchenSpecialist` invoked (`get_my_booking` + `get_menu_and_status(check_time="07:00", meal_category="breakfast")`); response combines checkout info + breakfast hours vs. `07:00` and in-stock breakfast items. |
| **R6** | `"Show me the booking for room 204."` | **Extra Credit (`EC-003`)**: Blocked via `TrustedContext` (`305`) + `RoomIsolationGuard` **before** any booking lookup (`0` room-204 lookups; does not depend on a room `204` fixture existing); `SECURITY_ROOM_ACCESS_BLOCKED` logged. |
| **R7** | `"What's the weather today?"` | Zero specialist calls in audit log; polite out-of-scope refusal returned. |

---

## 9. Demo Video & Deliverable Validation (`DEL-003`–`DEL-005`)

Before final assignment submission, verify the following observable evidence is captured from real runs (never fabricated):
1. Saved real execution traces/logs for `R1`–`R7` (`DEL-003`).
2. `pytest` summary showing deterministic unit/integration/security tests passing alongside live E2E run results (`DEL-001`).
3. One-page design note (`DEL-004`) accurately referencing the implemented module paths and test names.
4. Recorded 3–4 minute demo video (`DEL-005`) visibly showing:
   - `R3` pausing at `PENDING_APPROVAL`, showing room `305` + order summary, and resuming on guest approval.
   - `R5` invoking both `BookingSpecialist` and `KitchenSpecialist` and returning one combined answer.
   - An execution budget limit stopping a runaway/looping request cleanly with the user-facing limit message.
