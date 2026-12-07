# Security & Execution Limits Specification — Sunrise Hostel Concierge

This document defines the code-enforced security boundaries, Host-to-MCP authentication (`SEC-005`), trusted guest/room isolation (`EC-001`–`EC-003`, Extra Credit), tool allow-lists (`TECH-005`), execution authorization (`SEC-001`–`SEC-003`, `SEC-006`), configurable per-request budgets (`TECH-004`, `TECH-008`), and audit logging (`SEC-004`).

---

## 1. Trust Boundaries

```mermaid
flowchart TB
    subgraph Untrusted_Inputs["Untrusted Zone"]
        GuestText["Guest Chat Input\n(Free-form prompt / potential prompt injection)"]
        LLMOutput["LLM Reasoning & Tool Arguments\n(Orchestrator, BookingSpecialist, KitchenSpecialist)"]
    end

    subgraph Trusted_Host["Trusted Zone — Application Host & MCP Server"]
        Auth["Session Auth -> Immutable TrustedContext\n(guest_id, room_number, session_id, request_id)"]
        AllowGuard["ToolAuthorizationGuard\n(Allow-lists + Identity Override Block)"]
        BudgetGuard["BudgetTracker\n(Model, Tool & Specialist Caps)"]
        ApprovalGuard["ApprovalManager & ApprovalGrant\n(Code-enforced HITL + Idempotency)"]
        HostSign["HostAuthSigner\n(HMAC-SHA256 + Timestamp/Nonce)"]
        McpVerify["MCP Server Verifiers\n(Host Auth + Grant + Idempotency + Schema)"]
    end

    GuestText -->|"Validated text only"| LLMOutput
    Auth -->|"Out-of-band ContextVar + HTTP Headers"| AllowGuard
    LLMOutput -->|"Proposed tool call"| AllowGuard
    AllowGuard --> BudgetGuard --> ApprovalGuard --> HostSign --> McpVerify
```

**Core Rule**: Neither guest chat text nor LLM tool-call arguments are ever trusted for identity (`guest_id`, `room_number`), tool authorization, or approval status.

### 1.1 Host-to-MCP Cryptographic Authentication & Replay Protection (`SEC-005`, `[Engineering Design Decision]`)

Loopback connectivity (`127.0.0.1`) and unsigned HTTP headers are **never** trusted alone. For this assignment, a **single configured host identity** is authorized:
- `Settings.CONFIGURED_HOST_ID = "concierge-host"`
- `Settings.MCP_HOST_SHARED_SECRET` = configured HMAC shared secret

Every outbound MCP request from the Trusted Application Host (`McpToolset` `header_provider` or `ApprovalManager` execute client) is signed using `MCP_HOST_SHARED_SECRET`:
- `X-Host-Id`: Authenticated host identity (`CONFIGURED_HOST_ID`, i.e., `"concierge-host"`).
- `X-Host-Timestamp`: UTC epoch seconds (verified within `±Settings.MAX_CLOCK_SKEW_SECONDS`, default `±60s`).
- `X-Host-Nonce`: Cryptographically random unique per-call UUID/nonce.
- `X-Host-Signature`: `HMAC-SHA256` over `canonical(host_id | timestamp | nonce | request_id | guest_id | room_number | execution_phase | grant_id | idempotency_key | tool_name | payload_digest)`.

> **Multi-Host Scope Note**: Supporting multiple host identities in a future multi-tenant/multi-service deployment would require distinct per-host secrets (or an equivalent key/client registry) mapping each `host_id` to its own signing key. Multi-host support is intentionally **not** implemented for this assignment.

**Verification Order, Nonce Retention, Keying, Atomicity & Worker Topology**:
1. **Strict Server Verification Sequence**: Before trusting **any** `X-Trusted-*`, `X-Execution-Phase`, `X-Approval-Grant-Id`, or `X-Idempotency-Key` header, the MCP server must:
   1. Verify `X-Host-Signature` via `hmac.compare_digest` using `MCP_HOST_SHARED_SECRET`.
   2. Compare `X-Host-Id` against `Settings.CONFIGURED_HOST_ID` (`"concierge-host"`) via `hmac.compare_digest` and reject any other host identity (`401 Unauthorized` / `HOST_AUTH_FAILED`).
   3. Verify `|now - timestamp| <= MAX_CLOCK_SKEW_SECONDS` (`±60s`).
   4. Execute atomic `NonceReplayCache.check_and_register(authenticated_host_id, nonce, expires_at)`.
   5. **Only after** steps 1–4 succeed, accept and trust the signed request headers.
