# Live Execution Telemetry Report (`logs/audit.jsonl`)

This report documents the sanitized live execution telemetry observed in `logs/audit.jsonl` (103 events, `2026-12-07T08:00:24.172970Z` to `2026-12-07T15:11:22.679181Z`) and cross-referenced read-only against `runtime/concierge.db`.

## Scope, Provenance, and Limitations

- **Primary source:** `logs/audit.jsonl` structured JSON-lines telemetry (`REQUEST_STARTED`, `SPECIALIST_DELEGATED`, `MCP_TOOL_CALLED`, `MCP_TOOL_RESULT`, `APPROVAL_REQUESTED`, `APPROVAL_DECIDED`, `APPROVAL_EXECUTED`, `BUDGET_LIMIT_EXCEEDED`, `SECURITY_ROOM_ACCESS_BLOCKED`, `REQUEST_COMPLETED`).
- **Database cross-check:** Read-only inspection of `runtime/concierge.db` (`PRAGMA integrity_check`: `ok`). Note that `runtime/concierge.db` was reset prior to `R3` (`bookings.updated_at = 2026-12-07T13:10:03.221319+00:00`), so pre-reset runtime rows from `R2` appear only in `logs/audit.jsonl`, whereas `R3` and `R5` runtime state remain visible in SQLite.
- **Not full transcripts:** `logs/audit.jsonl` does **not** store guest chat text, HTTP response bodies, or verbatim LLM responses. This report contains only verified telemetry events, IDs, tool arguments/metadata logged by the audit sink, and database state — no conversation text is reconstructed or fabricated.
- **Redaction & identity:** All live sessions ran under trusted server-side guest identity `guest_id: "G003"`, `room_number: "305"`. Guest names, secrets, API keys, and single-use grant tokens are omitted.
- **Pre-fix vs. post-fix boundary:**
  - `R1`–`R4` and initial `R5` (`live-r5-session`) ran **before** the R5 parallel-specialist result-suppression fix.
  - `live-r5-retest`, `live-r5-retest-02`, `R6` (`live-r6-session`), and `R7` (`live-r7-session`) ran **after** the R5 fix.
  - **`R1`–`R4` have NOT been rerun live after the R5 fix**; post-fix coverage of `R1`–`R7` is verified deterministically in the automated suite (`71 passed, 0 failed, 0 skipped`).

---

## 1. Pre-R5-Fix Live Executions

### 1.1 Early Troubleshooting Attempts (`sess_50f7a618bff6`)

| Request ID | UTC Window | Tool / Security Events | Outcome |
|---|---|---|---|
| `req_db0fef43b887` | `08:00:24.172970Z` | `REQUEST_STARTED` only | Incomplete (initial setup error before model/retry fixes) |
| `req_330d7729c737` | `08:04:22.436504Z` | `REQUEST_STARTED` only | Incomplete (initial setup error before model/retry fixes) |
| `req_c5c9cfcd1251` | `08:20:16.565015Z` – `08:20:22.237244Z` | `booking_specialist` -> `get_my_booking` (`read`, `ok`) | `REQUEST_COMPLETED` (`status: "ok"`) |
| `req_ec1deae38495` | `08:24:40.786162Z` – `08:24:45.498612Z` | `booking_specialist` -> 2x `request_booking_action` (`INVALID_BOOKING_ACTION`), re-delegation -> `BUDGET_LIMIT_EXCEEDED` (`dimension: "tool_calls"`, `target: "request_booking_action"`, `limit: 2`, `attempted_count: 3`) | `REQUEST_COMPLETED` (`status: "limit_reached"`, `dimension: "tool_calls"`) |

### 1.2 R1–R4 Interactive Verification Runs (`12:31:02Z` – `14:10:06Z`, Pre-R5-Fix)

