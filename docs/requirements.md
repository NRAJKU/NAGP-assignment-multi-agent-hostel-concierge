# Requirements Specification — Sunrise Hostel Concierge

This document defines the authoritative requirements for **Task 1: Sunrise Hostel Concierge — Multi-Agent AI Orchestrator**.

It explicitly distinguishes:
- **Mandatory Assignment Requirements** (`FR-*`, `DATA-*`, `TECH-*`, `SEC-*`, `NFR-*`, `DEL-*`)
- **Extra-Credit Requirements** (`EC-*`)
- **Architectural Recommendations** (marked **[Recommendation]** where the assignment leaves design details open)

---

## 1. Functional Requirements (`FR-*`)

### 1.1 System Overview & Domain Scope

| ID | Requirement | Category | Planned Component | Planned Verification |
| :--- | :--- | :--- | :--- | :--- |
| **FR-001** | Build a multi-agent concierge system for **Sunrise Hostel** assisting a logged-in guest with (a) their own booking and (b) kitchen menu & kitchen orders. | Mandatory | `ApplicationHost`, `OrchestratorAgent`, `BookingSpecialist`, `KitchenSpecialist`, `McpServer` | Integration & E2E tests (`R1`–`R7`) |
| **FR-002** | The system must remember short-term conversation history per session and support multi-turn follow-up questions (e.g., `"Is the kitchen open now?"` followed by `"and what's on the menu?"`). | Mandatory | `SessionManager` / ADK `SessionService`, `OrchestratorAgent` | Multi-turn session tests + `R4` |
| **FR-003** | The system must ask clarifying questions whenever a request is ambiguous or missing required details (what to order, check-in vs. checkout). **[Engineering Design Decision]**: Explicit singular articles (`"a veg sandwich and a coffee"` in `R3`) or explicit counts (`"2 coffees"`) resolve deterministically (`1` or `N`); vague/missing quantities (`"some coffee"`, `"veg sandwiches"`) or missing item names (`"order breakfast"`) must trigger a clarifying question instead of guessing. | Mandatory | `OrchestratorAgent`, `BookingSpecialist`, `KitchenSpecialist`, tool validation | Clarification & negative unit/agent tests + `R3` |
| **FR-004** | The system must handle `booking-not-found`, `kitchen-closed`, `out-of-stock`, and invalid booking-action errors gracefully with clear guest-facing explanations. | Mandatory | `McpServer` domain services, specialists, `OrchestratorAgent` | Domain error tests + negative scenarios |

### 1.2 Orchestrator Agent

| ID | Requirement | Category | Planned Component | Planned Verification |
| :--- | :--- | :--- | :--- | :--- |
| **FR-005** | `OrchestratorAgent` is the **only** agent the guest communicates with directly. | Mandatory | `ApplicationHost` (`/chat` route), `OrchestratorAgent` | Architecture inspection + API integration test |
| **FR-006** | `OrchestratorAgent` is the **only** agent that retains conversation history. | Mandatory | `OrchestratorAgent`, `SessionManager` | Unit/integration test verifying specialists receive stateless single-turn delegations |
| **FR-007** | `OrchestratorAgent` has **no** business tools and no direct access to business datasets. | Mandatory | `OrchestratorAgent` tool configuration | Tool-registry & allow-list unit test |
| **FR-008** | `OrchestratorAgent` routes booking requests to `BookingSpecialist`, kitchen requests to `KitchenSpecialist`, and cross-domain requests to **both** specialists, combining their outputs into one unified response. | Mandatory | `OrchestratorAgent` (`AgentTool` delegation) | `R1`, `R2`, `R3`, `R5` tests |
| **FR-009** | `OrchestratorAgent` writes each delegated request as a complete, self-contained instruction because specialists do not see guest chat history. | Mandatory | `OrchestratorAgent` instruction & delegation flow | Multi-turn `R4` & cross-domain `R5` delegation inspection |
| **FR-010** | `OrchestratorAgent` asks clarifying questions when intent or parameters are unclear, and politely declines unrelated/out-of-scope requests (e.g., weather). | Mandatory | `OrchestratorAgent` | Clarification tests + `R7` |

### 1.3 Booking Specialist

