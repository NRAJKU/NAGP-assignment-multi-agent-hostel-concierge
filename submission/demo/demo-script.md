# Sunrise Hostel Concierge — Demo Script

**Duration:** 3 minutes 40 seconds

## 1. Introduction and Architecture (0:00–0:30)

**Show:**
- Architecture diagram.
- Application running.
- `/ready` response showing `status: ready`, `db_ok: true`.
- Swagger UI briefly.

**Narration:**

"Sunrise Hostel Concierge is a multi-agent AI application built using Google ADK, MCP Streamable HTTP, and FastAPI.

The Orchestrator is the only guest-facing agent. It delegates booking and kitchen operations to two specialized agents.

Each specialist has restricted MCP tool access, while guest identity and approval controls are enforced by the application."

## 2. R3 — Kitchen Order and Human Approval (0:30–1:40)

**Request:**

"Order a veg sandwich and a coffee to my room."

**Show:**
1. Guest G003, Room 305.
2. Order proposal: Veg Sandwich $6.50 + Coffee $3.00 = $9.50.
3. `status: awaiting_approval`.
4. Initial inventory: M001 = 8, M002 = 15.
5. Send another chat message while approval is pending; show that execution remains paused.
6. Approve the action.
7. Show completed order, `execution_attempts: 1`, `grant_consumed: true`.
8. Final inventory: M001 = 7, M002 = 14.

**Narration:**

"The application validates the order without changing inventory. It then pauses for explicit guest approval. Only after approval does it consume a single-use execution grant and place the order exactly once."

## 3. R5 — Parallel Specialists (1:40–2:35)

**Request:**

"I need to check out tomorrow at 7 AM. Also, can you confirm whether breakfast will be ready for me before I leave?"

**Show:**
1. Both specialist delegation events.
2. BookingSpecialist: `get_my_booking` and `request_booking_action`.
3. KitchenSpecialist: `get_menu_and_status`.
4. Breakfast query: `07:00`, `breakfast`.
5. Combined guest-facing response.
6. Budget snapshot showing:
   - `booking_specialist_calls: 1`
   - `kitchen_specialist_calls: 1`
   - `get_my_booking_calls: 1`
   - `get_menu_and_status_calls: 1`
7. Checkout remains `awaiting_approval`.

**Narration:**

"The Orchestrator delegates both tasks to their respective specialists. The BookingSpecialist prepares the checkout proposal while the KitchenSpecialist checks breakfast availability. Both results are combined into one response. Checkout is not executed without approval."

## 4. Execution Budget Enforcement (2:35–3:20)

**Show:**
- Run the verified budget-exhaustion pytest test.
- Show `BUDGET_LIMIT_EXCEEDED`.
- Highlight:
  - `status: limit_reached`
  - `error_code: BUDGET_EXCEEDED`
  - `dimension: tool_calls`
- Briefly show the budget enforcement implementation in `src/agents/callbacks.py`.

**Narration:**

"Execution limits are enforced through application code and ADK callbacks, not just model instructions. When the configured budget is exhausted, execution is stopped instead of allowing an uncontrolled tool-call loop."

**Note:** This is a deterministic automated test, not a live guest request.

## 5. Closing (3:20–3:40)

**Show:**
- Repository structure.
- Final test summary: `71 passed, 0 failed, 0 skipped`.

**Narration:**

"Sunrise Hostel Concierge demonstrates multi-agent orchestration, MCP integration, trusted identity, human approval, execution grants, and request-budget enforcement.

Live verification covers R1–R4 before the R5 fix and R5–R7 after the fix. Deterministic evidence covers all seven scenarios, with 71 passing automated tests.

Thank you."