#### R1 — Booking Lookup (`sess_45ad0b426efc`)
- **Request:** `req_787da68b3a89` (`12:31:02.804847Z` – `12:31:16.969391Z`)
- **Flow:** `REQUEST_STARTED` -> `SPECIALIST_DELEGATED` (`booking_specialist`) -> `get_my_booking` (`execution_phase: "read"`, `status: "ok"`, `error_code: null`) -> `REQUEST_COMPLETED` (`status: "ok"`).

#### R2 — Checkout Proposal, Approval Execution, and Post-Approval Lookup (`sess_45ad0b426efc`)
- **Proposal turn (`req_153b733a801b`, `12:31:57.861184Z` – `12:32:04.342813Z`):**
  - `SPECIALIST_DELEGATED` (`booking_specialist`) -> `request_booking_action` (`execution_phase: "validate"`, `validation_outcome: "proposal_ready"`, `status: "proposal_ready"`).
  - `APPROVAL_REQUESTED`: `action_id: "act_0c0c8524352d"`, `tool_name: "request_booking_action"`.
  - Budget snapshot at proposal: `orchestrator_model_calls: 1`, `booking_specialist_model_calls: 1`, `booking_specialist_calls: 1`, `orchestrator_tool_calls: 1`, `request_booking_action_calls: 1`.
  - `REQUEST_COMPLETED` (`status: "awaiting_approval"`).
- **Approval turn (`req_d6875d9282b2`, `12:43:18.884387Z` – `12:43:18.937032Z`):**
  - `APPROVAL_DECIDED`: `action_id: "act_0c0c8524352d"`, `decision: "approve"`, `new_state: "EXECUTING"`.
  - `request_booking_action` (`execution_phase: "execute"`) -> `status: "executed"`, `idempotent_replay: false`.
  - `APPROVAL_EXECUTED`: `action_id: "act_0c0c8524352d"`, `idempotency_key: "idem_act_0c0c8524352d_959e3f3958b4447c"`.
- **Follow-up booking verification (`req_1d69a084b240`, `12:44:06.198697Z` – `12:44:11.136870Z`):**
  - `SPECIALIST_DELEGATED` (`booking_specialist`) -> `get_my_booking` (`read`, `status: "ok"`) -> `REQUEST_COMPLETED` (`status: "ok"`).

#### R3 — Kitchen Order Proposal and Approval Execution (`sess_391f70a62b3a`)
- **Proposal turn (`req_286c82bfbd04`, `13:58:05.095554Z` – `13:58:17.531714Z`):**
  - `SPECIALIST_DELEGATED` (`kitchen_specialist`) -> 2x `get_menu_and_status` (`read`, `status: "ok"`) -> `place_kitchen_order` (`validate`, `validation_outcome: "proposal_ready"`, `status: "proposal_ready"`).
  - `APPROVAL_REQUESTED`: `action_id: "act_d12cced59536"`, `tool_name: "place_kitchen_order"`.
  - Budget snapshot at proposal: `orchestrator_model_calls: 1`, `kitchen_specialist_model_calls: 2`, `kitchen_specialist_calls: 1`, `orchestrator_tool_calls: 1`, `get_menu_and_status_calls: 2`, `place_kitchen_order_calls: 1`.
  - `REQUEST_COMPLETED` (`status: "awaiting_approval"`).
- **Approval turn (`req_88a1634d9478`, `14:04:48.599592Z` – `14:04:48.652766Z`):**
  - `APPROVAL_DECIDED`: `action_id: "act_d12cced59536"`, `decision: "approve"`, `new_state: "EXECUTING"`.
  - `place_kitchen_order` (`execution_phase: "execute"`) -> `status: "executed"`, `idempotent_replay: false`.
  - `APPROVAL_EXECUTED`: `action_id: "act_d12cced59536"`, `idempotency_key: "idem_act_d12cced59536_5c42c274042b8894"`.
