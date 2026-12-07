# Sunrise Hostel Concierge — Multi-Agent AI Orchestrator

Conversational multi-agent concierge built for the **NAGP Agentic-AI Assignment (Band 3.2+, Task 1)**. An orchestrator agent handles guest conversation state and delegates booking and kitchen tasks to two isolated specialist agents backed by a real Model Context Protocol (MCP) server, with human approval, execution budgets, tool allow-lists, and trusted identity enforcement written in Python code.

---

## 1. Architecture Overview

```mermaid
flowchart TB
    G["Guest / Client"]

    subgraph HOST["FastAPI Host — Trusted Execution Boundary"]
        API["REST API"]
        CTX["Trusted Identity Context"]
        GUARD["Security Guards"]
        APPROVAL["Approval Manager"]
        BUDGET["Execution Budget"]
        SESSION["Session History"]

        API --> CTX
        CTX --> GUARD
        API --> SESSION
        API --> APPROVAL
        GUARD --> BUDGET
    end

    ORCH["Orchestrator Agent<br/>Only Guest-Facing Agent"]

    subgraph SPECIALISTS["ADK AgentTool Specialists"]
        BOOK["Booking Specialist<br/>Booking tools only"]
        KITCHEN["Kitchen Specialist<br/>Kitchen tools only"]
    end

    MCP["MCP Streamable HTTP Server<br/>4 Business Tools<br/>HMAC Authentication · Replay Protection"]

    DB[("SQLite Database<br/>Bookings · Menu · Orders<br/>Pending Actions · Execution Log")]

    G --> API
    GUARD --> ORCH
    SESSION <--> ORCH

    ORCH -->|"AgentTool"| BOOK
    ORCH -->|"AgentTool"| KITCHEN

    BOOK -->|"Booking allow-list"| MCP
    KITCHEN -->|"Kitchen allow-list"| MCP

    APPROVAL -.->|"Signed single-use execution grant"| MCP

    MCP <--> DB

    classDef host fill:#dbeafe,stroke:#2563eb,color:#1e3a8a
    classDef agent fill:#ede9fe,stroke:#7c3aed,color:#4c1d95
    classDef security fill:#dcfce7,stroke:#16a34a,color:#14532d
    classDef storage fill:#f1f5f9,stroke:#64748b,color:#334155

    class API,CTX,GUARD,APPROVAL,BUDGET,SESSION host
    class ORCH,BOOK,KITCHEN agent
    class MCP security
    class DB storage
```

### Three-Agent Design & Isolation
- **`OrchestratorAgent` (`src/agents/orchestrator.py`)**: The only guest-facing agent and the only agent retaining session history (ADK `InMemorySessionService`, windowed by `CONCIERGE_MAX_HISTORY_TURNS`). Holds **strictly** two ADK `AgentTool`s (`booking_specialist`, `kitchen_specialist`), zero MCP business tools, and zero direct dataset access. Writes complete self-contained instructions on each delegation (resolved against injected `Asia/Kolkata` local `today`/`tomorrow` dates), asks clarifying questions when parameters are missing (`FR-003`), declines out-of-scope prompts without calling specialists (`R7`), stops re-delegating on specialist validation errors/refusals, and merges combined outputs (`R5`).
- **`BookingSpecialist` (`src/agents/specialists.py`)**: Stateless child agent invoked via `AgentTool`. Discovers and invokes only `get_my_booking` (read) and `request_booking_action` (approval-gated) using `booking_specialist_secret`. Uses shared `CONCIERGE_MODEL` (`gemini-3.5-flash-lite` default) and strict zero-padded `HH:MM` / `YYYY-MM-DD` schema guidance.
- **`KitchenSpecialist` (`src/agents/specialists.py`)**: Stateless child agent invoked via `AgentTool`. Discovers and invokes only `get_menu_and_status` (read) and `place_kitchen_order` (approval-gated) using `kitchen_specialist_secret`. Shares `CONCIERGE_MODEL` and respects `KITCHEN_CLOSED` / `OUT_OF_STOCK` / `INSUFFICIENT_STOCK` refusals without retrying or substituting unrequested items.

