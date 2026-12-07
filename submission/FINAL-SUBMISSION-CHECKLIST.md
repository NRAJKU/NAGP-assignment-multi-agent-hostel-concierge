# Final Submission Checklist — Sunrise Hostel Concierge (Task 1)

This checklist reflects verified repository status for the final Task 1 submission package. Each required deliverable from [Assignment- Band 3.2 plus.pdf](../Assignment-%20Band%203.2%20plus.pdf) is categorized accurately as `COMPLETE`, `PARTIAL`, or `BLOCKED`.

---

## 1. Deliverable Completion Matrix

| # | Deliverable | Status | Verified Artifact(s) & Notes |
| :-: | :--- | :---: | :--- |
| **1** | **Working Code & `README.md`** | **COMPLETE** | `src/` (`domain/`, `mcp_server/`, `app/`, `agents/`), `.env.example`, runnable entrypoints (`.\.venv\Scripts\python.exe -m src.app.api` & `uvicorn src.app.api:create_app_from_env --factory`), and full [README.md](../README.md). |
| **2** | **Mock Data Files** | **COMPLETE** | Plain JSON seed fixtures in [data/guests_bookings.json](../data/guests_bookings.json) (5 guests: `checked-out`, `booked`, `checked-in`), [data/menu.json](../data/menu.json) (7 items: stock-`0` `M004`, `"peanuts"` allergen `M003`, `Veg Sandwich`, `Coffee`), and [data/kitchen_hours.json](../data/kitchen_hours.json) (`Asia/Kolkata` meals). Seeded cleanly into runtime SQLite (`runtime/concierge.db`). |
| **3** | **`R1`–`R7` Reference Prompt Traces / Outputs** | **PARTIAL** | All 7 deterministic offline traces are captured in `submission/evidence/` ([R1](evidence/R1_booking_lookup.md)–[R7](evidence/R7_out_of_scope_refusal.md), [evidence/README.md](evidence/README.md)) and verified alongside `test_e2e_r5_parallel_checkout_proposal_and_breakfast_check` in the 71-test E2E suite. Earlier live Gemini `R1`–`R4` runs preceded the `R5` parallel-suppression fix; post-fix live `R5` (`live-r5-retest-02`), `R6`, and `R7` are logged in `logs/audit.jsonl`, while separate post-fix live `R1`–`R4` re-runs were not executed. |
| **4** | **One-Page Design Note** | **COMPLETE** | [submission/design-note.md](design-note.md) answers all three assignment questions grounded directly in implemented classes, guards, and tests. |
| **5** | **3–4 Minute Demo Video** | **BLOCKED (Recording & Upload)** | [demo-script.md](demo/demo-script.md), [demo-runbook.md](demo/demo-runbook.md), and [demo-checklist.md](demo/demo-checklist.md) are ready. Actual `submission/demo/sunrise-hostel-concierge-demo.mp4` recording and external upload could not run here because no live `GOOGLE_API_KEY` or screen-capture tool is available in this headless environment. |

---

## 2. Verified Test Command & Results

- **Command**:
  ```powershell
  .\.venv\Scripts\python.exe -u -m pytest tests/unit tests/phase1_poc tests/integration -v
  ```
- **Observed Result**: **`71 passed, 0 failed, 0 skipped` in `35.45s`** (`49` ADK `plugins` deprecation warnings)
- **Scope Distinction**:
  - `tests/phase1_poc/`, `tests/unit/`, and `tests/integration/` execute deterministic offline verification against real MCP Streamable HTTP servers, SQLite `BEGIN IMMEDIATE` transactions, FastAPI HITL `/chat` + `/approvals`, ADK `Runner`, `AgentTool`, and `McpToolset`, using `BaseLlm` stubs (`ScriptedStubLlm`, `DeterministicConciergeLlm`, `AsyncBarrierStubLlm`) for agent turns (including frozen `2026-12-07` `Asia/Kolkata` date resolution, duplicate/terminal retry blocking, changed-parameter retries bounded by existing budgets, single-use grants, non-PII audit diagnostics, and `R5` parallel checkout proposal + `07:00`/`breakfast` synthesis in both completion orders via `test_e2e_r5_parallel_checkout_proposal_and_breakfast_check`).
  - Live Gemini (`gemini-3.5-flash-lite`) `R1`–`R4` passed prior to the `R5` parallel-suppression fix (`sess_45ad0b426efc`, `sess_391f70a62b3a`, `live-r4-session`). Following the `R5` fix, live audit logs verify `R5` (`live-r5-retest-02`), `R6` (`live-r6-session`), and `R7` (`live-r7-session`); separate post-fix live `R1`–`R4` re-runs and the demo MP4 (`NOT GENERATED`) remain pending local capture if needed.

