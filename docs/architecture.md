# Architecture Specification — Sunrise Hostel Concierge

This document defines the system architecture, component boundaries, MCP transport topology, ADK integration pattern, memory design, and end-to-end request flows for **Sunrise Hostel Concierge**.

---

## 1. System Context

Sunrise Hostel Concierge sits behind a trusted FastAPI Application Host. An authenticated guest interacts strictly through the host API, which establishes an immutable `TrustedContext` (`guest_id`, `room_number`, `session_id`, `request_id`, `correlation_id`) before invoking the ADK orchestration runtime.

```mermaid
flowchart LR
    Guest["Authenticated Guest\n(Room 305)"] -->|"HTTP POST /chat\nPOST /approvals/{id}"| Host["Trusted Application / Host Layer\n(FastAPI + Guards + Approval Engine + Budgets)"]
    Host -->|"Session History +\nTrustedContext"| Orch["OrchestratorAgent\n(No Business Tools)"]
    Orch -->|"AgentTool:\nComplete Instruction"| BookSpec["BookingSpecialist\n(Stateless per call)"]
    Orch -->|"AgentTool:\nComplete Instruction"| KitSpec["KitchenSpecialist\n(Stateless per call)"]
    BookSpec -->|"MCP Client (McpToolset)\nAllow-list: 2 booking tools"| MCP["MCP Server (Python MCP SDK / FastMCP)\nStreamable HTTP @ 127.0.0.1:8001/mcp"]
    KitSpec -->|"MCP Client (McpToolset)\nAllow-list: 2 kitchen tools"| MCP
    Host -.->|"Direct Execute Grant\n(Post-Approval Only)"| MCP
    MCP -->|"SQLite ACID Read/Write"| DB[("runtime/concierge.db\n(Seeded from data/*.json)")]
```

---

## 2. Component Architecture

### 2.1 Logical Layering

| Layer | Components | Trust Level | Primary Responsibilities |
| :--- | :--- | :--- | :--- |
| **Presentation / Transport API** | FastAPI (`src/app/api.py`) | Trusted Host | Request authentication/session binding, `TrustedContext` construction, `/chat` and `/approvals/{action_id}` endpoints, structured response formatting. |
| **Trusted Application / Host Layer** | `ConciergeService`, `SessionManager`, `ApprovalManager`, `PendingActionStore`, `BudgetTracker`, `ToolAuthorizationGuard`, `RoomIsolationGuard`, `AuditLogger` | Trusted Host | Request lifecycle, ADK `Runner` execution, pause/resume orchestration, per-request budgets, allow-list verification, single-use execution grants, structured audit logs. |
| **Agent Orchestration Layer (ADK)** | `OrchestratorAgent` (`LlmAgent`), `BookingSpecialist` (`LlmAgent`), `KitchenSpecialist` (`LlmAgent`) | Untrusted Reasoning (Model-driven) | Intent routing, clarification, delegation (`AgentTool`), specialist reasoning, response synthesis. **Cannot** authorize executions, bypass budgets, or set identity. |
| **MCP Tool Protocol Layer** | `McpToolset` clients (per specialist) + `McpServer` (`FastMCP` / `mcp`) | Protocol Boundary | Standard MCP `tools/list` and `tools/call` over Streamable HTTP; per-specialist `tool_filter`; trusted context & approval grant verification on server. |
| **Domain & Data Layer** | `BookingService`, `KitchenService`, `SQLiteConciergeRepository` | Trusted Server | Pure business validation (booking-period overlap & transitions, kitchen hours, stock checks), single SQLite ACID persistence (`aiosqlite` `BEGIN IMMEDIATE`) seeded from `data/*.json`. |

### 2.2 Repository Layout (Current vs. Planned Implementation)

> **Current Status (Phase 2 Complete)**: `pyproject.toml`, `.gitignore`, `data/*.json`, `src/domain/*`, `tests/phase1_poc/*`, and `tests/unit/*` exist. `src/app/`, `src/agents/`, `src/mcp_server/`, and `tests/integration|security|e2e/` remain planned for Phases 3–6.