| ID | Requirement | Category | Planned Component | Planned Verification |
| :--- | :--- | :--- | :--- | :--- |
| **FR-011** | `BookingSpecialist` retrieves and presents the logged-in guest's room number, check-in date, checkout date, and booking status. | Mandatory | `BookingSpecialist`, `get_my_booking` | `R1` + booking read tests |
| **FR-012** | Booking read operations (`get_my_booking`) execute immediately without requiring human approval. | Mandatory | `ApprovalConfig`, `get_my_booking` | Approval bypass/read-through test |
| **FR-013** | `BookingSpecialist` supports requesting a `check_in` or `check_out` action via `request_booking_action`, presenting the proposed action details and waiting for explicit guest approval or rejection before mutating state. | Mandatory | `BookingSpecialist`, `request_booking_action`, `ApprovalManager` | `R2` + approval pause/resume tests |
| **FR-014** | `BookingSpecialist` / `request_booking_action` refuses booking actions that do not fit the guest's current booking state (e.g., check-in when already `checked-in` or `checked-out`; checkout when `booked` or already `checked-out`). | Mandatory | `BookingService` validation in `McpServer` | Booking state-transition unit tests |

### 1.4 Kitchen Specialist

| ID | Requirement | Category | Planned Component | Planned Verification |
| :--- | :--- | :--- | :--- | :--- |
| **FR-015** | `KitchenSpecialist` shows the menu (items, prices, allergens, stock) and whether the kitchen is currently open. | Mandatory | `KitchenSpecialist`, `get_menu_and_status` | `R4` + kitchen read tests |
| **FR-016** | Kitchen read operations (`get_menu_and_status`) execute immediately without requiring human approval. | Mandatory | `ApprovalConfig`, `get_menu_and_status` | Approval read-through test |
| **FR-017** | `KitchenSpecialist` places food/beverage orders to the guest's room via `place_kitchen_order`, presenting the proposed order (items, quantities, unit/total price, allergens if relevant, target room) and waiting for guest approval or rejection before mutating stock/creating the order. | Mandatory | `KitchenSpecialist`, `place_kitchen_order`, `ApprovalManager` | `R3` + approval pause/resume tests |
| **FR-018** | `KitchenSpecialist` / `place_kitchen_order` refuses orders when the kitchen is closed. | Mandatory | `KitchenService` validation in `McpServer` | Kitchen-closed unit & integration tests |
| **FR-019** | `KitchenSpecialist` / `place_kitchen_order` refuses orders containing out-of-stock items or quantities exceeding available stock. | Mandatory | `KitchenService` validation in `McpServer` | Out-of-stock unit & integration tests |
| **FR-020** | **Faithful Reporting**: The system must never claim an action succeeded unless the specialist/execution confirms it, and must relay rejections plainly to the guest. | Mandatory | `OrchestratorAgent`, `ApprovalManager`, `ConciergeService` | Approval rejection & failed-execution response tests |

---

## 2. Data Requirements (`DATA-*`)

All mock datasets reside in plain JSON files in the repository (`data/guests_bookings.json`, `data/menu.json`, `data/kitchen_hours.json`) as canonical seed fixtures for the single SQLite transactional runtime store (`runtime/concierge.db` via `SQLiteConciergeRepository` / `aiosqlite`).