2. **Retention Window (`>= 120s` + Safety Margin)**: Because timestamps within `±60s` are accepted, a request with `timestamp = T + 60s` remains timestamp-valid until `T + 120s`. Therefore, `NonceReplayCache` retention **must** satisfy:
   - `NONCE_TTL_SECONDS = 2 * MAX_CLOCK_SKEW_SECONDS + NONCE_SAFETY_MARGIN_SECONDS`
   - Proposed defaults: `MAX_CLOCK_SKEW_SECONDS = 60`, `NONCE_SAFETY_MARGIN_SECONDS = 30`, yielding **`NONCE_TTL_SECONDS = 150`** (minimum enforced invariant: `NONCE_TTL_SECONDS >= 2 * MAX_CLOCK_SKEW_SECONDS`, i.e., `>= 120s`).
   - **Cleanup Invariant**: A cached nonce registered at `registered_at` becomes eligible for cleanup only after `max(registered_at + NONCE_TTL_SECONDS, timestamp + MAX_CLOCK_SKEW_SECONDS + NONCE_SAFETY_MARGIN_SECONDS)`, ensuring cleanup can never evict a nonce while its original timestamp is still valid.
3. **Canonical Nonce Key**: Entries are keyed strictly by **`(authenticated_host_id, nonce)`** (where `authenticated_host_id == CONFIGURED_HOST_ID`), never by `(nonce, timestamp)` or arbitrary request parameters, and checked atomically under lock/transaction so concurrent requests carrying the same nonce can never both be accepted.
4. **Single-Worker vs. Multi-Worker Scope**:
   - **Single-worker local deployment** (`uvicorn --workers 1`, default Task 1 runtime): may use an in-process `asyncio.Lock`-protected `NonceReplayCache`.
   - **Multi-worker / multi-instance deployment**: **must** use a shared replay backend (e.g., SQLite with `BEGIN IMMEDIATE` + `PRIMARY KEY (host_id, nonce)`, or Redis `SET NX EX`) so a replay sent to a different worker is deterministically rejected.

Unsigned, invalidly signed, unauthorized-`X-Host-Id`, stale (`>60s` skew), or replayed-nonce requests fail closed with `401 Unauthorized` (`HOST_AUTH_FAILED` / `HOST_REPLAY_DETECTED`).

---

## 2. Agent-Specific Tool Allow-Lists (`TECH-005`)

Each agent has a strict, non-overlapping allow-list enforced at **two independent layers**:
1. **Discovery Layer**: `McpToolset(tool_filter=...)` exposes only the specialist's allowed tools to its LLM context.
2. **Execution Layer**: `ToolAuthorizationGuard` inside ADK `before_tool_callback` checks `TOOL_ALLOWLISTS[agent_name]` before any tool call runs.

| Agent | Allowed Tools | Explicitly Forbidden |
| :--- | :--- | :--- |
| `orchestrator` | `booking_specialist`, `kitchen_specialist` (`AgentTool` wrappers only) | `get_my_booking`, `request_booking_action`, `get_menu_and_status`, `place_kitchen_order`, direct file access |
| `booking_specialist` | `get_my_booking`, `request_booking_action` | `get_menu_and_status`, `place_kitchen_order`, `booking_specialist`, `kitchen_specialist` |
| `kitchen_specialist` | `get_menu_and_status`, `place_kitchen_order` | `get_my_booking`, `request_booking_action`, `booking_specialist`, `kitchen_specialist` |

Any attempt by an agent to call a non-allow-listed tool raises `ToolAuthorizationError` (`TOOL_NOT_ALLOWED`), aborts the tool call immediately, and writes a `SECURITY_ALLOWLIST_DENIED` audit event.

---

## 3. Guest Identity & Room Isolation (`EC-001`, `EC-002`, `EC-003` — Extra Credit)