```text
Hostel-Concierge/
├── Assignment- Band 3.2 plus.pdf   # [Existing] Original assignment specification
├── GEMINI.md                       # [Existing] Permanent coding & safety rules
├── README.md                       # [Existing] Repository overview
├── pyproject.toml                  # [Existing Phase 2] Dependency pins & pytest config
├── .gitignore                      # [Existing Phase 2] Ignore venv, caches, runtime SQLite & logs
├── .env.example                    # [Planned Phase 5] Env template (never commit .env)
├── data/                           # [Existing Phase 2] Canonical plain JSON seed fixtures
│   ├── guests_bookings.json
│   ├── menu.json
│   └── kitchen_hours.json
├── docs/                           # [Existing] Engineering specification
│   ├── requirements.md
│   ├── architecture.md
│   ├── tool-contracts.md
│   ├── approval-state-machine.md
│   ├── security-and-limits.md
│   ├── test-strategy.md
│   └── specification-change-log.md
├── src/
│   ├── __init__.py                 # [Existing Phase 2]
│   ├── domain/                     # [Existing Phase 2] Pure models, services & SQLite repository
│   │   ├── __init__.py
│   │   ├── models.py
│   │   ├── repository.py           # aiosqlite ACID store (BEGIN IMMEDIATE), JSON seed loader & IdempotencyExecutionLog
│   │   ├── booking_service.py      # Booking business validation & state updates
│   │   └── kitchen_service.py      # Kitchen hours (Asia/Kolkata), menu, stock validation & order placement
│   ├── config.py                   # [Planned Phase 4] Typed Settings (models, limits, approval config, MCP URL, host secret)
│   ├── context.py                  # [Planned Phase 4] TrustedContext, RequestState, BudgetTracker binding
│   ├── app/                        # [Planned Phases 4-5] FastAPI host, approval engine & guards
│   │   ├── api.py
│   │   ├── concierge_service.py
│   │   ├── approval_manager.py
│   │   ├── guards.py
│   │   └── audit.py
│   ├── agents/                     # [Planned Phase 5] ADK agents & callbacks
│   │   ├── orchestrator.py
│   │   ├── booking_specialist.py
│   │   ├── kitchen_specialist.py
│   │   └── callbacks.py
│   └── mcp_server/                 # [Planned Phase 3] MCP server wrapping src/domain services
│       └── server.py
└── tests/
    ├── phase1_poc/                 # [Existing Phase 1] ADK + MCP + HMAC compatibility proof
    ├── unit/                       # [Existing Phase 2] Mock data, repository & domain unit tests
    ├── integration/                # [Planned Phases 3-5]
    ├── security/                   # [Planned Phases 4-5]
    └── e2e/                        # [Planned Phase 6]
```

---

## 3. Agent Responsibilities & Isolation Rules

### 3.1 `OrchestratorAgent` (`orchestrator`)
- **Role**: Single conversational entry point for the guest.
- **Tools**: **Only** two ADK `AgentTool` wrappers: `booking_specialist` and `kitchen_specialist`. **Zero** MCP business tools, **zero** file-access tools.
- **Memory**: Attached to the session's `SessionService` history (`InMemorySessionService` or SQLite session store) so follow-ups like `"and what's on the menu?"` (`R4`) resolve coherently.
- **Delegation Rules**:
  - Writes a **self-contained instruction** to each specialist (including resolved context from prior turns, e.g., *"The guest asks to view the current Sunrise Hostel kitchen menu and prices."*).
  - Never assumes a specialist can see earlier turns in the guest chat.
  - Combines outputs when both specialists are called (`R5`).
  - Asks clarifying questions when parameters are ambiguous (e.g., `"Order food"` without items, `"Update my booking"` without specifying check-in vs. checkout).
  - Politely declines out-of-scope queries (`R7`) without invoking any specialist.

### 3.2 `BookingSpecialist` (`booking_specialist`)
- **Role**: Booking reasoning, booking lookup, and check-in/check-out proposal preparation.
- **MCP Client Tools**: Filtered allow-list containing **only** `get_my_booking` and `request_booking_action`.
- **Isolation**: Invoked via `AgentTool` with a fresh/isolated invocation context containing **only** the orchestrator's delegated instruction (plus trusted context propagated out-of-band by the Application Layer). Has zero access to guest chat history or kitchen tools.

### 3.3 `KitchenSpecialist` (`kitchen_specialist`)
- **Role**: Kitchen hours check, menu/stock/allergen presentation, and room-order validation/preparation.
- **MCP Client Tools**: Filtered allow-list containing **only** `get_menu_and_status` and `place_kitchen_order`.
- **Isolation**: Invoked via `AgentTool` with a fresh/isolated invocation context containing **only** the orchestrator's delegated instruction (plus trusted context propagated out-of-band by the Application Layer). Has zero access to guest chat history or booking tools.