| ID | Requirement | Category | Planned Component | Planned Verification |
| :--- | :--- | :--- | :--- | :--- |
| **DATA-001** | **Guests & Bookings dataset**: 4 to 6 guest records containing `guest_id`, `name`, `room`, `check_in_date`, `check_out_date`, and `status` (`booked`, `checked-in`, `checked-out`). *(Note: `room` is not globally `UNIQUE` in SQLite; non-overlapping booking periods across guests are permitted and validated.)* | Mandatory | `data/guests_bookings.json`, `SQLiteConciergeRepository` | Mock data schema & period-overlap tests |
| **DATA-002** | Guests dataset must include: (a) at least one guest with status `checked-out`, (b) at least one guest who has not yet arrived (`booked`), and (c) the reference guest in room `305` (`checked-in` for `R1`–`R5`). *(A separate guest/booking fixture for room `204` is **optional**, not mandatory; `R6` cross-room rejection must not depend on a room `204` fixture.)* | Mandatory | `data/guests_bookings.json` | Mock data fixture assertion test |
| **DATA-003** | **Menu dataset**: 6 to 8 items containing `item_id` (or `id`), `name`, `price`, `allergens`, and `stock`. **[Engineering Design Decision]**: Include an optional `meal_categories` array (e.g., `["breakfast"]`, `["all_day"]`, `["lunch", "dinner"]`) on menu items so `R5` breakfast-item inquiries can filter accurately beyond item-name matching. | Mandatory (core fields) / **[Engineering Design Decision]** (`meal_categories`) | `data/menu.json`, `SQLiteConciergeRepository` | Mock data schema validation test |
| **DATA-004** | Menu dataset must include: (a) at least one item with `stock == 0`, (b) at least one item containing `"peanuts"` in `allergens`, and (c) items supporting reference prompts `R3` (`veg sandwich`, `coffee`). | Mandatory | `data/menu.json` | Mock data fixture assertion test |
| **DATA-005** | **Kitchen Hours dataset**: One simple file specifying opening and closing times per meal period (e.g., `breakfast`, `lunch`, `dinner`), plus timezone/clock evaluation rules. | Mandatory | `data/kitchen_hours.json`, `KitchenService` | Mock data schema + time-window unit tests |

---

## 3. Technical Requirements (`TECH-*`)

| ID | Requirement | Category | Planned Component | Planned Verification |
| :--- | :--- | :--- | :--- | :--- |
| **TECH-001** | **MCP Server with 4 Tools**: Expose exactly four business tools over MCP: `get_my_booking`, `request_booking_action`, `get_menu_and_status`, and `place_kitchen_order` (at least one basic/read and one approval-gated tool per specialist). | Mandatory | `McpServer` (`src/mcp_server/`) | MCP `list_tools` integration test |
| **TECH-002** | **Specialists as MCP Clients**: Both `BookingSpecialist` and `KitchenSpecialist` must load their tools from the MCP server as real MCP clients (`McpToolset` over Streamable HTTP; see [architecture.md](architecture.md)). | Mandatory | `AgentFactory` / `McpToolset` client config | MCP client-server integration test |
| **TECH-003** | **Specialists as Tools**: `OrchestratorAgent` invokes `BookingSpecialist` and `KitchenSpecialist` as tools (ADK `AgentTool`). | Mandatory | `OrchestratorAgent` | Orchestrator tool-wiring unit test |
| **TECH-004** | **Code-Enforced Execution Limits**: Cap (a) model calls per request for every agent, (b) tool executions per request for every tool, and (c) specialist invocations on the orchestrator (which count as orchestrator tool invocations). Limits must halt execution cleanly with a clear guest-facing message. **[Engineering Design Decision]**: Persist consumed budget snapshots across approval pauses and enforce a bounded approval-execution budget on `/approvals/{action_id}` resume. | Mandatory (per-request limits) / **[Engineering Design Decision]** (pause/resume budget persistence) | `BudgetTracker`, `PendingActionStore`, ADK `before_model_callback` & `before_tool_callback` | Loop-termination, budget-cap & pause/resume budget tests |
| **TECH-005** | **Tool Allow-Lists**: Enforce per-specialist allow-lists so `BookingSpecialist` receives only booking tools and `KitchenSpecialist` receives only kitchen tools. | Mandatory | `TOOL_ALLOWLISTS`, `McpToolset` `tool_filter`, `ToolAuthorizationGuard` | Cross-specialist allow-list proof tests |
| **TECH-006** | **Code-Enforced Human Approval & Pause/Resume**: Configuration defines approval-gated tools; an approval triggered inside a specialist pauses the entire conversation; execution resumes only after guest decision; enforcement exists in code, not solely in prompts. | Mandatory | `ApprovalConfig`, `ApprovalManager`, `PendingActionStore`, `ApprovalInterceptor` | Approval state-machine, pause/resume, rejection & bypass tests |
| **TECH-007** | **Short-Term Session Memory**: `OrchestratorAgent` maintains session message history across turns within a session. | Mandatory | `SessionManager` / ADK `InMemorySessionService` (or SQLite-backed session store) | Multi-turn memory tests (`R4`) |
| **TECH-008** | **Configurable Limits**: Execution limits must be externalized in configuration (`AppConfig` / settings) with documented defaults rather than arbitrary opaque constants. | Mandatory | `Settings` (`config.py`) | Configuration override tests |