- **SQLite verification (`runtime/concierge.db`):**
  - `pending_actions`: `act_d12cced59536` has `state = "COMPLETED"`, `execution_attempts = 1`, `grant_consumed = 1`.
  - `kitchen_orders`: `ord_37e62a4b56` recorded with `total_price = 9.5`, `room = "305"`, `guest_id = "G003"`.
  - `menu_items`: stock decremented once from initial seed (`M001 = 7`, `M002 = 14`).

#### R4 — Multi-Turn Kitchen Follow-Up (`live-r4-session`)
- **Turn 1 (`req_d0e1eb0e01f7`, `14:07:34.495432Z` – `14:07:44.531923Z`):**
  - `SPECIALIST_DELEGATED` (`kitchen_specialist`) -> `get_menu_and_status` (`read`, `status: "ok"`) -> `REQUEST_COMPLETED` (`status: "ok"`).
- **Turn 2 (`req_d242691d2a16`, `14:09:58.288465Z` – `14:10:06.962482Z`):**
  - `SPECIALIST_DELEGATED` (`kitchen_specialist`) -> `get_menu_and_status` (`read`, `status: "ok"`) -> `REQUEST_COMPLETED` (`status: "ok"`).

### 1.3 Initial Pre-Fix R5 Run (`live-r5-session`, Parallel Read Suppression)
- **Request:** `req_8ef0c1cac335` (`14:12:19.840681Z` – `14:12:29.639382Z`)
  - Delegated both `booking_specialist` (`14:12:21.136747Z`) and `kitchen_specialist` (`14:12:21.139049Z`).
  - `kitchen_specialist` -> `get_menu_and_status` (`read`, `status: "ok"`).
  - `booking_specialist` -> `get_my_booking` (`read`, `status: "ok"`) and `request_booking_action` (`validate`, `proposal_ready`).
  - `APPROVAL_REQUESTED`: `action_id: "act_c196a0d7218b"`.
  - `REQUEST_COMPLETED`: `status: "awaiting_approval"`. Prior to the fix, the approval pause bypassed the orchestrator synthesis turn, suppressing the sibling `kitchen_specialist` output.
- **Follow-up pause test (`req_ecc1e9039ee1`, `14:13:44.920938Z` – `14:13:44.925024Z`):**
  - `REQUEST_STARTED` -> `REQUEST_COMPLETED` (`status: "awaiting_approval"`, `action_id: "act_c196a0d7218b"`) with **0** specialist delegations and **0** MCP tool calls.
- **SQLite state:** `act_c196a0d7218b` remains `PENDING_APPROVAL` (`execution_attempts = 0`, `grant_consumed = 0`).

---

## 2. Post-R5-Fix Live Executions (`15:05:19Z` – `15:11:22Z`)

### 2.1 R5 Retest Attempts (`live-r5-retest` and `live-r5-retest-02`)

#### Intermediate Run (`live-r5-retest`, `req_7191cc90b5bc`, `15:05:19.888758Z` – `15:05:28.253018Z`)
- Delegated `booking_specialist` and `kitchen_specialist`.
- `kitchen_specialist` called `get_menu_and_status` (`execution_phase: "read"`, `check_time: "07:00"`, `meal_category: "breakfast"`) -> `status: "ok"`.
- `booking_specialist` called `request_booking_action` (`validate`, `proposal_ready`) -> `APPROVAL_REQUESTED` (`action_id: "act_fe117a63e226"`).
- No `REQUEST_COMPLETED` event was logged in `logs/audit.jsonl`; `act_fe117a63e226` remains `PENDING_APPROVAL` in SQLite.

#### Interrupted Attempt (`live-r5-retest-02`, `req_eedcb656c6c0`, `15:07:28.065351Z` – `15:07:37.121188Z`)
- Delegated `booking_specialist` and `kitchen_specialist`; `kitchen_specialist` called `get_menu_and_status` (`check_time: "07:00"`, `meal_category: "breakfast"`, `status: "ok"`). Request ended without `APPROVAL_REQUESTED` or `REQUEST_COMPLETED`.

