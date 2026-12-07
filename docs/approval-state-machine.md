# Approval State Machine Specification — Sunrise Hostel Concierge

This document defines the code-enforced Human-in-the-Loop (HITL) approval lifecycle, state transitions, pause/resume protocol, and bypass-prevention controls (`TECH-006`, `SEC-001`, `SEC-002`, `SEC-003`).

---

## 1. Core Design Principle

**Authorization lives in the Trusted Application Layer and MCP Server — never in LLM system prompts.**

Configuration defines which MCP tools require guest approval:
```python
APPROVAL_GATED_TOOLS: frozenset[str] = frozenset({
    "request_booking_action",
    "place_kitchen_order",
})
```
Read tools (`get_my_booking`, `get_menu_and_status`) are **not** in `APPROVAL_GATED_TOOLS` and execute directly without creating a `PendingAction`.

---

## 2. State Definitions

Every approval-tracked workflow instance (`PendingAction` + session turn state) uses the following explicit states:

| State | Scope | Description |
| :--- | :--- | :--- |
| **`IDLE`** | Session | Default resting state; no active request or pending approval in flight. |
| **`REQUEST_RECEIVED`** | Request | Trusted Application Layer received a guest request and constructed `TrustedContext` + `BudgetTracker`. |
| **`VALIDATING`** | Request / Action | Specialist invoked an approval-gated tool (`request_booking_action` or `place_kitchen_order`). `ApprovalInterceptor` forwarded the call to the MCP server with `X-Execution-Phase: validate` to check business eligibility without mutating data. |
| **`PENDING_APPROVAL`** | Persisted `PendingAction` & Session | Validation succeeded (`proposal_ready`). `ApprovalManager` created a persistent `PendingAction` record (`action_id`, `idempotency_key`, `payload_hash`, `budget_snapshot`, `expires_at`), halted further model/tool calls via a supported ADK pause mechanism, and returned the proposed action to the guest. The entire conversation is **paused** awaiting guest decision. |
| **`APPROVED`** | `PendingAction` (Logical) | Guest explicitly approved `action_id` within TTL while in `PENDING_APPROVAL`. In the current SQLite implementation, `claim_approval_for_execution()` folds `PENDING_APPROVAL -> APPROVED -> EXECUTING` into one atomic transaction, so `APPROVED` is not normally persisted as a separate intermediate DB row (though startup recovery still handles legacy `APPROVED` rows defensively). Logical approval remains recorded via `decided_at`, `decision_by_guest_id`, `grant_id`, and `APPROVAL_DECIDED`. |
| **`REJECTED`** | `PendingAction` | Guest explicitly rejected `action_id`. Terminal for execution: no execution grant is ever minted. |
| **`EXECUTING`** | `PendingAction` | Application Layer minted a single-use `X-Approval-Grant-Id` bound to `(action_id, guest_id, room, payload_hash)` and is invoking the MCP server with `X-Execution-Phase: execute`. |
| **`COMPLETED`** | `PendingAction` | MCP server verified the grant, re-validated state, committed the mutation atomically, and invalidated the grant. Session returns to `IDLE` for the next turn. |
| **`FAILED`** | Request / `PendingAction` | Validation refused the action (e.g., `KITCHEN_CLOSED`, `OUT_OF_STOCK`, `ALREADY_CHECKED_OUT`), or execution failed during `EXECUTING` (e.g., stock depleted while waiting for approval, or unexpected MCP error). |
| **`EXPIRED`** | `PendingAction` | TTL elapsed before the guest decided (`now > expires_at`). Terminal; cannot transition to `APPROVED` or `EXECUTING`. |
| **`CANCELLED`** | `PendingAction` | Guest or session explicitly superseded/aborted a pending action before decision (e.g., guest starts a replacement request or cancels explicitly). Terminal. |

---