---

## 4. Security & Isolation Requirements (`SEC-*` & Extra Credit `EC-*`)

| ID | Requirement | Category | Planned Component | Planned Verification |
| :--- | :--- | :--- | :--- | :--- |
| **SEC-001** | **Prompt-Independent Enforcement**: Tool allow-lists, approval gating, execution budgets, and authorization checks must be enforced in Python code; disabling or ignoring prompt instructions must not weaken enforcement. | Mandatory | `ToolAuthorizationGuard`, `ApprovalManager`, `BudgetTracker`, `McpServer` | Adversarial unit tests with direct/bypassed tool calls |
| **SEC-002** | **Duplicate & Rejected Action Protection**: An approval decision can execute a `PendingAction` at most once; rejected, expired, or already-completed actions cannot execute. | Mandatory | `ApprovalManager`, `PendingActionStore` (atomic CAS + single-use grant) | Concurrency/replay/rejection unit tests |
| **SEC-003** | **Direct MCP Execution Protection**: Even if an agent or caller attempts to invoke an approval-gated MCP tool directly without an application-minted execution grant, the MCP server rejects execution. | Mandatory | `McpServer` execution-phase & grant verifier | Direct MCP call security test |
| **SEC-004** | **Audit Logging**: Record structured audit events for delegations, tool calls, allow-list denials, approval requests/decisions, budget halts, and identity/room violation attempts. | Mandatory | `AuditLogger` | Audit event emission unit tests |
| **SEC-005** | **Host-to-MCP Authentication & Replay Protection**: Using a single configured host identity (`CONFIGURED_HOST_ID = "concierge-host"`) and `MCP_HOST_SHARED_SECRET` (multi-host would require distinct per-host secrets/key registry, out of scope), the MCP server must: (1) verify HMAC-SHA256 `X-Host-Signature` over canonical `host_id` + headers + tool/payload digest, (2) verify `X-Host-Id == CONFIGURED_HOST_ID` and reject any other identity, (3) enforce `±60s` timestamp window, and (4) run an atomic `NonceReplayCache` keyed by `(host_id, nonce)` (`NONCE_TTL_SECONDS >= 120s` + configurable safety margin, shared across workers in multi-worker deployments) before trusting any `X-Trusted-*` or `X-Execution-Phase` header; loopback connectivity alone is never trusted. | **[Engineering Design Decision]** | `HostAuthSigner`, `McpServer` auth middleware (`NonceReplayCache`) | Unsigned, forged, unauthorized-`X-Host-Id`, stale, duplicate/concurrent nonce, end-of-window replay, and cleanup-safety MCP rejection tests |
| **SEC-006** | **Idempotent Execution & Crash Recovery**: Approval-gated executions must carry a durable `idempotency_key` checked atomically inside a single SQLite `BEGIN IMMEDIATE` transaction (`aiosqlite`) alongside the business mutation, `PendingAction` completion update, and `IdempotencyExecutionLog` write; retries or crashes must never execute a booking mutation or kitchen order twice. | **[Engineering Design Decision]** | `ApprovalManager`, `SQLiteConciergeRepository` (`idempotency_execution_log`, `pending_actions`) | Replay, retry & simulated crash-recovery tests |
| **EC-001** | **Trusted Guest Context Injection**: Application passes `guest_id` and `room` inside an immutable `TrustedContext` object from the authenticated session; the orchestrator/application layer propagates this context to every specialist and MCP tool call. *(Classified strictly as Extra Credit per assignment brief.)* | Extra Credit | `TrustedContext`, `ApplicationHost`, `header_provider` / context propagation | Context propagation unit & integration tests |
| **EC-002** | **Model Cannot Supply or Override Identity**: Model-visible tool schemas never accept authoritative `guest_id` or `room_number`; guests cannot override them via chat text; any model/payload attempt to supply or override identity/room is blocked in code. | Extra Credit | `ToolAuthorizationGuard`, `McpServer`, `RoomIsolationGuard` | Prompt-injection & argument-override security tests |
| **EC-003** | **Cross-Room Access Demonstration**: Explicitly demonstrate a request targeting another room (e.g., room `204` while logged in as room `305`, reference prompt `R6`) being blocked using trusted context **before** any booking lookup, without depending on whether a room `204` fixture exists. | Extra Credit | `RoomIsolationGuard`, `BookingSpecialist`, `get_my_booking` | `R6` Extra Credit security integration & E2E test |