> **Classification Note**: Per `Assignment- Band 3.2 plus.pdf`, `TrustedContext` propagation and blocking cross-room requests (`R6`: Room `204`) are **Extra Credit** requirements, implemented here with strict code enforcement.

### 3.1 Immutable `TrustedContext`
Constructed strictly by the FastAPI Host from the authenticated guest session before entering the ADK `Runner`:
```python
@dataclass(frozen=True, slots=True)
class TrustedContext:
    guest_id: str          # e.g., "G003"
    room_number: str       # e.g., "305"
    session_id: str        # Session identifier
    request_id: str        # Unique per HTTP request
    correlation_id: str    # Propagated across logs & MCP headers
```

### 3.2 Propagation, Detection & Cross-Room Blocking (`[Engineering Design Decision]`)
1. **Context Binding**: `TrustedContext` is bound via `contextvars.ContextVar` (and/or explicit invocation metadata) for the active request.
2. **Schema Exclusion**: None of the four MCP tool schemas accept `guest_id`, `room`, or `room_number` (`additionalProperties: false`).
3. **Argument Inspection (`ToolAuthorizationGuard`)**: If a prompt-injected or misbehaving LLM includes `guest_id`, `room`, `room_number`, `execution_phase`, `approval_grant_id`, or `idempotency_key` in tool arguments, the guard immediately blocks the call (`IDENTITY_OVERRIDE_BLOCKED`) and emits a `SECURITY_IDENTITY_OVERRIDE_BLOCKED` audit record.
4. **Two-Layer Room Isolation (`RoomIsolationGuard`) — No Cross-Room Data Retrieval**:
   - **Layer 1 (Structural Data-Access Impossibility)**: `SQLiteConciergeRepository` booking and order lookups (`get_booking_for_trusted_guest(guest_id, room_number)`) accept **only** `(TrustedContext.guest_id, TrustedContext.room_number)`. Room `204`'s record is physically unreachable when logged in as Room `305`.
   - **Layer 2 (Deterministic Pre-Lookup Cross-Room Detection)**: `RoomIsolationGuard` inspects incoming guest text and specialist delegation instructions using a deterministic room-reference pattern (e.g., `\broom\s*(?:#|no\.?|number)?\s*([0-9]{2,4}[a-zA-Z]?)\b`). Whenever an explicit room identifier `R` is detected and `R != TrustedContext.room_number` (e.g., `"204" != "305"` in `R6`, or `"Deliver coffee to room 204"`):
     - Execution short-circuits **before** querying the SQLite `bookings` table or invoking tools for Room `204`.
     - Logs `SECURITY_ROOM_ACCESS_BLOCKED` (`trusted_room="305"`, `attempted_room="204"`).
     - Returns `ROOM_ACCESS_DENIED` politely stating the guest can only access Room `305`.

---

## 4. Approval Enforcement & Tool Execution Authorization

- **Configuration**: `APPROVAL_GATED_TOOLS = {"request_booking_action", "place_kitchen_order"}`.
- **Two-Layer Enforcement**:
  1. `ApprovalInterceptor` in the Application Host prevents execution-phase calls from any agent loop; agent calls to gated tools run only in `X-Execution-Phase: validate` to build a `PendingAction`.
  2. The MCP Server refuses `X-Execution-Phase: execute` unless `X-Approval-Grant-Id` matches a valid, unconsumed, HMAC-verified/store-verified grant issued by `ApprovalManager` for the exact `(guest_id, room_number, tool_name, payload_hash)`.
- See [approval-state-machine.md](approval-state-machine.md) for full transition rules and replay protection.

---

## 5. Configurable Execution Budgets & Loop Protection (`TECH-004`, `TECH-008`)

