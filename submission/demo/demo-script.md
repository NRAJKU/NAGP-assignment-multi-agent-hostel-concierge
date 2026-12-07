# Demo Script — Sunrise Hostel Concierge
**Target duration: 3 minutes 40 seconds**

**Output:** `submission/demo/sunrise-hostel-concierge-demo.mp4`

---

## Segment 1 — Introduction & Architecture (0:00–0:30)

**Visual**
- Show the project architecture.
- Show the application startup.
- Show `/ready` returning `status: ready` and `db_ok: true`.
- Briefly show Swagger UI.

**Narration**

"Sunrise Hostel Concierge is a multi-agent AI application built using Google ADK, MCP Streamable HTTP, and FastAPI.

The Orchestrator is the only guest-facing agent and maintains conversation history. It delegates booking and kitchen operations to two specialized agents.

Each specialist has its own MCP tool allow-list and authenticated access to business operations. Guest identity is resolved from trusted server-side context, not from user prompts or model-generated arguments."

---

## Segment 2 — R3: Kitchen Order with Human Approval (0:30–1:40)

**Visual**
- Create a fresh session for G003, Room 305.
- Submit the kitchen order request.
- Show the approval proposal.
- Show the database stock before and after approval.

**Request**

"Order a veg sandwich and a coffee to my room."

**Narration and actions**

1. Show the response with `status: awaiting_approval`.
2. Highlight the order:
   - One Veg Sandwich: $6.50.
   - One Coffee: $3.00.
   - Total: $9.50.
   - Allergens: dairy and gluten.
3. Show that stock remains unchanged during validation: M001 = 8 and M002 = 15.
4. Send another chat message while approval is pending. Show that the conversation remains paused and no additional specialist or MCP calls occur.
5. Approve the action using the approval endpoint.
6. Show the completed order, order ID, `execution_attempts: 1`, and `grant_consumed: true`.
7. Show the updated stock: M001 = 7 and M002 = 14.

**Narration**

"The system validates the order without mutating inventory. It then pauses for explicit guest approval. Only after approval is a single-use execution grant consumed and the order placed. This prevents unauthorized execution and duplicate order placement."

---

## Segment 3 — R5: Parallel Specialist Execution and Combined Response (1:40–2:35)

**Visual**
- Create a fresh session.
- Submit the combined checkout and breakfast request.
- Show audit events and the final API response.

**Request**

"I need to check out tomorrow at 7 AM. Also, can you confirm whether breakfast will be ready for me before I leave?"

**Narration and actions**

1. Show both `SPECIALIST_DELEGATED` events.
2. Show BookingSpecialist performing the booking lookup and creating the checkout proposal.
3. Show KitchenSpecialist checking breakfast using:
   - `check_time: 07:00`
   - `meal_category: breakfast`
4. Highlight the budget snapshot:
   - `booking_specialist_calls: 1`
   - `kitchen_specialist_calls: 1`
   - `get_my_booking_calls: 1`
   - `get_menu_and_status_calls: 1`
5. Show the combined guest-facing response confirming breakfast availability and presenting the checkout approval request.
6. Highlight `status: awaiting_approval`.

**Narration**

"Both specialists execute independently in parallel. The Orchestrator collects their results and returns a unified response. The guest receives the breakfast information while the checkout remains pending approval. No checkout mutation occurs before approval."

---

## Segment 4 — Execution Budget Enforcement (2:35–3:20)

**Visual**
- Show the verified automated budget-exhaustion test.
- Show the budget limit and resulting API response or test assertions.
- Show the corresponding `BUDGET_LIMIT_EXCEEDED` audit event.

**Narration and actions**

1. Explain that the BudgetTracker enforces limits through ADK callbacks.
2. Show a request reaching its configured tool-call limit.
3. Highlight:
   - `status: limit_reached`
   - `error_code: BUDGET_EXCEEDED`
   - `dimension: tool_calls`
   - The relevant budget snapshot.
4. Briefly show that session history is repaired after an interrupted model turn.

**Narration**

"Execution budgets are enforced in application code rather than relying on model instructions. When a request reaches its limit, the application terminates it cleanly instead of allowing an uncontrolled tool-call loop."

---

## Segment 5 — Closing Summary (3:20–3:40)

**Visual**
- Show the repository structure.
- Show the final pytest summary.

**Narration**

"To summarize, Sunrise Hostel Concierge demonstrates multi-agent orchestration, MCP-based business operations, trusted guest identity, human approval, single-use execution grants, request budgets, duplicate-retry protection, and parallel specialist execution.

All seven reference scenarios are covered end-to-end across deterministic automated tests and documented runs, and the full automated regression suite reports 71 passed, 0 failed, and 0 skipped tests.

Thank you."