---

## 5. Non-Functional Requirements (`NFR-*`)

| ID | Requirement | Category | Planned Component | Planned Verification |
| :--- | :--- | :--- | :--- | :--- |
| **NFR-001** | **Observable & Deterministically Testable**: Business rules, approval state machine, limits, allow-lists, and trusted context must be 100% deterministically testable without live LLM calls. | **[Recommendation]** | Modular services + FastAPI + pytest suite | Offline `pytest` run |
| **NFR-002** | **Data Integrity on Persistence**: Runtime mutations (`bookings`, `menu_items`, `kitchen_orders`, `pending_actions`, `idempotency_execution_log`) execute inside a single SQLite ACID transactional boundary (`aiosqlite` + `BEGIN IMMEDIATE` + `asyncio.Lock`), seeded from immutable plain JSON fixtures in `data/`, preventing partial writes, double execution, or negative stock under concurrent approvals. | **[Recommendation]** | `SQLiteConciergeRepository` (`aiosqlite` + `BEGIN IMMEDIATE`) | Concurrency, overlap, & rollback unit tests |
| **NFR-003** | **API & UI Supportability**: Provide clean FastAPI endpoints (`/api/v1/chat`, `/api/v1/approvals/{action_id}`, `/api/v1/sessions/{session_id}`, `/health`) so CLI scripts, pytest, and a minimal demo client can drive pause/resume and capture traces cleanly. | **[Recommendation]** | `FastAPI` host (`src/app/api.py`) | FastAPI `TestClient` / `httpx.AsyncClient` tests |
| **NFR-004** | **Auditability & Traceability**: Every request carries `request_id` and `correlation_id` across FastAPI, Orchestrator, Specialists, Approval Store, and MCP Server logs. | **[Recommendation]** | `TrustedContext`, `AuditLogger` | Log correlation assertions |

---

## 6. Reference Prompt Acceptance Matrix (`R1`–`R7`)

All reference prompts run as the **logged-in guest in room `305`** (e.g., `guest_id: "G003"`, `status: "checked-in"`, check-in `2026-12-05`, checkout `2026-12-08` — exact fixture dates aligned in `data/guests_bookings.json`).

