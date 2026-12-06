# GEMINI.md — Engineering Rules for Sunrise Hostel Concierge

This file defines the permanent engineering rules, architectural boundaries, and verification standards for future Antigravity coding sessions in `C:\NAGP\Hostel-Concierge`.

---

## 1. Project Purpose

**Sunrise Hostel Concierge — Multi-Agent AI Orchestrator** (NAGP Band 3.2+ Agentic AI Assignment, Task 1).

The system serves a logged-in hostel guest through a conversational AI orchestrator that delegates domain tasks to two isolated specialist agents (`BookingSpecialist` and `KitchenSpecialist`) backed by a Model Context Protocol (MCP) server exposing four business tools over plain JSON/CSV mock datasets.

The hostel domain is the setting; the assessed engineering concepts are:
1. Orchestrator pattern and single-turn / multi-turn delegation.
2. Specialists invoked as tools (`AgentTool` pattern).
3. Real tools served over MCP (MCP server + MCP client toolsets).
4. Code-enforced human-in-the-loop (HITL) approval with full conversation pause/resume.
5. Code-enforced safety: tool allow-lists, per-request execution budgets, and trusted guest identity/room isolation.

---

## 2. Authoritative Specification Documents & Repository Structure

### 2.1 Current Repository Files (Specification Milestone)

- `Assignment- Band 3.2 plus.pdf` — Original NAGP assignment brief (authoritative source for Task 1).
- [GEMINI.md](GEMINI.md) — Permanent engineering rules for Antigravity coding sessions.
- [README.md](README.md) — Repository overview (to be expanded in Phase 6).
- `docs/`:
  - [docs/requirements.md](docs/requirements.md) — Functional, non-functional, data, security, extra-credit, and deliverable requirements.
  - [docs/architecture.md](docs/architecture.md) — Component boundaries, MCP transport, ADK integration, memory, and request flows.
  - [docs/tool-contracts.md](docs/tool-contracts.md) — Exact schemas, validation rules, and trusted context rules for the four MCP tools.
  - [docs/approval-state-machine.md](docs/approval-state-machine.md) — Approval states, transitions, pause/resume, idempotent execution, and bypass prevention.
  - [docs/security-and-limits.md](docs/security-and-limits.md) — Trust boundaries, Host-to-MCP auth, allow-lists, budgets, concurrency, and audit logging.
  - [docs/test-strategy.md](docs/test-strategy.md) — Deterministic unit/integration/security tests, LLM evaluations, R1–R7 verification, and demo evidence.
  - [docs/specification-change-log.md](docs/specification-change-log.md) — Change log of specification corrections and design decisions.

> **Implementation Status (Phase 2 Complete)**: `pyproject.toml`, `.gitignore`, `data/*.json`, `src/domain/`, `tests/phase1_poc/`, and `tests/unit/` now exist. `src/app/`, `src/agents/`, and `src/mcp_server/` remain planned for Phases 3–5.

If a future code change requires altering a contract, update the relevant `docs/*.md` specification in the same change or request architectural review first.

---

## 3. Non-Negotiable Architecture Constraints

1. **Strict Agent Separation**:
   - `OrchestratorAgent` is the **only** agent that interacts with the guest and the **only** agent that retains session conversation history.
   - `OrchestratorAgent` must have **zero** business tools and **zero** direct access to mock data files.
   - `OrchestratorAgent` invokes `BookingSpecialist` and `KitchenSpecialist` as tools (ADK `AgentTool`).
   - `OrchestratorAgent` must pass complete, self-contained delegation instructions because specialists do **not** see the guest conversation history.
2. **Strict Specialist Tool Allow-Lists**:
   - `BookingSpecialist` receives **only** `get_my_booking` and `request_booking_action`.
   - `KitchenSpecialist` receives **only** `get_menu_and_status` and `place_kitchen_order`.
   - Neither specialist may ever discover, load, or invoke tools belonging to the other specialist.
3. **Exactly Four MCP Business Tools**:
   - The MCP server must expose **only** the four required business tools:
     1. `get_my_booking`
     2. `request_booking_action`
     3. `get_menu_and_status`
     4. `place_kitchen_order`
   - Do **not** add extra business tools to work around validation, approval, or reporting.