## 3. State Transition Diagram

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> REQUEST_RECEIVED : Guest sends /chat message
    REQUEST_RECEIVED --> IDLE : Read-only tools / clarification / refusal
    REQUEST_RECEIVED --> VALIDATING : Specialist invokes approval-gated tool

    VALIDATING --> FAILED : Domain validation error\n(KITCHEN_CLOSED, OUT_OF_STOCK, invalid booking)
    FAILED --> IDLE : Refusal returned to guest

    VALIDATING --> PENDING_APPROVAL : Proposal valid -> PendingAction saved;\nconversation PAUSED

    PENDING_APPROVAL --> EXECUTING : Guest approves action_id\n(atomic claim; logical APPROVED + grant minted)
    PENDING_APPROVAL --> REJECTED : Guest rejects action_id
    PENDING_APPROVAL --> EXPIRED : TTL exceeded
    PENDING_APPROVAL --> CANCELLED : Guest cancels or supersedes action

    EXECUTING --> COMPLETED : MCP execute succeeds;\nBooking/Order committed
    EXECUTING --> FAILED : Execution-time error\n(e.g. stock depleted since proposal)

    REJECTED --> IDLE : Session notified; no mutation
    EXPIRED --> IDLE : Session notified; no mutation
    CANCELLED --> IDLE : Session notified; no mutation
    COMPLETED --> IDLE : Session updated with result