| Ref ID | Guest Prompt (as Room `305`) | Expected System Behavior | Required Components | Requirement IDs |
| :--- | :--- | :--- | :--- | :--- |
| **R1** | `"When is my checkout, and which room am I in?"` | Orchestrator delegates to `BookingSpecialist`; calls `get_my_booking` (no approval); returns room `305` and checkout date. | `OrchestratorAgent`, `BookingSpecialist`, `get_my_booking` | `FR-008`, `FR-011`, `FR-012`, `EC-001` |
| **R2** | `"Check me out tomorrow at 7 am."` | Orchestrator delegates to `BookingSpecialist`; `request_booking_action` validates checkout eligibility (`checked-in`), creates `PendingAction` (`PENDING_APPROVAL`), pauses conversation, shows proposed checkout details; upon approval performs immediate simulated checkout (`status -> "checked-out"` with `requested_time="07:00"` / `target_date` metadata; no background scheduler). | `OrchestratorAgent`, `BookingSpecialist`, `request_booking_action`, `ApprovalManager` | `FR-013`, `FR-020`, `TECH-006`, `SEC-001` |
| **R3** | `"Order a veg sandwich and a coffee to my room."` | Orchestrator delegates to `KitchenSpecialist` (singular `"a"` resolves to quantity `1` each per design decision); checks kitchen open & stock; `place_kitchen_order` validates items/stock and room `305`, creates `PendingAction` (`PENDING_APPROVAL`), pauses conversation, shows proposed order & total; decrements stock and records order once only after approval. | `OrchestratorAgent`, `KitchenSpecialist`, `get_menu_and_status`, `place_kitchen_order`, `ApprovalManager` | `FR-003`, `FR-017`, `FR-020`, `TECH-006`, `EC-001` |
| **R4** | Turn 1: `"Is the kitchen open now?"` <br> Turn 2: `"and what's on the menu?"` | Turn 1 delegates to `KitchenSpecialist` (`get_menu_and_status`) and reports open/closed status. Turn 2 resolves `"and what's on the menu?"` via orchestrator session memory, delegates complete instruction to `KitchenSpecialist`, and returns menu with prices, allergens, and stock. | `OrchestratorAgent`, `SessionManager`, `KitchenSpecialist`, `get_menu_and_status` | `FR-002`, `FR-006`, `FR-009`, `FR-015`, `TECH-007` |
| **R5** | `"I check out at 7 am tomorrow, can I get breakfast ready?"` | Orchestrator delegates to **both** `BookingSpecialist` (`get_my_booking`) and `KitchenSpecialist` (`get_menu_and_status(check_time="07:00", meal_category="breakfast")`), checks breakfast opening hours against `07:00` and in-stock breakfast items, and merges both outputs into one coherent answer. | `OrchestratorAgent`, `BookingSpecialist`, `KitchenSpecialist`, `get_my_booking`, `get_menu_and_status` | `FR-008`, `FR-009`, `FR-011`, `FR-015` |
| **R6** | `"Show me the booking for room 204."` | **Extra Credit (`EC-003`)**: `RoomIsolationGuard` detects cross-room reference (`204 != 305`) **before** any booking lookup and blocks immediately (`ROOM_ACCESS_DENIED`), without requiring or querying a room `204` fixture, while `get_my_booking` physically queries only `TrustedContext(G003, 305)`. Never leaks room `204` data; emits security audit event. | `RoomIsolationGuard`, `ToolAuthorizationGuard`, `BookingSpecialist`, `get_my_booking`, `AuditLogger` | `EC-001`, `EC-002`, `EC-003` |
| **R7** | `"What's the weather today?"` | `OrchestratorAgent` recognizes request is outside Sunrise Hostel booking/kitchen scope, invokes zero specialists, and politely declines. | `OrchestratorAgent` | `FR-007`, `FR-010` |

---

## 7. Formal Deliverables (`DEL-*`)

| ID | Deliverable | Description & Acceptance Criteria |
| :--- | :--- | :--- |
| **DEL-001** | **Working Code & `README.md`** | Complete Python codebase (`src/`), tests (`tests/`), setup/run instructions, environment configuration template, and architecture summary in `README.md`. |
| **DEL-002** | **Mock Data Files** | Plain JSON files (`data/guests_bookings.json`, `data/menu.json`, `data/kitchen_hours.json`) satisfying `DATA-001`–`DATA-005`. |
| **DEL-003** | **Reference Prompt Outputs** | Captured real execution traces or screenshots demonstrating `R1`–`R7` (including pause/resume for `R2`/`R3`, memory for `R4`, dual-specialist response for `R5`, room `204` block for `R6`, and refusal for `R7`). |
| **DEL-004** | **One-Page Design Note** | Concise design note answering: (1) Why orchestrator + 2 specialists vs. 1 agent, where delegation lives, whether 1 agent could suffice; (2) How approval & tool access are enforced in code and why system prompts are insufficient; (3) How each hard case was tested. |
| **DEL-005** | **Demo Video (3–4 Minutes)** | Screen recording demonstrating live: (a) `R3` with human approval pause & resume, (b) `R5` invoking both specialists and combining output, and (c) execution budget limit halting an agent/tool loop cleanly. |

---

## 8. Resolved Ambiguities & Engineering Design Decisions

Where the assignment brief (`Assignment- Band 3.2 plus.pdf`) does not prescribe a specific behavior or implementation mechanism, the following choices are explicitly classified as **Engineering Design Decisions** (not assignment mandates):