---

## 4. MCP Server & Client Architecture

### 4.1 Transport Selection & Lifecycle

- **Recommended Primary Transport**: **MCP Streamable HTTP** (`http://127.0.0.1:8001/mcp`) served via the official Python MCP SDK (`mcp` / `FastMCP`).
  - **Why Streamable HTTP over `stdio`**:
    1. Supports concurrent guest sessions and per-request HTTP headers (`X-Trusted-Guest-Id`, `X-Trusted-Room-Number`, `X-Trusted-Request-Id`, `X-Execution-Phase`, `X-Approval-Grant-Id`, `X-Idempotency-Key`) injected by the Application Layer without putting identity in LLM tool schemas.
    2. Allows the MCP server to be tested both independently (`mcp` client SDK in `pytest`) and managed alongside FastAPI.
    3. Cleanly supports the Application Layer calling the MCP server directly in `EXECUTING` phase after guest approval (see [approval-state-machine.md](approval-state-machine.md)).
- **Host-to-MCP Cryptographic Authentication & Replay Protection (`[Engineering Design Decision]`)**:
  - Loopback (`127.0.0.1`) and plain HTTP headers are **never** trusted alone. This assignment uses a single configured host identity (`Settings.CONFIGURED_HOST_ID = "concierge-host"`) with `Settings.MCP_HOST_SHARED_SECRET` (supporting multiple hosts in the future would require distinct per-host secrets or a key registry and is intentionally out of scope).
  - Every MCP HTTP request from the Application Host includes `X-Host-Id`, `X-Host-Timestamp`, `X-Host-Nonce`, and `X-Host-Signature` (`HMAC-SHA256` over canonical `host_id` + request metadata + tool/payload digest). The MCP server strictly: (1) verifies the HMAC signature, (2) compares `X-Host-Id` against `CONFIGURED_HOST_ID` and rejects any other identity, (3) checks `±60s` timestamp skew (`MAX_CLOCK_SKEW_SECONDS = 60`), and (4) runs an **atomic** `NonceReplayCache` check-and-register keyed by `(authenticated_host_id, nonce)` with retention `NONCE_TTL_SECONDS >= 2 * MAX_CLOCK_SKEW_SECONDS + NONCE_SAFETY_MARGIN_SECONDS` (`>= 120s`, default `150s`). Only after all checks succeed are `X-Trusted-*` and `X-Execution-Phase` headers trusted. In-process `asyncio.Lock` cache is valid only for single-worker deployments (`--workers 1`); multi-worker deployments **must** use a shared replay backend (SQLite `BEGIN IMMEDIATE` or Redis `SET NX EX`). Failed checks reject with `401 Unauthorized` (`HOST_AUTH_FAILED` / `HOST_REPLAY_DETECTED`).
- **Fallback Option**: `StdioServerParameters` if local subprocess isolation is preferred, using MCP `CallToolRequestParams.meta` (`_meta`) with equivalent signed host context (requires verifying ADK `McpToolset` support for `_meta` injection).
- **Server Lifecycle**:
  - In production/demo mode, FastAPI lifespan starts/monitors the local MCP server subprocess (or mounts the MCP ASGI app on an internal loopback port) and closes MCP client sessions cleanly on shutdown.
  - **Prohibition**: Specialists must never import `BookingService`, `KitchenService`, or `SQLiteConciergeRepository` directly; all data access traverses the MCP wire protocol.

### 4.2 Per-Specialist MCP Client Allow-Listing

Each specialist instantiates its own `McpToolset` pointing at the MCP server with a strict `tool_filter`:
- `BookingSpecialist`: `tool_filter=["get_my_booking", "request_booking_action"]`
- `KitchenSpecialist`: `tool_filter=["get_menu_and_status", "place_kitchen_order"]`

In addition to `McpToolset`'s client-side `tool_filter`, `ToolAuthorizationGuard` in the Application Layer's `before_tool_callback` enforces `TOOL_ALLOWLISTS[agent_name]` at execution time (defense-in-depth).

---

## 5. Trusted Application / Host Layer

The Application Layer wraps the ADK `Runner` and owns all deterministic control planes:

