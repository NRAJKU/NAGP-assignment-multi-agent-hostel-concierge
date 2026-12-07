# Demo Recording & Verification Checklist

## 1. Environment Readiness (Local Recording Required)

- [ ] Project dependencies installed and virtual environment available.
- [ ] Real `GOOGLE_API_KEY` configured in `.env` with `CONCIERGE_MODEL=gemini-3.5-flash-lite`.
- [ ] Four distinct secrets of at least 16 characters configured in `.env`:
  - `MCP_HOST_SHARED_SECRET`
  - `MCP_BOOKING_SPECIALIST_SECRET`
  - `MCP_KITCHEN_SPECIALIST_SECRET`
  - `MCP_APPROVAL_GRANT_SECRET`
- [ ] Existing `.env` preserved and never overwritten.
- [ ] Runtime database freshly seeded after preserving required evidence.
- [ ] Initial inventory verified: `M001=8`, `M002=15`.
- [ ] Guest G003 / Room 305 verified as `checked-in`.
- [ ] Kitchen schedule verified; no seed business data modified for recording.
- [ ] FastAPI and embedded MCP server healthy.
- [ ] `GET /ready` returns `status: "ready"` and `db_ok: true`.
- [ ] No API keys, secrets, runtime databases or temporary files exposed in recording.

## 2. Required Demonstration Content (3–4 Minutes)

- [ ] **Duration:** Final recording runtime between `03:00` and `04:00`.

- [ ] **Demo A — R3: Kitchen Order with Human Approval**
  - [ ] Guest session created for G003 / Room 305.
  - [ ] Order proposal displays `status: "awaiting_approval"`.
  - [ ] Proposal shows one Veg Sandwich and one Coffee, total `$9.50`.
  - [ ] Allergens correctly disclosed: dairy and gluten.
  - [ ] SQLite inventory remains unchanged before approval (`M001=8`, `M002=15`).
  - [ ] Additional chat message while approval is pending does not invoke specialists or MCP tools.
  - [ ] Explicit guest approval submitted through the approval endpoint.
  - [ ] Execution returns `status: "completed"` and a valid `order_id`.
  - [ ] `execution_attempts=1` and `grant_consumed=true`.
  - [ ] Inventory decremented exactly once (`M001=7`, `M002=14`).

- [ ] **Demo B — R5: Parallel Specialists and Unified Response**
  - [ ] Fresh guest session created.
  - [ ] Exact combined checkout and breakfast request submitted.
  - [ ] Both `booking_specialist` and `kitchen_specialist` invoked.
  - [ ] `SPECIALIST_DELEGATED` audit events visible.
  - [ ] Booking lookup and checkout proposal successfully created.
  - [ ] Kitchen check explicitly uses `check_time="07:00"` and `meal_category="breakfast"`.
  - [ ] Budget snapshot shows one invocation of each specialist.
  - [ ] Final guest-facing response includes both breakfast availability and checkout approval instructions.
  - [ ] Response retains `status: "awaiting_approval"`.
  - [ ] Checkout remains pending; no booking mutation occurs before approval.
  - [ ] No kitchen order is placed.

- [ ] **Demo C — Execution Budget Enforcement**
  - [ ] Deterministic automated HTTP budget-exhaustion test executed.
  - [ ] Test demonstrates `status: "limit_reached"`.
  - [ ] Test demonstrates `error_code: "BUDGET_EXCEEDED"`.
  - [ ] Relevant budget dimension and snapshot are visible.
  - [ ] `BUDGET_LIMIT_EXCEEDED` audit event shown, if captured by the test.
  - [ ] Explain that request budgets are enforced in application callbacks, not solely through model instructions.
  - [ ] Clearly distinguish automated test evidence from a live guest interaction.

- [ ] **Closing Summary**
  - [ ] Brief explanation of specialist tool allow-lists.
  - [ ] Explain trusted server-side guest identity.
  - [ ] Explain human approval and single-use execution grants.
  - [ ] Explain execution budgets and duplicate-retry protection.
  - [ ] Show repository structure.
  - [ ] Show latest full regression result: `71 passed, 0 failed, 0 skipped`.

## 3. Application Verification Evidence

- [x] **Live R1–R4 (before R5 parallel-specialist fix):** verified live; not rerun live after the R5 fix.
  - [x] R1 — Booking lookup: live passed (before R5 fix).
  - [x] R2 — Checkout approval and execution: live passed (before R5 fix).
  - [x] R3 — Kitchen order approval and execution: live passed (before R5 fix).
  - [x] R4 — Kitchen status and menu follow-up: live passed (before R5 fix).
- [x] **Live R5–R7 (after R5 parallel-specialist fix):** verified live post-fix.
  - [x] R5 — Parallel booking and kitchen specialists: live passed after R5 fix.
  - [x] R6 — Cross-room access denial: live passed after R5 fix.
  - [x] R7 — Out-of-scope weather refusal: live passed after R5 fix.
- [x] **Deterministic offline evidence (R1–R7):** full R1–R7 reference scenarios and automated regression suite (`71 passed, 0 failed, 0 skipped`).
- [ ] Final audit of R5 exact tool arguments and R6 unauthorized-access telemetry.
- [ ] Final submission package and Git hygiene audit.

## 4. Recording and Submission Status

**Video file:** `submission/demo/sunrise-hostel-concierge-demo.mp4`

- [ ] Screen recording completed locally.
- [ ] Narration and application output clearly audible and readable.
- [ ] Video duration verified between 3 and 4 minutes.
- [ ] MP4 file exists at the required path.
- [ ] Final video playback reviewed.
- [ ] No secrets, credentials or private configuration visible.
- [ ] External upload completed, if required by assignment instructions.
- [ ] Submission destination and video link verified.

## 5. Current Recording Status

**Video:** NOT YET GENERATED — local screen recording is still required.

**External upload:** NOT PERFORMED — requires the completed MP4 and manual upload if external hosting is required.

**Recording instructions:** Follow `submission/demo/demo-runbook.md` and `submission/demo/demo-script.md`.

**Application status:** Live R1–R4 passed before the R5 parallel-specialist fix (not rerun live post-fix), live R5–R7 passed after the R5 fix, and deterministic offline evidence covers all R1–R7 scenarios (`71 passed, 0 failed, 0 skipped`). Remaining work is demo recording (video MP4 NOT YET GENERATED) and any final local packaging.