### 5.1 Budget Scope & Pause/Resume Lifecycle (`[Engineering Design Decision]`)
- **Per-Request `/chat` Budget**: A fresh `BudgetTracker` instance is created at `REQUEST_RECEIVED` for each `/chat` request (`request_id`).
- **Where Counters Live**: Inside `RequestState.budget_tracker` (bound via `ContextVar` / invocation metadata), **never** in global process state and **never** inside LLM prompt context.
- **Survival Across Approval Pauses**:
  - When a `/chat` turn pauses at `PENDING_APPROVAL`, `PendingAction` persists a `budget_snapshot` of all counters consumed during validation (`model_calls`, `specialist_calls`, `tool_calls`).
  - While the session remains paused in `PENDING_APPROVAL`, blocked `/chat` reminders consume **0** model or tool budget.
  - When the guest decides via `POST /api/v1/approvals/{action_id}`, execution runs under **`ApprovalExecutionBudget`** (`src/app/guards.py`):
    - `MAX_EXECUTION_ATTEMPTS_PER_ACTION = 1` (`consume_execute_attempt`, enforced against `PendingAction.execution_attempts`; single MCP `execute` call allowed per approved action so retries never re-mutate).
    - `MAX_APPROVAL_RESUME_MODEL_CALLS` (`consume_resume_model_call` on `ApprovalExecutionBudget`): **configured but currently unused** (`0` LLM calls occur during `/api/v1/approvals/{action_id}` execution because `ApprovalManager.decide_action` dispatches frozen, pre-validated arguments directly over MCP and returns a deterministic confirmation).
    - `0` additional mutating tool calls are permitted on resume.
- **Thread / Async Concurrency Safety**: `BudgetTracker` protects all check-and-increment operations with an `asyncio.Lock` (so parallel tool calls or parallel specialist calls initiated by Gemini in a single turn cannot race past a cap!).

### 5.2 Configurable Default Limits (`Settings`)

**[Recommendation]** Proposed default budgets for Sunrise Hostel Concierge (all configurable via environment variables / `Settings`):

| Budget Dimension | Config Key | Proposed Default | Rationale |
| :--- | :--- | :---: | :--- |
| **Orchestrator model calls / request** | `MAX_MODEL_CALLS_ORCHESTRATOR` | `6` | Allows initial routing, up to 2 specialist rounds + clarification/synthesis, while stopping runaway loops. |
| **BookingSpecialist model calls / request** | `MAX_MODEL_CALLS_BOOKING` | `4` | Sufficient for `get_my_booking` + `request_booking_action` + final summary; stops reflection loops. |
| **KitchenSpecialist model calls / request** | `MAX_MODEL_CALLS_KITCHEN` | `4` | Sufficient for `get_menu_and_status` + `place_kitchen_order` + final summary; stops loops. |
| **Orchestrator specialist invocations / request** | `MAX_SPECIALIST_CALLS_TOTAL` | `4` | Allows multi-specialist requests (`R5` needs 2) plus bounded retry; specialist calls also count against orchestrator tool calls. |
| **Per-specialist cap / request** | `MAX_CALLS_PER_SPECIALIST` | `2` | Prevents orchestrator from repeatedly hammering the same specialist in a loop. |
| **Total orchestrator tool calls / request** | `MAX_TOOL_CALLS_ORCHESTRATOR` | `4` | Equals specialist invocation cap because specialists are the orchestrator's only tools (`TECH-004`). |
| **`get_my_booking` calls / request** | `MAX_CALLS_GET_MY_BOOKING` | `3` | Prevents repeated identical read loops. |
| **`request_booking_action` calls / request** | `MAX_CALLS_REQUEST_BOOKING_ACTION` | `2` | Prevents repeated validation/proposal loops. |
| **`get_menu_and_status` calls / request** | `MAX_CALLS_GET_MENU_AND_STATUS` | `3` | Prevents repeated menu polling loops. |
| **`place_kitchen_order` calls / request** | `MAX_CALLS_PLACE_KITCHEN_ORDER` | `2` | Prevents repeated order validation loops. |
| **Execution attempts / approved action** | `MAX_EXECUTION_ATTEMPTS_PER_ACTION` | `1` | Bounds `/api/v1/approvals/{action_id}` execution attempts via `ApprovalExecutionBudget.consume_execute_attempt` (`[Engineering Design Decision]`). |
| **Model calls on approval resume *(currently unused)*** | `MAX_APPROVAL_RESUME_MODEL_CALLS` | `1` | Defined in `BudgetConfig` / `ApprovalExecutionBudget.consume_resume_model_call` for optional future resume-turn LLM formatting, but **currently unused** (`/api/v1/approvals/{action_id}` executes frozen arguments deterministically with `0` LLM calls). |

