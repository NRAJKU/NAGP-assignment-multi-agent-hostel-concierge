# R4 — Multi-Turn Kitchen Follow-Up

- **Execution Mode**: Deterministic offline (`DeterministicConciergeLlm` `BaseLlm` stubs + live FastAPI/ADK/MCP/SQLite; clock pinned to `2026-12-07 08:30 IST`)
- **Live Gemini Status**: Pending local execution with `GOOGLE_API_KEY`
- **Session ID**: `ev_r4`

## Turn 1 — `"Is the kitchen open now?"`
- **Request ID**: `req_6aefe2b8715f`
- **Invocation Counts (`budget_snapshot`)**: `orchestrator_model_calls: 2`, `kitchen_specialist_calls: 1`, `kitchen_specialist_model_calls: 2`, `get_menu_and_status_calls: 1`, `booking_specialist_calls: 0`
- **Captured Message**: Confirmed `"Kitchen is open."` alongside current stock & prices (`Veg Sandwich` stock `7`, `Coffee` stock `14` reflecting prior `R3` order).

## Turn 2 — `"and what's on the menu?"`
- **Request ID**: `req_821f00e7d52b`
- **Session Memory Resolution**: `OrchestratorAgent` resolved the elliptical follow-up from `InMemorySessionService` history and passed a complete self-contained delegation instruction (`"Show the Sunrise Hostel kitchen menu with prices, allergens, and stock."`) to stateless `KitchenSpecialist`.
- **Invocation Counts (`budget_snapshot`)**: `orchestrator_model_calls: 2`, `kitchen_specialist_calls: 1`, `kitchen_specialist_model_calls: 2`, `get_menu_and_status_calls: 1`, `booking_specialist_calls: 0`
- **Captured Message**: `"Kitchen is open. Menu: Veg Sandwich ($6.5, stock=7, allergens=['gluten', 'dairy']), Coffee ($3.0, stock=14, allergens=[]), Peanut Butter Toast ($4.5, stock=5, allergens=['peanuts', 'gluten']), Masala Omelette ($5.5, stock=0, allergens=['eggs']), Masala Chai ($2.5, stock=12, allergens=['dairy']), Paneer Wrap ($7.5, stock=6, allergens=['gluten', 'dairy']), Vegetable Biryani ($9.0, stock=4, allergens=[])"`

## Database Side Effects & Isolation Check
- **Database Side Effects**: None (read-only operations, no approvals created)
- **Specialist Isolation Test**: Unit test `test_orchestrator_wiring_mcp_allowlists_and_history_isolation` separately proves `KitchenSpecialist` received `len(contents) == 1` with zero Turn 1 guest messages.

## Verification Reference
- **Tests**: `tests/integration/test_e2e_reference_prompts.py::test_e2e_r1_r2_r4_r5_r6_r7_and_clarification` and `tests/unit/test_agents_wiring_and_callbacks.py::test_orchestrator_wiring_mcp_allowlists_and_history_isolation`