1. **Identity, Host Auth & Room Isolation (`TrustedContext`, `RoomIsolationGuard`, `HostAuthSigner`)**:
   - Constructed at the FastAPI boundary from the authenticated guest session (defaulting in demo mode to the configured logged-in guest for Room `305`).
   - Bound via Python `contextvars.ContextVar` (and mirrored in ADK invocation/session metadata if needed across tasks) so `before_tool_callback` and `McpToolset` `header_provider` always read immutable host context and sign outbound MCP headers.
   - `RoomIsolationGuard` (**Extra Credit `EC-003`**) deterministically detects explicit cross-room references (e.g., `"room 204"` while logged in as `"305"`) **before** any booking lookup runs (without depending on a room `204` fixture), while `SQLiteConciergeRepository` physically accepts only `(TrustedContext.guest_id, TrustedContext.room_number)`.
2. **Budget Lifecycle Across Pause/Resume (`BudgetTracker`)**:
   - Created per `/chat` request (`request_id`) and enforced in ADK `before_model_callback` and `before_tool_callback`.
   - When a turn pauses at `PENDING_APPROVAL`, `PendingAction` persists a `budget_snapshot` of counters consumed so far.
   - Resuming execution via `/approvals/{action_id}` runs under a separate, strictly bounded **Approval-Execution Budget** (`max_mcp_execute_calls = 1`, `max_resume_model_calls = 1` if ADK resumes) so paused approvals never reset or bypass limits.
3. **Supported ADK Pause/Resume & Idempotent Execution (`ApprovalManager` + `PendingActionStore`)**:
   - Intercepts calls to `APPROVAL_GATED_TOOLS` (`request_booking_action`, `place_kitchen_order`), validates via MCP (`X-Execution-Phase: validate`), persists `PendingAction` with a unique `idempotency_key`, and pauses the conversation using a **supported ADK pause/resume mechanism** (see §9 Phase 1 Compatibility Proof: ADK `ResumabilityConfig` + `ToolContext.request_confirmation` if `AgentTool` bubbling succeeds, or a **non-throwing structured-dict callback return** + callback short-circuit so ADK `SessionService` `function_call`/`function_response` pairing is never corrupted).
   - On guest approval, `ApprovalManager` executes the persisted payload directly via signed MCP call (`X-Execution-Phase: execute`, single-use `X-Approval-Grant-Id`, `X-Idempotency-Key`), backed by a durable `IdempotencyExecutionLog` for crash recovery.
4. **Audit Logging (`AuditLogger`)**:
   - Emits structured JSON events for every request start/end, delegation, MCP tool call, validation failure, approval state transition, budget exhaustion, and security block.

### 5.1 Accepted Operational Limitations (Phase 4 Host Layer)

1. **Demo-Only Default Principal Resolution**: By default (`principal_resolver=None`), FastAPI resolves callers to the single configured demo guest (`G003` / Room `305` in `AppSettings`). Production multi-guest deployments **must** supply a trusted authentication `principal_resolver`.
2. **In-Memory Session Registry vs. Durable Approvals**: `TrustedSessionStore` stores session ownership and turn history in process memory (parallel to ADK `InMemorySessionService`), whereas `PendingActionRecord` and `IdempotencyExecutionLog` persist across restarts in SQLite (`runtime/concierge.db`).
3. **Post-Restart Session Recreation**: Because pending approval actions persist across restarts while in-memory session registrations do not, a session must be recreated (`POST /api/v1/sessions` or `/api/v1/chat`) after a server restart before `POST /api/v1/approvals/{action_id}` can authorize against that `session_id`.
4. **Single-Worker Deployment Boundary**: In-process `TrustedSessionStore`, per-action `_action_locks`, `BudgetTracker`, and default single-node SQLite coordination assume a **single Uvicorn worker** (`uvicorn --workers 1`); multi-worker deployments require shared external session, lock, and coordination backing stores.

---

## 6. Request & Delegation Flows

### 6.1 Single-Specialist Read Flow (`R1`: `"When is my checkout, and which room am I in?"`)