---

## 2A. Final Repository Structure & Evidence Locations

```text
Hostel-Concierge/
├── README.md                                 # Deliverable 1
├── .env.example                              # Environment configuration template
├── data/                                     # Deliverable 2 (canonical JSON seed fixtures)
│   ├── guests_bookings.json
│   ├── menu.json
│   └── kitchen_hours.json
├── docs/                                     # Architecture, contracts, state machine, security, tests
├── src/
│   ├── domain/                               # Models, booking & kitchen services, SQLite repository
│   ├── mcp_server/                           # 4-tool MCPServer, HMAC auth, SQLite replay cache
│   ├── app/                                  # FastAPI host, ApprovalManager, guards, budgets, audit
│   └── agents/                               # OrchestratorAgent, BookingSpecialist, KitchenSpecialist, runtime
├── tests/
│   ├── phase1_poc/                           # Frozen Phase 1 ADK + MCP proof
│   ├── unit/                                 # Deterministic unit & ADK callback/M1 tests
│   └── integration/                          # MCP, FastAPI app layer & E2E R1-R7 tests
└── submission/
    ├── design-note.md                        # Deliverable 4 (one-page design note)
    ├── FINAL-SUBMISSION-CHECKLIST.md         # Phase 6 submission checklist
    ├── evidence/                             # Deliverable 3 (R1-R7 deterministic traces)
    │   ├── README.md
    │   ├── R1_booking_lookup.md
    │   ├── R2_checkout_approval.md
    │   ├── R3_kitchen_order_approval.md
    │   ├── R4_multi_turn_memory.md
    │   ├── R5_dual_specialist_breakfast.md
    │   ├── R6_cross_room_blocked.md
    │   └── R7_out_of_scope_refusal.md
    └── demo/                                 # Deliverable 5 (script, runbook & checklist)
        ├── demo-script.md
        ├── demo-runbook.md
        └── demo-checklist.md
```

---

## 3. Phase 1 Integrity Baseline Verification

All five files in `tests/phase1_poc/` match baseline commit `fa4cf194d04d5a56d30f240fb494aeb1ac10e134` with zero modifications:

| File | Verified SHA-256 |
| :--- | :--- |
| `tests/phase1_poc/__init__.py` | `B81625F4ED37DC78898925560FCAE1F238CC5C68DBEAB0C91118712342A9B800` |
| `tests/phase1_poc/mcp_hmac_poc.py` | `83DBCB66E91A0BE54A15E560DED21FEAFAFC6BD2006AF33492B3CB6DE308F9C1` |
| `tests/phase1_poc/test_adk_pause_resume_poc.py` | `18F2E3BCAA889DB17315A2C55EC85192BA8CACFE46373B67AE6B68A40248FEF8` |
| `tests/phase1_poc/test_mcp_hmac_asgi_poc.py` | `6150888C6EFFA87ECE6D9362099BEFFA3175EAAB4358C10BD858378372DE8D3C` |
| `tests/phase1_poc/test_mcp_streamable_http_poc.py` | `65365C2077E621ABFA0C2FB26AAC43584FD41D0C06B3C0B35A9757D98FA9FFDE` |

---

## 4. Known Operational Limitations

1. Default principal resolution (`principal_resolver=None`) maps callers to demo guest `G003` / Room `305`; multi-guest production use requires custom session/principal auth.
2. ADK `InMemorySessionService` history and `TrustedSessionStore` bindings live in process memory (`--workers 1`), whereas SQLite persists `pending_actions`, business tables, `idempotency_execution_log`, and `mcp_replay_nonces`. After server restart, guests must recreate sessions via `POST /api/v1/sessions` or `/api/v1/chat`.
3. `BudgetConfig.max_approval_resume_model_calls` is unused because `/api/v1/approvals/{action_id}` executes frozen, validated payloads without calling an LLM.

---

## 5. Remaining Manual Actions Before Final Turn-In

1. Copy `.env.example` to `.env`, add your real `GOOGLE_API_KEY` and four distinct `>= 16`-character secrets.
2. *(Recommended)* Run `R1`–`R7` interactively against the live server (`.\.venv\Scripts\python.exe -m src.app.api`) and save live Gemini responses under `submission/evidence/` if live-LLM outputs are required alongside the deterministic traces.
3. Record the 3–4 minute demo using [submission/demo/demo-runbook.md](demo/demo-runbook.md) and save it as `submission/demo/sunrise-hostel-concierge-demo.mp4` (and upload per course submission instructions).
4. Commit Phase 6 documentation/packaging changes if desired after your final review.