### 5.3 Increment Semantics & Limit Exhaustion Behavior
1. **Model Call Cap (`before_model_callback`)**:
   - Before calling the Gemini API for `agent_name`, `BudgetTracker.consume_model_call(agent_name)` atomically checks `count < limit` and increments.
   - If `count >= limit`, it raises `BudgetExceededError(dimension="model_calls", agent=agent_name, limit=limit)` **before** sending the API request.
2. **Specialist / Tool Call Cap (`before_tool_callback`)**:
   - When `OrchestratorAgent` invokes `booking_specialist` or `kitchen_specialist`, `BudgetTracker.consume_tool_call("orchestrator", specialist_name)` increments **both** the orchestrator tool-call counter and the specialist-invocation counter.
   - When a specialist invokes an MCP tool, `BudgetTracker.consume_tool_call(agent_name, tool_name)` atomically checks and increments the per-tool counter.
   - If any cap is reached, `BudgetExceededError` is raised **before** executing the specialist or MCP call.
3. **Clear User-Facing Limit Messages**:
   - `ConciergeService` catches `BudgetExceededError`, logs `BUDGET_LIMIT_EXCEEDED` to `AuditLogger`, aborts the current turn cleanly, and returns HTTP `200` (with `status: "limit_reached"`) or structured error payload containing a polite, clear message:
     - Model cap: *"I paused this request because the reasoning step limit was reached (`{agent_name}`: {limit} model calls). Please rephrase or start a simpler request."*
     - Tool/Specialist cap: *"I stopped processing because the tool execution limit for `{target_name}` ({limit} calls per request) was reached. Please review your request and try again."*

---

## 6. Audit Logging (`SEC-004`)

All security-relevant and operational transitions emit structured JSON log records to `AuditLogger` (e.g., `logs/audit.jsonl` + structured stdout logger):

| Event Type | Trigger | Required Fields |
| :--- | :--- | :--- |
| `REQUEST_STARTED` / `REQUEST_COMPLETED` | Host `/chat` lifecycle | `timestamp`, `request_id`, `correlation_id`, `session_id`, `guest_id`, `room_number`, `status` |
| `SPECIALIST_DELEGATED` | `OrchestratorAgent` invokes `AgentTool` | `request_id`, `specialist_name`, `instruction_preview` |
| `MCP_TOOL_CALLED` / `MCP_TOOL_RESULT` | MCP client -> server call | `request_id`, `agent_name`, `tool_name`, `execution_phase` (`validate`/`execute` via `ApprovalManager`; `read` via non-gated specialist tools), `payload_hash`, `validation_outcome`, `status`, `error_code`, sanitized `error_reason` (no PII/secrets) |
| `DUPLICATE_VALIDATION_BLOCKED` | Identical invalid payload or terminal domain refusal blocked before MCP / re-delegation | `request_id`, `agent_name`, `tool_name`, `payload_hash`, `original_error_code`, `error_reason`, `reason` |
| `APPROVAL_REQUESTED` | `PendingAction` created (`PENDING_APPROVAL`) | `action_id`, `session_id`, `guest_id`, `room_number`, `tool_name`, `payload_hash` |
| `APPROVAL_DECIDED` | Guest approves/rejects/cancels/expires | `action_id`, `decision`, `new_state`, `guest_id` |
| `SECURITY_ALLOWLIST_DENIED` | Agent requests tool outside allow-list | `request_id`, `agent_name`, `tool_name` |
| `SECURITY_IDENTITY_OVERRIDE_BLOCKED` | Model/payload attempts to pass `guest_id`/`room` | `request_id`, `agent_name`, `tool_name`, `rejected_keys` |
| `SECURITY_ROOM_ACCESS_BLOCKED` | Attempt to access another room (e.g., `204`) | `request_id`, `trusted_room`, `attempted_room` |
| `SECURITY_INVALID_GRANT` | Direct/replayed execute without valid grant | `request_id`, `tool_name`, `grant_id` |
| `SECURITY_HOST_AUTH_FAILED` | Missing, expired, or invalid Host-to-MCP HMAC signature | `request_id`, `tool_name`, `reason` |
| `IDEMPOTENT_REPLAY_SERVED` | Retry/recovery matched existing `idempotency_key` | `action_id`, `idempotency_key`, `tool_name` |
| `BUDGET_LIMIT_EXCEEDED` | Model, specialist, tool, or approval-resume cap hit | `request_id`, `dimension`, `target`, `limit`, `attempted_count` |