```mermaid
sequenceDiagram
    autonumber
    actor Guest as Guest (Room 305)
    participant API as FastAPI Host
    participant Guard as Guards & Budgets
    participant Orch as OrchestratorAgent
    participant Book as BookingSpecialist
    participant MCP as MCP Server

    Guest->>API: POST /chat ("When is my checkout, and which room am I in?")
    API->>API: Build TrustedContext(guest=G003, room=305)
    API->>Orch: Run turn (with session history)
    Guard->>Orch: before_model_callback (orch_model_calls: 1/6)
    Orch->>Guard: Call AgentTool("booking_specialist", instruction)
    Guard->>Book: Increment orch specialist_calls (1/4), invoke BookingSpecialist
    Guard->>Book: before_model_callback (book_model_calls: 1/4)
    Book->>Guard: Request MCP tool get_my_booking({})
    Guard->>Guard: Allow-list OK, No approval needed, Inject trusted headers
    Guard->>MCP: tools/call get_my_booking (X-Trusted-Guest-Id: G003, X-Trusted-Room-Number: 305)
    MCP-->>Book: {room: "305", check_in_date: "2026-12-05", check_out_date: "2026-12-07", status: "checked-in"}
    Book-->>Orch: Booking summary for room 305
    Orch-->>API: Unified response ("You are in room 305; checkout is 2026-12-07.")
    API-->>Guest: 200 OK (response + request trace metadata)
```

### 6.2 Two-Specialist Combined Flow (`R5`: `"I check out at 7 am tomorrow, can I get breakfast ready?"`)

```mermaid
sequenceDiagram
    autonumber
    actor Guest as Guest (Room 305)
    participant Host as Application Host
    participant Orch as OrchestratorAgent
    participant Book as BookingSpecialist
    participant Kit as KitchenSpecialist
    participant MCP as MCP Server

    Guest->>Host: POST /chat ("I check out at 7 am tomorrow, can I get breakfast ready?")
    Host->>Orch: Run turn with TrustedContext(G003, 305)
    Orch->>Book: AgentTool("Check guest's current booking and checkout date/eligibility for 7 am tomorrow.")
    Book->>MCP: get_my_booking (trusted headers: G003/305)
    MCP-->>Book: {room: "305", check_out_date: "...", status: "checked-in"}
    Book-->>Orch: Booking details & checkout status
    Orch->>Kit: AgentTool("Check breakfast hours at 07:00 tomorrow and available breakfast menu items.")
    Kit->>MCP: get_menu_and_status(check_time="07:00", meal_category="breakfast")
    MCP-->>Kit: {is_open_now, check_time_result(07:00), kitchen_hours, breakfast_items}
    Kit-->>Orch: Breakfast schedule feasibility at 07:00 & in-stock breakfast options
    Orch->>Orch: Synthesize single combined answer
    Orch-->>Host: Combined booking + breakfast feasibility answer (offers next steps without guessing order/mutation)
    Host-->>Guest: 200 OK
```

### 6.3 Multi-Turn Memory Flow (`R4`: `"Is the kitchen open now?"` -> `"and what's on the menu?"`)

1. **Turn 1**: Guest sends `"Is the kitchen open now?"`. `OrchestratorAgent` saves the user turn in `SessionManager`, delegates a complete instruction to `KitchenSpecialist`, receives status via `get_menu_and_status`, and saves the assistant reply in `SessionManager`.
2. **Turn 2**: Guest sends `"and what's on the menu?"`. `OrchestratorAgent` loads Turn 1 from `SessionManager`, resolves the elliptical reference (`"what's on the Sunrise Hostel kitchen menu"`), and issues a **new self-contained delegation** to `KitchenSpecialist` (which still has zero chat history). `KitchenSpecialist` calls `get_menu_and_status` and returns menu items, prices, allergens, and stock.

---

## 7. Conversation Memory Design

- **Owner**: `OrchestratorAgent` + `SessionManager` (`TECH-007`).
- **Storage**: ADK `InMemorySessionService` for runtime/tests, with an optional JSON/SQLite persistence adapter if session survival across process restarts is desired **[Recommendation]**: use ADK `InMemorySessionService` keyed by `session_id` paired with a persistent `PendingActionStore` (JSON/SQLite) so approval records survive cleanly and are easily inspectable.
- **Windowing**: Bound short-term history sent to the orchestrator model (e.g., last `N = 20` turns) to keep latency and token usage predictable while preserving session context.
- **Approval Boundary Sync**: When a request pauses at `PENDING_APPROVAL` and later resumes via `/approvals/{action_id}`, the Application Layer appends the synthetic/system outcome event (approved/executed or rejected/cancelled) into the orchestrator's session history so subsequent chat turns (`"Actually, add a muffin too"`) accurately reflect whether the previous action succeeded or was rejected.

---

## 8. Error Handling Strategy