### MCP Server & Business Tools (`src/mcp_server/server.py`)
Served via the official Python `mcp` SDK (`MCPServer` / Streamable HTTP at `CONCIERGE_MCP_URL`, default `http://127.0.0.1:8001/mcp`). Exposes **exactly four tools** with `ConfigDict(extra="forbid")` schemas excluding `guest_id` and `room_number`:
1. `get_my_booking()` — Read-only booking lookup for trusted `(guest_id, room_number)`.
2. `request_booking_action(action, requested_time, target_date, notes)` — Validates (`X-Execution-Phase: validate`) or executes (`X-Execution-Phase: execute` + single-use grant) `check_in` / `check_out`.
3. `get_menu_and_status(query, meal_category, check_time)` — Read-only kitchen hours (`Asia/Kolkata` via `tzdata`) and menu lookup with allergen, category, and stock data.
4. `place_kitchen_order(items, special_instructions)` — Validates kitchen hours and item stock, or atomically decrements stock and inserts a kitchen order inside SQLite `BEGIN IMMEDIATE` after approval.

---

## 2. Code-Enforced Safety & Lifecycle

### Trusted Context & MCP Security
- **Server-Derived Identity**: `TrustedContext` (`guest_id`, `room_number`, `session_id`, `request_id`, `correlation_id`) is resolved at the HTTP boundary (`principal_resolver`, defaulting in demo mode to `G003` / Room `305`), never accepted from chat text or tool payloads (`FORBIDDEN_MODEL_ARG_KEYS`), and propagated out of band via `ContextVar` (`active_request_state`, `mcp_client_context_headers`).
- **Pre-Lookup Room Isolation**: `RoomIsolationGuard` (`src/app/guards.py`) blocks explicit cross-room references (e.g., `"room 204"` while logged in as Room `305`) before any agent or database call executes, while `SQLiteConciergeRepository` physically scopes reads/writes to `(guest_id, room_number)`.
- **Cryptographic Host-to-MCP Auth & Replay Defense (`src/mcp_server/security.py`)**: Each specialist MCP client signs requests with its own HMAC secret (`MCP_BOOKING_SPECIALIST_SECRET` vs. `MCP_KITCHEN_SPECIALIST_SECRET`) plus `CONFIGURED_HOST_ID = "concierge-host"`, `X-Host-Timestamp` (`±60s`), and atomic `SQLiteNonceReplayCache` (`nonce_ttl_seconds = 150s`). Loopback connectivity alone is never trusted.
- **Tool Allow-Lists**: Enforced at MCP discovery (`McpToolset.tool_filter`), in ADK `before_tool_callback` (`ToolAuthorizationGuard`), and on the MCP server (`_require_verified_context`).