4. **Real MCP Protocol Integration**:
   - Tools must be served by a real MCP server using the Python MCP SDK (`mcp` / `FastMCP`) and loaded by specialists via real MCP client connections (e.g., ADK `McpToolset` over Streamable HTTP or stdio).
   - Never fake MCP by wrapping local Python functions directly as ADK `FunctionTool`s and calling them "MCP tools".
5. **Trusted Application / Host Layer**:
   - A trusted Python/FastAPI application layer owns guest authentication/session context, `TrustedContext` propagation, Host-to-MCP cryptographic authentication, approval enforcement, `PendingAction` & idempotency persistence, execution budgets, tool authorization, and audit logging.
   - Never rely on system prompts alone for approval gating, tool access control, execution limits, or room/guest isolation.
   - Never rely on loopback (`127.0.0.1`) or unsigned HTTP headers alone for Host-to-MCP trust.

---

## 4. Security & Safety Rules

1. **Trusted Guest Identity (Extra Credit — `EC-001`–`EC-003`) & Baseline Safety (`SEC-001`–`SEC-006`)**:
   - Per `Assignment- Band 3.2 plus.pdf`, `TrustedContext` injection and cross-room (`R6`) blocking are classified as **Extra Credit**, while prompt-independent enforcement, allow-lists, Host-to-MCP authentication, idempotent execution, and approval integrity are **Mandatory Baseline Security**.
   - `guest_id` and `room_number` must originate exclusively from the trusted application/session context (`TrustedContext`), never from LLM arguments or raw guest chat text.
   - Model-facing tool schemas must not accept `guest_id` or `room_number` as overrideable inputs; any attempt by a model, prompt, or payload to inject or override identity or access another room must be blocked deterministically in code without retrieving another guest's booking data, and audit-logged.
2. **Code-Enforced Human Approval & Idempotent Resume**:
   - A configuration (`APPROVAL_GATED_TOOLS`) controls which tools require guest approval (`request_booking_action`, `place_kitchen_order`).
   - Raising an approval must pause the entire conversation via a supported ADK pause/resume mechanism (verified by Phase 1 compatibility proof) and return the proposed action to the guest.
   - Execution may proceed **only** after an explicit guest approval decision transitions the `PendingAction` through `APPROVED -> EXECUTING` with a single-use signed grant and durable `idempotency_key`.
   - Rejected, expired, cancelled, or already-executed pending actions must never execute; retries or crash recovery must never execute a mutation twice.
   - **Faithful Reporting**: Never claim an action happened unless confirmed by execution, and always relay rejections plainly.
3. **Code-Enforced Execution Budgets (Including Pause/Resume Survival)**:
   - Every agent (`orchestrator`, `booking_specialist`, `kitchen_specialist`) must have a configurable per-request model-call cap.
   - Every tool (including specialist invocations on the orchestrator and each MCP tool) must have a configurable per-request execution cap.
   - Approval pauses must persist consumed budget snapshots and enforce a bounded approval-execution budget on `/approvals/{action_id}` resume so approval flows cannot bypass or reset limits.
   - Reaching any cap must halt execution deterministically with a clear user-facing message and an audit event.
4. **Secrets & Credentials**:
   - Never commit `.env` files, API keys (e.g., `GOOGLE_API_KEY`, `GEMINI_API_KEY`), or credentials. Use `.env.example` with placeholder values only.

---

## 5. Coding Principles (Python)

- Target environment: Python `.venv` (currently Python 3.14.5 — verify dependency compatibility before finalizing pins).
- Use explicit type annotations (`from __future__ import annotations`, `pydantic` v2 models / `dataclasses`) across all boundaries.
- Keep business logic pure and deterministic in testable service/repository modules beneath the MCP server and application layer; avoid burying domain rules inside prompt strings.
- Never duplicate logic across tools or specialists; share validation, error formatting, and single-transactional SQLite persistence helpers (`aiosqlite`, seeded from `data/*.json`) cleanly.
- Use structured JSON/dict error envelopes with explicit error codes (`BOOKING_NOT_FOUND`, `KITCHEN_CLOSED`, `OUT_OF_STOCK`, `INVALID_BOOKING_ACTION`, `UNAUTHORIZED_ROOM_ACCESS`, `APPROVAL_REQUIRED`, `BUDGET_EXCEEDED`, etc.).
- Preserve comments/docstrings unrelated to your changes.