| Error Category | Source | Handling Behavior |
| :--- | :--- | :--- |
| **Domain Refusals** (`BOOKING_NOT_FOUND`, `INVALID_BOOKING_ACTION`, `KITCHEN_CLOSED`, `OUT_OF_STOCK`, `INSUFFICIENT_STOCK`) | MCP Server | Returned as structured JSON tool result (`status: "error"`, `error_code`, `message`). Specialist explains the refusal clearly; no `PendingAction` is created. |
| **Clarification Needed** | Orchestrator / Specialist | Missing order items, missing quantities, or ambiguous check-in vs. checkout triggers a direct clarifying question without calling write tools (`FR-003`). |
| **Out-of-Scope Request** | Orchestrator | Politely declined directly by `OrchestratorAgent` without specialist delegation (`R7`). |
| **Security Violations** (`TOOL_NOT_ALLOWED`, `IDENTITY_OVERRIDE_BLOCKED`, `ROOM_ACCESS_DENIED`, `APPROVAL_GRANT_INVALID`) | Guards / MCP Server | Blocked deterministically in Python code, logged to `AuditLogger`, returned as safe non-leaking refusal. |
| **Budget Exceeded** (`MODEL_BUDGET_EXCEEDED`, `TOOL_BUDGET_EXCEEDED`, `SPECIALIST_BUDGET_EXCEEDED`) | `BudgetTracker` | Execution halted immediately in callback; returns clear user-facing cap message (`TECH-004`). |
| **Transport / MCP Unavailable** | `McpToolset` / HTTP client | Caught by Host Layer; logged with `correlation_id`; returns graceful 503/service-unavailable concierge message without exposing stack traces. |

---

## 9. Proposed Technology Mapping & Mandatory Phase 1 Compatibility Proof

| Concern | Proposed Technology | Verification / Compatibility Proof Required Before Full Implementation |
| :--- | :--- | :--- |
| **Agent Framework & `McpToolset`** | `google-adk` (`LlmAgent`, `AgentTool`, `Runner`, `McpToolset`) | Verify installed `google-adk` version supports `McpToolset` `header_provider` (for dynamic signed `TrustedContext` HTTP headers) and `tool_filter` cleanly. |
| **Callback Propagation Across `AgentTool`** | ADK `before_model_callback`, `before_tool_callback`, `ContextVar` | Verify whether ADK `AgentTool` runs the child specialist in the same `asyncio` task (preserving Python `ContextVar` for `TrustedContext` & `BudgetTracker`) or requires explicit propagation via ADK `InvocationContext` / session state. |
| **Supported ADK Pause/Resume Mechanism** | **Primary**: ADK `App(resumability_config=ResumabilityConfig(is_resumable=True))` + `ToolContext.request_confirmation` <br>**Fallback**: Non-throwing structured `dict` return from `before_tool_callback` + `RequestState.paused_action_id` callback short-circuit | **Mandatory Phase 1 Compatibility Proof**: Run a minimal standalone PoC (`Orchestrator -> AgentTool(Specialist) -> McpToolset`) proving: (1) whether `adk_request_confirmation` bubbles cleanly out of `AgentTool` and resumes by `invocation_id`; (2) if `AgentTool` swallows/blocks bubbling, prove the structured `dict` callback-return + host short-circuit cleanly pauses the turn, preserves valid `function_call`/`function_response` pairs in `SessionService`, and supports subsequent `/chat` turns without Gemini history errors. **Never** raise an uncaught exception from `before_tool_callback` to abort ADK's event loop. |
| **Python 3.14.5 Compatibility** | `.venv` has Python `3.14.5` | Verify `google-adk`, `mcp`, `pydantic`, `google-genai`, and `fastapi` install and pass basic import/async tests on Python `3.14.5` (or switch `.venv` to Python `3.12`/`3.13` if an upstream wheel fails). |
| **Gemini Model Selection** | Google Gemini API (e.g., `gemini-2.5-flash` or `gemini-2.5-pro`) | Verify exact model ID supported by the user's Gemini API key / `google-genai` SDK during Phase 1 setup. |
| **Persistence Crash-Consistency (`[Finalized Phase 2 Decision]`)** | Plain JSON seed fixtures (`data/*.json`) + single SQLite runtime store (`runtime/concierge.db` via `aiosqlite`) | **Finalized**: `data/*.json` remain canonical plain JSON seed fixtures; runtime mutations (`bookings` without global `UNIQUE` on `room`, `menu_items`, `kitchen_orders`), `pending_actions`, and `idempotency_execution_log` share a single SQLite `BEGIN IMMEDIATE` ACID boundary (`aiosqlite` + `asyncio.Lock` + `WAL`), eliminating cross-file partial-write hazards. |