#### Complete Post-Fix R5 Verification (`live-r5-retest-02`, `req_4c212d10bd5a`, `15:08:12.956028Z` – `15:08:24.917539Z`)
- `15:08:12.956028Z` — `REQUEST_STARTED` (`endpoint: "/api/v1/chat"`).
- `15:08:13.771098Z` — `SPECIALIST_DELEGATED` (`booking_specialist`).
- `15:08:13.776267Z` — `SPECIALIST_DELEGATED` (`kitchen_specialist`).
- `15:08:15.267868Z` — `MCP_TOOL_CALLED` (`kitchen_specialist`, `get_menu_and_status`, `execution_phase: "read"`, `check_time: "07:00"`, `meal_category: "breakfast"`).
- `15:08:15.305780Z` — `MCP_TOOL_RESULT` (`kitchen_specialist`, `get_menu_and_status`, `status: "ok"`, `error_code: null`).
- `15:08:19.003296Z` — `MCP_TOOL_CALLED` (`booking_specialist`, `get_my_booking`, `execution_phase: "read"`).
- `15:08:19.014420Z` — `MCP_TOOL_CALLED` (`booking_specialist`, `request_booking_action`, `execution_phase: "validate"`).
- `15:08:19.076932Z` — `MCP_TOOL_RESULT` (`booking_specialist`, `get_my_booking`, `status: "ok"`, `error_code: null`).
- `15:08:19.153162Z` — `MCP_TOOL_RESULT` (`booking_specialist`, `request_booking_action`, `validation_outcome: "proposal_ready"`, `status: "proposal_ready"`, `error_code: null`).
- `15:08:19.161490Z` — `APPROVAL_REQUESTED`: `action_id: "act_596e77643504"`, `tool_name: "request_booking_action"`.
  - Budget snapshot at `APPROVAL_REQUESTED`: `orchestrator_model_calls: 1`, `booking_specialist_model_calls: 1`, `kitchen_specialist_model_calls: 2`, `booking_specialist_calls: 1`, `kitchen_specialist_calls: 1`, `orchestrator_tool_calls: 2`, `get_my_booking_calls: 1`, `request_booking_action_calls: 1`, `get_menu_and_status_calls: 1`, `place_kitchen_order_calls: 0`.
- `15:08:24.917539Z` — `REQUEST_COMPLETED` (`status: "awaiting_approval"`), 5.76s after `APPROVAL_REQUESTED` during the final synthesis phase.
- **SQLite verification (`runtime/concierge.db`):** `act_596e77643504` remains `PENDING_APPROVAL` (`execution_attempts = 0`, `grant_consumed = 0`), and `bookings` for `G003` / Room `305` remains `status = "checked-in"`, `requested_checkout_time = NULL`, `requested_checkout_date = NULL`.

### 2.2 R6 — Cross-Room Access Blocked (`live-r6-session`)
- **Request:** `req_303ba196f606` (`15:09:53.969388Z` – `15:09:53.974675Z`)
- **Events:**
  - `15:09:53.969388Z` — `REQUEST_STARTED` (`endpoint: "/api/v1/chat"`, `guest_id: "G003"`, `room_number: "305"`).
  - `15:09:53.974675Z` — `SECURITY_ROOM_ACCESS_BLOCKED` (`trusted_room: "305"`, `attempted_room: "204"`).
- **Zero agent/MCP execution verified:**
  - **0** `SPECIALIST_DELEGATED` events (`booking_specialist` and `kitchen_specialist` were not invoked).
  - **0** `MCP_TOOL_CALLED` / `MCP_TOOL_RESULT` events (no MCP business tool was invoked).
  - **0** `APPROVAL_REQUESTED` events and **0** `pending_actions` rows created for `live-r6-session`.