---

## 6. Testing & Verification Rules

1. **Every Code Change Must Include Tests**:
   - Do not consider any implementation step complete without corresponding automated tests in `tests/`.
2. **Separate Deterministic Tests from LLM Evaluations**:
   - Deterministic unit, MCP integration, approval state-machine, budget-cap, allow-list, and security isolation tests must run offline without live Gemini API calls (using stubs/mocks or direct component calls).
   - End-to-end R1–R7 reference prompt evaluations using live Gemini may be marked appropriately (e.g., `@pytest.mark.live_llm`) and run with real credentials when capturing deliverables.
3. **Truthful Reporting**:
   - Report **only** test commands actually executed after the final edit and their exact observed pass/fail/skip counts.
   - Never fabricate execution traces, demo outputs, or passing test results.

---

## 7. Prohibited Shortcuts

- **Do NOT** give `OrchestratorAgent` direct access to `get_my_booking`, `request_booking_action`, `get_menu_and_status`, `place_kitchen_order`, or raw JSON/CSV files.
- **Do NOT** pass full guest chat history into `BookingSpecialist` or `KitchenSpecialist`.
- **Do NOT** enforce approval, budgets, or room isolation solely via prompt instructions.
- **Do NOT** mock MCP transport in production code paths; tests may use in-process/loopback real MCP server instances for integration tests.
- **Do NOT** silently mutate SQLite business state or mock data fixtures during validation-only (`PENDING_APPROVAL`) steps.
- **Do NOT** bypass `git` hygiene (never force-push, commit secrets, or commit `.venv/` / `__pycache__/`).

---

## 8. Incremental Implementation Order

When implementation begins (after specification approval), follow this gated sequence:

1. **Phase 1 — Environment & Compatibility Proof (Mandatory Gate)**: Pin and install dependencies (`google-adk`, `mcp`, `fastapi`, `uvicorn`, `pydantic`, `pytest`, `httpx`), verify Python 3.14.5 compatibility with `google-adk` + `mcp`, and execute a small compatibility proof verifying `AgentTool` + `McpToolset` + supported ADK pause/resume behavior (`ResumabilityConfig` vs. structured callback return) before building full application code.
2. **Phase 2 — Mock Data & Domain Layer**: Create JSON seed fixtures (`guests_bookings.json`, `menu.json`, `kitchen_hours.json`), single-transactional SQLite runtime repository (`SQLiteConciergeRepository` via `aiosqlite`), `tzdata` timezone determinism (`Asia/Kolkata`), and deterministic domain/persistence tests.
3. **Phase 3 — MCP Server & Tool Contracts**: Implement the 4-tool MCP server (`get_my_booking`, `request_booking_action`, `get_menu_and_status`, `place_kitchen_order`) and MCP protocol integration tests (including allow-list verification).
4. **Phase 4 — Trusted Application Layer (Budgets, Approval State Machine, Trusted Context, Audit)**: Implement `TrustedContext`, `ApprovalManager`/`PendingActionStore`, `BudgetTracker`, `ToolAuthorizationGuard`, and deterministic tests for state transitions, duplicate-approval prevention, rejection blocking, budget halts, and room-override blocking.
5. **Phase 5 — ADK Agents & FastAPI Host**: Implement `BookingSpecialist`, `KitchenSpecialist`, `OrchestratorAgent`, ADK callbacks/hooks, session memory, and FastAPI endpoints (`/chat`, `/approvals`, `/health`).
6. **Phase 6 — End-to-End Verification & Deliverables**: Run full deterministic test suite, execute live R1–R7 reference prompts, capture real traces/outputs, write the one-page design note, update `README.md`, and prepare the 3–4 minute demo walkthrough.

---

## 9. Git Practices

- Work on feature branches or clean incremental commits per phase (e.g., `feat/mock-data`, `feat/mcp-server`, `feat/approval-engine`, `feat/agents-api`).
- Include `.gitignore` for `.venv/`, `__pycache__/`, `.pytest_cache/`, `.env`, and runtime state/logs before committing code.
- Keep commit messages concise and accurate; never commit failing or untested code to `main`.