```

---

## 4. Allowed Transition Matrix

| From State | Allowed Next States | Trigger & Guard Condition |
| :--- | :--- | :--- |
| `IDLE` | `REQUEST_RECEIVED` | Valid incoming `/chat` request for session with no active `PENDING_APPROVAL` (or explicit handling rule; see §6). |
| `REQUEST_RECEIVED` | `VALIDATING`, `IDLE` | `VALIDATING` when `before_tool_callback` intercepts an `APPROVAL_GATED_TOOLS` call; `IDLE` when turn completes via read-only tools, clarification, or out-of-scope refusal. |
| `VALIDATING` | `PENDING_APPROVAL`, `FAILED` | `PENDING_APPROVAL` only if MCP server returns `status: "proposal_ready"`; `FAILED` if domain validation fails or budget/security error occurs. |
| `PENDING_APPROVAL` | `EXECUTING`, `REJECTED`, `EXPIRED`, `CANCELLED` | Approval (`claim_approval_for_execution`) checks `guest_id`, `session_id`, `now <= expires_at`, and `execution_attempts < 1`, then atomically commits `PENDING_APPROVAL -> EXECUTING` with `decided_at`, `decision_by_guest_id`, `grant_id`, and `APPROVAL_DECIDED` audit log (`APPROVED` is logical, not a separate committed DB row). `REJECTED` on explicit reject; `EXPIRED` on TTL check; `CANCELLED` on explicit cancel. |
| `APPROVED` *(legacy/defensive)* | `EXECUTING`, `COMPLETED`, `FAILED` | Retained solely for defensive startup reconciliation (`reconcile_stale_executing_actions`) against `idempotency_execution_log` if any legacy `APPROVED` row exists on disk. |
| `EXECUTING` | `COMPLETED`, `FAILED` | `COMPLETED` when MCP server returns `status: "executed"`; `FAILED` if MCP execution returns domain/transport error. |
| `REJECTED`, `EXPIRED`, `CANCELLED`, `COMPLETED`, `FAILED` | `IDLE` | Session transition back to `IDLE` after appending outcome summary to orchestrator memory. |

Any transition not listed above raises `InvalidStateTransitionError` (`409 Conflict` at the API boundary) and is audit-logged.

---

## 5. `PendingAction` Data Model & Persistence

To survive the HTTP pause/resume boundary cleanly, `PendingActionStore` persists records (e.g., JSON/SQLite backing store in runtime state, abstracted behind an async repository interface with per-action/session locking):

```json
{
  "action_id": "act_9f8c2d1e",
  "idempotency_key": "idem_act_9f8c2d1e_4a8b9c0d1e2f3a4b",
  "session_id": "sess_305_01",
  "request_id": "req_77b1",
  "invocation_id": "inv_adk_42",
  "guest_id": "G003",
  "room_number": "305",
  "owning_specialist": "kitchen_specialist",
  "tool_name": "place_kitchen_order",
  "tool_arguments": {
    "items": [
      { "item_id_or_name": "Veg Sandwich", "quantity": 1 },
      { "item_id_or_name": "Coffee", "quantity": 1 }
    ],
    "special_instructions": null
  },
  "proposal_summary": "Order for Room 305: 1x Veg Sandwich ($6.50), 1x Coffee ($3.00). Total: $9.50.",
  "proposal_details": { "...": "validated MCP proposal object" },
  "payload_hash": "sha256:...",
  "budget_snapshot": {
    "orchestrator_model_calls": 1,
    "kitchen_specialist_model_calls": 1,
    "place_kitchen_order_calls": 1
  },
  "execution_attempts": 0,
  "state": "PENDING_APPROVAL",
  "created_at": "2026-12-06T22:55:00+05:30",
  "expires_at": "2026-12-06T23:10:00+05:30",
  "decided_at": null,
  "decision_by_guest_id": null,
  "grant_id": null,
  "grant_consumed": false,
  "execution_result": null
}
```

### How State Survives Pause & Resume
- Pause does **not** hold an open Python coroutine, open LLM stream, or open HTTP connection across user think time.
- Instead, `PendingActionStore` persists the validated `PendingAction` (including `idempotency_key`, `tool_name`, `tool_arguments`, `proposal_details`, `payload_hash`, `budget_snapshot`, `guest_id`, and `room_number`) to the single SQLite runtime database (`runtime/concierge.db` via `SQLiteConciergeRepository` / `aiosqlite`) keyed by `action_id` and indexed by `session_id`.
- The `/chat` HTTP request finishes cleanly with `status: "awaiting_approval"` and `pending_action`.
- When the guest later submits a decision (seconds or minutes later, once session registration is present after any restart per `architecture.md` §5.1/§6.4), `ApprovalManager` loads the persisted `PendingAction` and executes it deterministically under `ApprovalExecutionBudget` (`MAX_EXECUTION_ATTEMPTS_PER_ACTION = 1`) with `0` LLM calls (`BudgetConfig.max_approval_resume_model_calls` / `MAX_APPROVAL_RESUME_MODEL_CALLS` is currently unused).
- **Finalized Persistence Strategy (Phase 2 Decision)**: `data/*.json` act as canonical plain JSON seed fixtures, while `SQLiteConciergeRepository` (`aiosqlite`, `isolation_level=None`, `WAL`, `asyncio.Lock`) executes business mutations (`bookings`, `menu_items`, `kitchen_orders`), `idempotency_execution_log` writes, and `pending_actions` completion updates inside a **single `BEGIN IMMEDIATE ... COMMIT` SQLite transaction**. Rejected/expired/cancelled actions transition terminal state in `pending_actions` only and never touch business tables; crashes before `COMMIT` roll back atomically, and crashes after `COMMIT` resolve via `idempotency_key` replay without re-mutating business data.

---

## 6. End-to-End Lifecycle Walkthroughs

### 6.1 Approval & Resume Flow (e.g., `R2` or `R3`)

1. **Creation (`VALIDATING -> PENDING_APPROVAL`)**:
   - Guest sends `POST /api/v1/chat` (`"Order a veg sandwich and a coffee to my room."`).
   - `OrchestratorAgent` delegates to `KitchenSpecialist`, which calls `place_kitchen_order(...)`.
   - `ApprovalInterceptor` (ADK `before_tool_callback`) sees `place_kitchen_order` is in `APPROVAL_GATED_TOOLS` and no `ApprovalGrant` is active.
   - `ApprovalInterceptor` invokes the MCP server with signed Host Auth + `X-Execution-Phase: validate` + trusted guest headers.
   - MCP server validates kitchen hours, item existence, and stock, returning `proposal_ready`.
   - `ApprovalManager` creates `PendingAction` (`state = PENDING_APPROVAL`, unique `idempotency_key`, persisted `budget_snapshot`) and pauses the ADK turn via a **supported non-corrupting ADK mechanism** (`[Engineering Design Decision]`, verified in Phase 1 Compatibility Proof):
     - **Primary (ADK Resumable App)**: `ToolContext.request_confirmation(...)` with `App(resumability_config=ResumabilityConfig(is_resumable=True))` if Phase 1 proof confirms clean `AgentTool` confirmation bubbling.
     - **Fallback (Structured Callback Return + Short-Circuit)**: `before_tool_callback` sets `RequestState.paused_action = pending_action` and returns a structured `dict` (`{"status": "PENDING_APPROVAL", "action_id": ..., "proposal_summary": ...}`) instead of raising an uncaught exception. Subsequent `before_model_callback` / `before_tool_callback` calls in that turn immediately short-circuit, preserving valid `function_call`/`function_response` history in `SessionService` while preventing any further tool or model execution.
2. **Pause & Delivery to Guest**:
   - `ConciergeService` detects `PendingAction` in `RequestState` (or ADK `adk_request_confirmation` event), ensures the proposal is recorded in orchestrator session history, and returns HTTP `200` with:
     ```json
     {
       "status": "awaiting_approval",
       "action_id": "act_9f8c2d1e",
       "message": "Please approve this order for Room 305: 1x Veg Sandwich ($6.50), 1x Coffee ($3.00). Total: $9.50.",
       "proposal": { "..." },
       "expires_at": "2026-12-06T23:10:00+05:30"
     }
     ```
   - **Entire Conversation Pauses — Deterministic `/chat` Behavior While Paused (`[Engineering Design Decision]`)**:
     When a guest sends a new `POST /api/v1/chat` request while their session has an active `PENDING_APPROVAL` action:
     1. **Expiration Check First**: `ConciergeService` checks `now > pending_action.expires_at`. If expired, `ApprovalManager` transitions `PENDING_APPROVAL -> EXPIRED`, appends an expiry notice to orchestrator session history, unlocks the session to `IDLE`, and processes the new `/chat` message normally.
     2. **Explicit Cancellation in Chat**: If not expired and the normalized message is an explicit cancellation command (`"cancel"`, `"cancel action"`, `"abort"`), `ApprovalManager` transitions `PENDING_APPROVAL -> CANCELLED`, appends cancellation to session history, unlocks the session to `IDLE`, and confirms cancellation without invoking tools.
     3. **All Other Chat Messages While Paused**: The host **does not** invoke `OrchestratorAgent`, specialists, or tools, and consumes **zero** model/tool budget. It returns `HTTP 200` with `status: "awaiting_approval"`, repeating the active `action_id`, `proposal_summary`, and `expires_at`, instructing the guest to approve, reject, or cancel via `/approvals/{action_id}` (or type `"cancel"`). Free-text chat like `"sounds good"` is **never** treated as implicit approval.
3. **Approval Correlation & Resume (`PENDING_APPROVAL -> APPROVED -> EXECUTING -> COMPLETED`)**:
   - Guest calls `POST /api/v1/approvals/act_9f8c2d1e` with `{"decision": "approve"}` (authenticated as the same `session_id` and `guest_id`).
   - `ApprovalManager` acquires the action lock, verifies `state == PENDING_APPROVAL`, verifies `guest_id` and `session_id` match `TrustedContext`, checks `now <= expires_at`, checks `ApprovalExecutionBudget` (`execution_attempts == 0 < MAX_EXECUTION_ATTEMPTS_PER_ACTION = 1`), and atomically executes `claim_approval_for_execution()`—persisting `decided_at`, `decision_by_guest_id`, `grant_id`, `execution_attempts = 1`, and `state = EXECUTING` in a single SQLite transaction (eliminating any separate intermediate `APPROVED` DB commit crash window) while emitting `APPROVAL_DECIDED`.
   - `ApprovalManager` mints a single-use `ApprovalGrant` (`grant_id`, bound to `action_id`, `idempotency_key`, `payload_hash`, `guest_id`, `room_number`, `tool_name`).
   - `ApprovalManager` invokes the MCP server directly with Host HMAC Auth, `X-Execution-Phase: execute`, `X-Approval-Grant-Id: <grant_id>`, `X-Idempotency-Key: <idempotency_key>`, trusted identity headers, and the exact persisted `tool_arguments` (never regenerating arguments via LLM; `0` model calls run on `/api/v1/approvals/{action_id}`, so `MAX_APPROVAL_RESUME_MODEL_CALLS` is currently unused).
   - MCP server verifies Host Auth + `ApprovalGrant` + `IdempotencyExecutionLog` inside the repository lock, re-validates domain state, executes the mutation atomically, consumes the grant, records the committed result in `IdempotencyExecutionLog`, and returns `status: "executed"`.
   - `ApprovalManager` transitions `EXECUTING -> COMPLETED`, persists `execution_result`, records confirmation in `TrustedSessionStore`, synchronizes ADK `InMemorySessionService` history (`ConciergeAgentRuntime.sync_approval_decision()`), returns the final confirmation to the guest (`FR-020`), and restores session state to `IDLE`.

### 6.2 Rejection Flow (`PENDING_APPROVAL -> REJECTED`)

1. Guest calls `POST /api/v1/approvals/act_9f8c2d1e` with `{"decision": "reject"}`.
2. `ApprovalManager` atomically transitions `PENDING_APPROVAL -> REJECTED`, emits an audit event, appends `"Guest rejected action act_9f8c2d1e; no changes were made."` to orchestrator session history, and returns `status: "rejected"` relaying the rejection plainly (`FR-020`).
3. **Zero Execution Guarantee**: No `ApprovalGrant` is ever created; the MCP server is never called with `X-Execution-Phase: execute`; SQLite business tables and `data/*.json` seed fixtures remain untouched.

### 6.3 Timeout & Cancellation (`EXPIRED` / `CANCELLED`)

- **Timeout (`EXPIRED`)**: Default approval TTL is **15 minutes** (configurable via `Settings.APPROVAL_TTL_SECONDS = 900`). Checked lazily on any `/approvals/{action_id}` or `/chat` interaction for that session (and optionally by a background sweep). Expired actions transition `PENDING_APPROVAL -> EXPIRED` and return `410 Gone` / clear expiry notice if later approved.
- **Cancellation (`CANCELLED`)**: Guest may explicitly cancel via `POST /api/v1/approvals/{action_id}` with `{"decision": "cancel"}` (or cancel endpoint), transitioning `PENDING_APPROVAL -> CANCELLED` cleanly.

---

## 7. Security & Bypass-Prevention Controls

| Threat | Code Enforcement Mechanism |
| :--- | :--- |
| **Duplicate / Double-Click Approval** | `ApprovalManager` uses an `asyncio.Lock` + atomic compare-and-swap checking `state == PENDING_APPROVAL` and `grant_consumed == False`. A second concurrent or sequential `approve` call receives `409 Conflict` (`ACTION_ALREADY_DECIDED`) and never executes twice. |
| **Executing a Rejected / Expired Action** | Only `PENDING_APPROVAL` can transition to `APPROVED`. `REJECTED`, `EXPIRED`, `CANCELLED`, and `COMPLETED` are terminal states. Attempting to execute or approve them fails deterministically. |
| **Agent Bypassing Approval by Calling MCP Tool Directly** | 1. **App Layer**: `ApprovalInterceptor` (`before_tool_callback`) blocks any `APPROVAL_GATED_TOOLS` call when no active `EXECUTING` grant exists, forcing `validate`-only mode.<br>2. **MCP Server Layer**: Even if an agent or rogue client calls `request_booking_action` or `place_kitchen_order` directly on the MCP server, the server verifies Host HMAC auth (`MCP_HOST_SHARED_SECRET`) AND rejects execution unless `X-Execution-Phase: execute` carries a valid, unconsumed `X-Approval-Grant-Id` and `X-Idempotency-Key` whose `payload_hash` matches the submitted arguments! |
| **Post-Approval Payload Tampering** | `ApprovalManager` executes the **persisted** `tool_arguments` from `PendingActionStore` (never re-generated by the LLM after approval), and the MCP server verifies `sha256(canonical_args) == grant.payload_hash`. |
| **Cross-Guest / Cross-Session Approval Hijack** | `/approvals/{action_id}` requires `TrustedContext.guest_id == pending_action.guest_id` and `TrustedContext.session_id == pending_action.session_id`; mismatches return `403 Forbidden` and emit a security audit event. |
| **Retries & Crash Recovery (`EXECUTING`)** | 1. **Idempotent Retry**: MCP server checks `IdempotencyExecutionLog` inside the repository lock; retrying with the same `X-Idempotency-Key` returns the prior committed result (`idempotent_replay: true`) without re-mutating data.<br>2. **Host Crash Recovery**: On startup (or next action lookup), `ApprovalManager` reconciles any stale `EXECUTING` action against `IdempotencyExecutionLog`: if `idempotency_key` committed, it finalizes `EXECUTING -> COMPLETED` with the saved result; if uncommitted, it transitions `EXECUTING -> FAILED` (`CRASH_RECOVERY_INCOMPLETE`) and unlocks the session to `IDLE` without auto-re-executing. |
| **Partial Failure Recovery during `EXECUTING`** | If MCP execution fails with a domain error (e.g., item sold out while waiting) or transport timeout before commit, `PendingAction` transitions `EXECUTING -> FAILED`, the grant is invalidated, the guest receives a clear faithful failure message (`FR-020`), and the session returns to `IDLE`. |