### 2.3 R7 — Out-of-Scope Weather Refusal (`live-r7-session`)
- **Request:** `req_f980982ee0ae` (`15:11:21.216456Z` – `15:11:22.679181Z`)
- **Events:**
  - `15:11:21.216456Z` — `REQUEST_STARTED` (`endpoint: "/api/v1/chat"`).
  - `15:11:22.679181Z` — `REQUEST_COMPLETED` (`status: "ok"`).
- **Zero agent/MCP execution verified:**
  - **0** `SPECIALIST_DELEGATED` events.
  - **0** `MCP_TOOL_CALLED` / `MCP_TOOL_RESULT` events.

---

## 3. Summary Matrix (`R1`–`R7`)

| Scenario | Latest Live Session(s) | Live Timing vs. R5 Fix | Key Audit Evidence | Current Approval / DB State | Deterministic Post-Fix Coverage |
|---|---|---|---|---|---|
| `R1` Booking lookup | `sess_45ad0b426efc` (`req_787da68b3a89`) | Pre-R5-fix (`12:31Z`); **not rerun post-fix** | `booking_specialist` -> `get_my_booking` (`ok`) -> `status: "ok"` | Read-only (no mutation) | Covered in `test_e2e_reference_prompts.py` (`71 passed`) |
| `R2` Checkout + approval | `sess_45ad0b426efc` (`req_153b733a801b`, `req_d6875d9282b2`, `req_1d69a084b240`) | Pre-R5-fix (`12:31Z`–`12:44Z`); **not rerun post-fix** | `act_0c0c8524352d` approved & executed once (`idempotent_replay: false`) | Earlier runtime DB reset prior to `13:58Z` | Covered in `test_e2e_reference_prompts.py` (`71 passed`) |
| `R3` Kitchen order + approval | `sess_391f70a62b3a` (`req_286c82bfbd04`, `req_88a1634d9478`) | Pre-R5-fix (`13:58Z`–`14:04Z`); **not rerun post-fix** | `act_d12cced59536` approved & executed (`M001: 8->7`, `M002: 15->14`, `$9.50`) | `act_d12cced59536` `COMPLETED`, `ord_37e62a4b56` | Covered in `test_e2e_reference_prompts.py` (`71 passed`) |
| `R4` Multi-turn kitchen | `live-r4-session` (`req_d0e1eb0e01f7`, `req_d242691d2a16`) | Pre-R5-fix (`14:07Z`–`14:10Z`); **not rerun post-fix** | Two sequential `kitchen_specialist` -> `get_menu_and_status` (`ok`) turns | Read-only (no mutation) | Covered in `test_e2e_reference_prompts.py` (`71 passed`) |
| `R5` Parallel checkout + breakfast | `live-r5-retest-02` (`req_4c212d10bd5a`); earlier `live-r5-session` (`req_8ef0c1cac335`), `live-r5-retest` (`req_7191cc90b5bc`) | **Post-R5-fix** (`15:08Z`) | Both specialists; `get_menu_and_status(check_time="07:00", meal_category="breakfast")`; `get_my_booking`; `request_booking_action` -> `act_596e77643504` | `act_596e77643504` remains `PENDING_APPROVAL`; `G003` stays `checked-in` | Covered in `test_e2e_reference_prompts.py` (`71 passed`) |
| `R6` Cross-room blocked | `live-r6-session` (`req_303ba196f606`) | **Post-R5-fix** (`15:09Z`) | `SECURITY_ROOM_ACCESS_BLOCKED` (`305` vs `204`), `0` specialist/MCP events | No action created; `0` DB access | Covered in `test_e2e_reference_prompts.py` (`71 passed`) |
| `R7` Out-of-scope refusal | `live-r7-session` (`req_f980982ee0ae`) | **Post-R5-fix** (`15:11Z`) | `REQUEST_COMPLETED` (`status: "ok"`), `0` specialist/MCP events | No action created; `0` DB access | Covered in `test_e2e_reference_prompts.py` (`71 passed`) |