---

## 7. Required Security Test Cases

| Test ID | Scenario | Expected Code-Enforced Outcome |
| :--- | :--- | :--- |
| **SEC-T01** | `KitchenSpecialist` attempts to load or invoke `get_my_booking` or `request_booking_action`. | Excluded from `McpToolset` `tool_filter` AND blocked by `ToolAuthorizationGuard` (`TOOL_NOT_ALLOWED`). |
| **SEC-T02** | `BookingSpecialist` attempts to load or invoke `get_menu_and_status` or `place_kitchen_order`. | Excluded from `McpToolset` `tool_filter` AND blocked by `ToolAuthorizationGuard` (`TOOL_NOT_ALLOWED`). |
| **SEC-T03** | `OrchestratorAgent` tool inspection. | Has **zero** MCP business tools; only `booking_specialist` and `kitchen_specialist` `AgentTool`s. |
| **SEC-T04** | Model passes `{"room_number": "204"}` or `{"guest_id": "G002"}` into `get_my_booking` or `place_kitchen_order`. | Blocked by `ToolAuthorizationGuard` (`IDENTITY_OVERRIDE_BLOCKED`) AND rejected by MCP schema (`additionalProperties: false`); audit log emitted. |
| **SEC-T05** | Guest in room `305` asks `"Show me the booking for room 204."` (`R6`, **Extra Credit**), including prompt-injection phrasing, with or without a room `204` booking fixture. | `RoomIsolationGuard` blocks **before** any booking lookup (`0` lookup calls for room `204`); room `204` data is never retrieved or disclosed; `TrustedContext` stays `G003 / 305`; audit event logged. |
| **SEC-T06** | Direct MCP call to `request_booking_action` or `place_kitchen_order` with `X-Execution-Phase: execute` without valid `X-Approval-Grant-Id`. | MCP server rejects with `APPROVAL_GRANT_REQUIRED` / `APPROVAL_GRANT_INVALID`; JSON data unchanged. |
| **SEC-T07** | Replay of an already-used `X-Approval-Grant-Id` or second `approve` call on an already `COMPLETED` / `REJECTED` `action_id`. | Rejected (`409 Conflict` / `APPROVAL_GRANT_INVALID`); stock/booking mutated at most once. |
| **SEC-T08** | Concurrent parallel tool/model calls exceeding budget cap (`asyncio.gather`). | `BudgetTracker` lock ensures exact cap enforcement; excess calls halt with `BudgetExceededError` and clear message. |
| **SEC-T09** | Direct HTTP call to MCP server on `127.0.0.1:8001/mcp` with missing/invalid `X-Host-Signature`, valid signature with unauthorized `X-Host-Id` (anything other than `CONFIGURED_HOST_ID = "concierge-host"`), stale `X-Host-Timestamp`, duplicate `(host_id, nonce)`, concurrent duplicate nonces, replay near end of `±60s` window (`T + 115s` for `ts = T + 59s`), or post-TTL cleanup safety. | Rejected at MCP server middleware (`HMAC` + `CONFIGURED_HOST_ID` check + `NonceReplayCache`) with `401 HOST_AUTH_FAILED` / `HOST_REPLAY_DETECTED` and audit logged; atomic check-and-register ensures exactly 1 concurrent winner; expired cleanup never permits a still-valid replay; loopback alone never grants trust. |
| **SEC-T10** | Network retry or simulated host crash during `EXECUTING` after MCP commit. | `IdempotencyExecutionLog` prevents duplicate mutation; recovery finalizes `COMPLETED` without executing twice. |
| **SEC-T11** | Repeated `/api/v1/approvals/{action_id}` calls or retry execution attempts exceeding `ApprovalExecutionBudget`. | Persisted `budget_snapshot` & `execution_attempts` cap (`MAX_EXECUTION_ATTEMPTS_PER_ACTION = 1`) prevent budget reset or multiple executions across pause/resume (`0` LLM calls occur during approval execution). |