### Human-in-the-Loop Approval Lifecycle, Clock & Retry Protection (`src/app/approval_manager.py`, `src/agents/callbacks.py`)
1. `request_booking_action` and `place_kitchen_order` are configured in `APPROVAL_GATED_TOOLS_DEFAULT`.
2. Injectable timezone-aware clock context (`CONCIERGE_TIMEZONE`, default `Asia/Kolkata`) injects current hotel local date/time (`today` and `tomorrow` ISO mapping) into all three agents per model turn via `before_model_callback`.
3. Calling either gated tool enters `before_tool_callback`, acquires per-request `RequestState.proposal_lock` (at most one active proposal per request), enforces **request-scoped identical-payload deduplication** (`failed_validation_outcomes`, returning `DUPLICATE_INVALID_CALL` before MCP dispatch) and **terminal domain-state refusal blocking** (`TERMINAL_DOMAIN_ERROR_CODES`, halting retries and orchestrator cross-delegation loops via `DUPLICATE_VALIDATION_BLOCKED`), while still permitting genuinely corrected parameter retries within the unchanged `2`-call budget.
4. Valid proposals run `ApprovalManager.propose_action(...)` (`X-Execution-Phase: validate` over MCP, emitting sanitized `payload_hash` and non-PII `error_reason` diagnostics without duplicate `execution_phase: "read"` events), persist `PendingActionRecord` (`PENDING_APPROVAL`) with `budget_snapshot`, and short-circuit further model calls cleanly.
5. While `PENDING_APPROVAL` is active, additional `/api/v1/chat` messages return `status: "awaiting_approval"` with zero model/tool execution (except `cancel`, or automatic `EXPIRED` transition if past `APPROVAL_TTL_SECONDS`).
6. Explicit approval at `POST /api/v1/approvals/{action_id}` atomically transitions `PENDING_APPROVAL -> EXECUTING` (`claim_approval_for_execution`), mints a 300s single-use signed `ApprovalGrantPayload`, executes once via MCP `X-Execution-Phase: execute` inside a single SQLite ACID transaction (`idempotency_execution_log`), and synchronizes the outcome into ADK session history (`sync_approval_decision`).
7. Rejection, cancellation, or expiration never execute the mutation, and duplicate approvals return HTTP `409 ACTION_ALREADY_DECIDED`.
8. If a mid-turn `BudgetExceededError` or `GuardSecurityError` aborts `Runner.run_async`, `ConciergeAgentRuntime._repair_incomplete_session_history(...)` repairs any unmatched `FunctionCall` once via `InMemorySessionService.append_event(...)` with a matching safe error `FunctionResponse` so subsequent turns remain valid.

### Configurable Execution Budgets (`BudgetConfig`, `src/app/config.py`)
| Budget Limit | Env Var | Default | Enforcement Point |
| :--- | :--- | :---: | :--- |
| Orchestrator model calls / request | `MAX_MODEL_CALLS_ORCHESTRATOR` | `6` | ADK `before_model_callback` |
| BookingSpecialist model calls / request | `MAX_MODEL_CALLS_BOOKING` | `4` | ADK `before_model_callback` |
| KitchenSpecialist model calls / request | `MAX_MODEL_CALLS_KITCHEN` | `4` | ADK `before_model_callback` |
| Total specialist calls / request | `MAX_SPECIALIST_CALLS_TOTAL` | `4` | ADK `before_tool_callback` (`BudgetTracker`) |
| Per-specialist calls / request | `MAX_CALLS_PER_SPECIALIST` | `2` | ADK `before_tool_callback` (`BudgetTracker`) |
| Orchestrator delegation calls / request | `MAX_TOOL_CALLS_ORCHESTRATOR` | `4` | ADK `before_tool_callback` (`BudgetTracker`) |
| `get_my_booking` / request | `MAX_CALLS_GET_MY_BOOKING` | `3` | ADK `before_tool_callback` (`BudgetTracker`) |
| `request_booking_action` / request | `MAX_CALLS_REQUEST_BOOKING_ACTION` | `2` | `ApprovalManager.propose_action` |
| `get_menu_and_status` / request | `MAX_CALLS_GET_MENU_AND_STATUS` | `3` | ADK `before_tool_callback` (`BudgetTracker`) |
| `place_kitchen_order` / request | `MAX_CALLS_PLACE_KITCHEN_ORDER` | `2` | `ApprovalManager.propose_action` |
| Approval execute attempts / action | `MAX_EXECUTION_ATTEMPTS_PER_ACTION` | `1` | `ApprovalExecutionBudget` / SQLite CAS |
| Approval resume model calls *(unused)* | `MAX_APPROVAL_RESUME_MODEL_CALLS` | `1` | Unused (`/approvals/{id}` executes frozen payload without LLM) |

---

## 3. Mock Data & Persistence

