# Demo Recording & Verification Checklist

## Environment Readiness (Local Recording Required)
- [ ] Real `GOOGLE_API_KEY` added to `.env` with `CONCIERGE_MODEL=gemini-3.5-flash-lite` (never committed).
- [ ] Four distinct `>= 16`-char secrets set in `.env`.
- [ ] Fresh `runtime/concierge.db` seeded (`M001=8`, `M002=15`, `G003` `"checked-in"`).
- [ ] FastAPI + MCP server healthy (`GET /ready` returns `status: "ready"`, `db_ok: true`).

## Required Demonstration Content (3–4 Minutes)
- [ ] **Duration check**: Total recording runtime between `03:00` and `04:00`.
- [ ] **Demo A (`R3`)**: Shows `awaiting_approval` proposal (`action_id`, price `$9.50`, Room `305`), unchanged SQLite stock prior to decision, explicit approve call, and single post-approval stock decrement (`M001=7`, `M002=14`).
- [ ] **Demo B (`R5`)**: Shows both `booking_specialist` and `kitchen_specialist` invoked (`SPECIALIST_DELEGATED` audit logs / `budget_snapshot`) and combined answer returned.
- [ ] **Demo C (Execution Budget Limit)**: Shows loop stopped deterministically with `BUDGET_EXCEEDED` / `status: "limit_reached"` and clean message.
- [ ] Brief closing explanation of code-enforced allow-lists, approval grants, and trusted identity.

## Current Environment Status
- **Video File (`submission/demo/sunrise-hostel-concierge-demo.mp4`)**: **NOT GENERATED** — Screen recording software (`ffmpeg`/OBS) and live `GOOGLE_API_KEY` are not present in this headless build environment. Use [demo-runbook.md](demo-runbook.md) and [demo-script.md](demo-script.md) locally to capture and save the MP4.
- **External Upload**: **NOT PERFORMED** — Requires manual local upload after recording.
