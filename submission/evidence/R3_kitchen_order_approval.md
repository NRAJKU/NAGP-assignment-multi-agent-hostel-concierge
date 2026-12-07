# R3 — Kitchen Order with Human Approval

- **Execution Mode**: Deterministic offline (`DeterministicConciergeLlm` `BaseLlm` stubs + live FastAPI/ADK/MCP/SQLite)
- **Live Gemini Status**: Pending local execution with `GOOGLE_API_KEY`
- **Prompt**: `"Order a veg sandwich and a coffee to my room."`
- **Session / Request / Action ID**: `session_id: "ev_r3"` · `request_id: "req_c45dce38cd85"` · `action_id: "act_e2d7de6e7dff"`

## Invocation Counts (`budget_snapshot`)
- `orchestrator_model_calls`: `1`
- `kitchen_specialist_model_calls`: `1` · `kitchen_specialist_calls`: `1`
- `booking_specialist_model_calls`: `0` · `booking_specialist_calls`: `0`
- `place_kitchen_order_calls`: `1` (validation phase only; `0` MCP `execute` calls before approval)

## Approval State & Database Side Effects
1. **Before `/chat`**: `M001` (`Veg Sandwich`) stock = `8`, `M002` (`Coffee`) stock = `15`, `kitchen_orders` for `G003` = `0`.
2. **Paused (`PENDING_APPROVAL`)**: Stock remained `M001: 8`, `M002: 15`, `kitchen_orders` = `0`. While paused, any regular `/chat` turn returns `status: "awaiting_approval"` with `0` agent/tool calls.
3. **After `POST /api/v1/approvals/act_e2d7de6e7dff` (`decision: "approve"`)**:
   - `PendingAction.state`: `"COMPLETED"` (`grant_id: "grant_24dd0b85ca534d4e"`, `grant_consumed: true`, `execution_attempts: 1`, `idempotent_replay: false`).
   - `order_id`: `"ord_32bb1db65a"` inserted for `G003` / Room `"305"`, `total_price: 9.5`.
   - `M001` stock decremented once (`8 -> 7`), `M002` stock decremented once (`15 -> 14`), `kitchen_orders` count for `G003` = `1`.

## Captured Responses
- **Proposal (`/api/v1/chat`, `status: "awaiting_approval"`)**:
  `"Please approve or reject action act_e2d7de6e7dff: Order for Room 305: 1x Veg Sandwich ($6.50), 1x Coffee ($3.00). Total: $9.50. Allergens: dairy, gluten."`
- **Approval Confirmation (`/api/v1/approvals/act_e2d7de6e7dff`, `status: "completed"`)**:
  `"Action act_e2d7de6e7dff completed successfully: Order for Room 305: 1x Veg Sandwich ($6.50), 1x Coffee ($3.00). Total: $9.50. Allergens: dairy, gluten."`

## Verification Reference
- **Test**: `tests/integration/test_e2e_reference_prompts.py::test_e2e_r3_kitchen_order_pause_approve_stock_and_session_sync` (also verifies paused `/chat` and post-approval session sync turn)
- **Source**: `src/agents/callbacks.py`, `src/app/approval_manager.py`, `src/mcp_server/server.py` (`place_kitchen_order`)