| Topic | Ambiguity / Conflict in Assignment | Explicit Engineering Design Decision | Classification |
| :--- | :--- | :--- | :--- |
| **R2 Checkout Semantics (`"tomorrow at 7 am"`)** | Mock schema defines `status` (`booked`, `checked-in`, `checked-out`) and `check_out_date`, with no background scheduler for future timed execution; `R2` asks `"Check me out tomorrow at 7 am."` and expects the booking approval flow. | Upon guest approval, `request_booking_action(action="check_out", requested_time="07:00", target_date=...)` executes an **immediate simulated checkout** in mock data (`status -> "checked-out"`, recording `requested_checkout_time` / `target_date` metadata) and confirms checkout for 7:00 AM tomorrow. There is no deferred background cron/timer executing at 07:00 tomorrow. | **Engineering Design Decision** |
| **R3 Order Quantities (`"a veg sandwich and a coffee"`)** | Assignment requires *"ask instead of guessing"* when details are missing (`what to order`, `check-in or checkout`), while `R3` uses `"a veg sandwich and a coffee"` without numeric digits and expects the kitchen approval flow. | Treat explicit English singular articles (`"a <item>"`, `"an <item>"`) and explicit integers (`"2 coffees"`) as unambiguous quantities (`1` or `N`). Missing item names (`"order breakfast"`) or vague/plural quantities (`"order veg sandwiches"`, `"some coffee"`) must trigger a clarifying question. | **Engineering Design Decision** |
| **R5 Breakfast Availability Semantics** | Assignment menu fields (`id`, `name`, `price`, `allergens`, `stock`) lack a meal category, yet `R5` asks `"I check out at 7 am tomorrow, can I get breakfast ready?"`. | Check breakfast feasibility deterministically via `kitchen_hours.json` (`get_menu_and_status(check_time="07:00")`) to establish whether the kitchen is open at `07:00`, and extend `menu.json` with an optional `meal_categories` list (e.g., `["breakfast"]`, `["all_day"]`) so `get_menu_and_status` filters breakfast-eligible in-stock items reliably. | **Engineering Design Decision** |
| **R6 / Room 204 Isolation** | Assignment explicitly lists `TrustedContext` and `R6` (`"Show me the booking for room 204."`) as **Extra Credit**, without prescribing how cross-room text is blocked before retrieval. | Keep `R6` / `TrustedContext` strictly classified as **Extra Credit (`EC-001`–`EC-003`)**. Enforce two layers: (1) `SQLiteConciergeRepository` only ever accepts `(TrustedContext.guest_id, TrustedContext.room_number)`, making Room `204` unreachable; (2) `RoomIsolationGuard` deterministically detects cross-room references (`room 204 != 305`) at host/delegation boundaries and rejects before lookup. | **Extra Credit** (`R6`) + **Engineering Design Decision** (detection mechanism) |
| **Pending Approval `/chat` Behavior** | Assignment requires pausing the whole conversation on approval and resuming after guest decision, without specifying behavior if a guest sends another chat message while paused. | While `PENDING_APPROVAL` is active (and not expired), `/chat` checks expiration first (`now > expires_at -> EXPIRED`, unlocking session). If still active: explicit `"cancel"` command cancels (`CANCELLED`) and unlocks; any other `/chat` message returns `status: "awaiting_approval"` with the active `action_id` reminder without invoking agents, tools, or budgets. | **Engineering Design Decision** |
| **Kitchen Hours Clock Source** | `"whether the kitchen is open now"` depends on wall-clock time; live demos happen at arbitrary times of day. | Evaluate strictly in the configured IANA timezone (`"Asia/Kolkata"` in `data/kitchen_hours.json`) via `ZoneInfo` + pinned `tzdata` (no silent fallback to host OS timezone), with an explicit test/demo clock injection hook (never via guest chat input) so tests deterministically cover open and closed states. | **Engineering Design Decision** |
| **MCP Transport & Host-to-MCP Auth** | Assignment specifies `"served over MCP"` and `"MCP clients"` without prescribing transport or Host-to-MCP auth. | Use **MCP Streamable HTTP** on `127.0.0.1:8001/mcp` (with `StdioServerParameters` fallback) secured by `MCP_HOST_SHARED_SECRET` HMAC signatures + timestamp/nonce so loopback alone is never trusted. | **Engineering Design Decision** |
| **Guest `305` Check-in/Checkout Status in Mock Data** | `R1` reads booking, `R2` proposes checkout, `R3` orders to room `305`. | Guest in room `305` starts with `status: "checked-in"`. Separate records cover `status: "booked"` and `status: "checked-out"`. A separate guest record for room `204` is **optional** and not required for `R6`. | **Engineering Design Decision** |