Plain canonical JSON fixtures live in `data/` and seed the single transactional runtime database (`runtime/concierge.db` via `aiosqlite` `WAL` + `BEGIN IMMEDIATE`) whenever empty:
- [`data/guests_bookings.json`](data/guests_bookings.json): `5` guest records (`G001`–`G005`), covering `checked-out` (`G001`, Room `102`), not yet arrived `booked` (`G002` Room `201`, `G005` Room `308`), and active `checked-in` demo guest `G003` (`Rohan Kapoor`, Room `305`, check-out `2026-12-08`) plus `G004` (Room `204`).
- [`data/menu.json`](data/menu.json): `7` menu items (`M001`–`M007`), including `M001` `Veg Sandwich` ($6.50, stock `8`), `M002` `Coffee` ($3.00, stock `15`), `M003` `Peanut Butter Toast` (allergen `"peanuts"`), zero-stock `M004` `Masala Omelette` (`stock: 0`), plus `meal_categories` for `R5` breakfast checks.
- [`data/kitchen_hours.json`](data/kitchen_hours.json): `Asia/Kolkata` schedule defining `breakfast` (`07:00`–`10:30`), `lunch` (`12:00`–`15:00`), and `dinner` (`19:00`–`22:30`).

All runtime mutations (`bookings`, `menu_items`, `kitchen_orders`, `pending_actions`, `idempotency_execution_log`, `mcp_replay_nonces`) stay in `runtime/concierge.db` (ignored by git), leaving `data/*.json` unmodified.

---

## 4. Tech Stack & Repository Structure

- **Python**: `3.14.5` (`.venv`) · `google-adk==2.16.0` · `google-genai==3.7.0` · `mcp==2.3.0` · `fastapi==0.165.2` · `pydantic==2.14.4` · `aiosqlite==0.22.1` · `httpx==0.29.0` · `uvicorn==0.55.0` · `tzdata==2026.6` · `python-dotenv==1.2.4` · `pytest==9.2.0`

```text
Hostel-Concierge/
├── Assignment- Band 3.2 plus.pdf
├── GEMINI.md
├── README.md
├── pyproject.toml
├── .env.example
├── data/                         # Canonical read-only JSON seed fixtures
├── docs/                         # Engineering & architecture specifications
├── src/
│   ├── domain/                   # Pure models, booking & kitchen services, SQLite repository
│   ├── mcp_server/               # FastMCP/MCPServer (4 tools), HMAC middleware & client factories
│   ├── app/                      # FastAPI host, ApprovalManager, guards, budgets, context, audit
│   └── agents/                   # OrchestratorAgent, BookingSpecialist, KitchenSpecialist, runtime
├── tests/
│   ├── phase1_poc/               # Frozen ADK + MCP Streamable HTTP compatibility baseline
│   ├── unit/                     # Domain, repository, guard, budget, callback & M1 repair tests
│   └── integration/              # MCP security, FastAPI HITL lifecycle & deterministic R1-R7 tests
└── submission/                   # Evidence (R1-R7), 1-page design note, demo package, checklist
```

---

## 5. Windows Setup & Running Locally

### Prerequisites
- Python `3.12+` (verified in `.venv` with Python `3.14.5`)
- Gemini API key (`GOOGLE_API_KEY`) for live agent conversations

### Virtual Environment & Environment Configuration
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
Copy-Item .env.example .env
```
Edit `.env` to set a real `GOOGLE_API_KEY`, confirm `CONCIERGE_MODEL=gemini-3.5-flash-lite` (the shared bare Gemini model ID passed to `OrchestratorAgent`, `BookingSpecialist`, and `KitchenSpecialist`; omit any `models/` prefix), and set four **distinct** cryptographic secrets (`>= 16` chars each) for `MCP_HOST_SHARED_SECRET`, `MCP_BOOKING_SPECIALIST_SECRET`, `MCP_KITCHEN_SPECIALIST_SECRET`, and `MCP_APPROVAL_GRANT_SECRET`.

### Start the Application
Start the FastAPI host (with embedded lifecycle-managed MCP server on `127.0.0.1:8001` by default):
```powershell
.\.venv\Scripts\python.exe -m src.app.api
```
Alternative equivalent uvicorn factory command:
```powershell
.\.venv\Scripts\uvicorn.exe src.app.api:create_app_from_env --factory --host 127.0.0.1 --port 8000 --workers 1
```
To run the standalone Streamable HTTP MCP server in a separate process (set `CONCIERGE_MANAGE_MCP_SERVER=false` in the FastAPI `.env` when doing so):
```powershell
.\.venv\Scripts\python.exe -m src.mcp_server.server
```

### API Interaction Examples (PowerShell)
```powershell
# 1. Create a guest session (defaults to TrustedContext G003 / Room 305)
$sess = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/v1/sessions" `
  -ContentType "application/json" -Body '{"session_id":"demo-session-1"}'

# 2. Send a chat message
$chat = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/v1/chat" `
  -ContentType "application/json" -Body '{"session_id":"demo-session-1","message":"Order a veg sandwich and a coffee to my room."}'
$chat | ConvertTo-Json -Depth 5

# 3. Approve or reject the paused pending action (decision: "approve", "reject", or "cancel")
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/v1/approvals/$($chat.action_id)" `
  -ContentType "application/json" -Body '{"session_id":"demo-session-1","decision":"approve"}' | ConvertTo-Json -Depth 5
```

---

## 6. Running Tests & Evidence Summary

All automated unit, Phase 1 compatibility, MCP security, FastAPI HITL, and deterministic end-to-end `R1`–`R7` tests use `BaseLlm` stubs for offline reproducibility (`0` external API keys needed):

```powershell
# Unit tests
.\.venv\Scripts\python.exe -u -m pytest tests/unit -v

# Integration & deterministic R1-R7 tests
.\.venv\Scripts\python.exe -u -m pytest tests/integration -v

# Complete offline suite (Phase 1 baseline + unit + integration)
.\.venv\Scripts\python.exe -u -m pytest tests/unit tests/phase1_poc tests/integration -v
```

- **Observed Offline Suite Result**: **`71 passed, 0 failed, 0 skipped`** (`35.45s`, `49` ADK `plugins` deprecation warnings; deterministic `BaseLlm` stubs in `tests/unit/test_agents_wiring_and_callbacks.py` and `tests/integration/test_e2e_reference_prompts.py` covering `R1`–`R7`, frozen `2026-12-07` `Asia/Kolkata` clock resolution, identical/terminal retry blocking, changed-parameter bounded retries, `R5` parallel checkout proposal + `07:00`/`breakfast` verification in both completion orders via `test_e2e_r5_parallel_checkout_proposal_and_breakfast_check`, and non-PII audit diagnostics).
- **Live Gemini Status**: Live Gemini (`gemini-3.5-flash-lite`) `R1`–`R4` ran and passed prior to the `R5` parallel-suppression fix; following the `R5` fix, live audit logs verify `R5` (`live-r5-retest-02` with `check_time="07:00"`, `meal_category="breakfast"` + `act_596e77643504` `awaiting_approval`), `R6` (`live-r6-session`), and `R7` (`live-r7-session`). Deterministic captures in `submission/evidence/` are clearly separated from live runs, and the demo MP4 remains `NOT GENERATED`.
- **Submission Artifacts**:
  - Reference prompt traces: [`submission/evidence/`](submission/evidence/README.md)
  - One-page design note: [`submission/design-note.md`](submission/design-note.md)
  - 3–4 minute demo package: [`submission/demo/demo-runbook.md`](submission/demo/demo-runbook.md)
  - Checklist: [`submission/FINAL-SUBMISSION-CHECKLIST.md`](submission/FINAL-SUBMISSION-CHECKLIST.md)

---

## 7. Operational Limitations & Security Notes

- **Demo Authentication (`principal_resolver=None`)**: By default, FastAPI resolves callers to the configured single demo guest (`G003` / Room `305`). Multi-guest production setups must inject an authenticated `principal_resolver`.
- **Single-Worker Process Memory Boundaries**: Both ADK `InMemorySessionService` and `TrustedSessionStore` are process-local, whereas `runtime/concierge.db` persists `pending_actions`, business tables, `idempotency_execution_log`, and `mcp_replay_nonces`. Deploy with `--workers 1`; after a server restart, guests must recreate sessions via `POST /api/v1/sessions` or `/api/v1/chat`.
- **Clock Dependency**: Kitchen open/closed checks evaluate `Asia/Kolkata` wall-clock time unless an explicit clock hook is injected (used cleanly in tests and demo scenarios).
