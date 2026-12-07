# Demo Recording Runbook — Sunrise Hostel Concierge

**Target duration:** 3–4 minutes
**Target recording:** `submission/demo/sunrise-hostel-concierge-demo.mp4`
**Video status:** NOT YET GENERATED
**Platform:** Windows PowerShell
**Application:** FastAPI + Google ADK + MCP Streamable HTTP

---

# 1. Pre-Recording Setup

## 1.1 Verify project location

Open PowerShell:

```powershell
cd C:\NAGP\Hostel-Concierge
```

Verify the project files:

```powershell
Test-Path .venv\Scripts\python.exe
Test-Path .env.example
Test-Path src\app\api.py
```

All three should return `True`.

## 1.2 Verify environment configuration

Create `.env` only if it does not already exist:

```powershell
if (-not (Test-Path .env)) {
    Copy-Item .env.example .env
}
```

Verify that `.env` contains:

- `GOOGLE_API_KEY`
- `MCP_HOST_SHARED_SECRET`
- `MCP_BOOKING_SPECIALIST_SECRET`
- `MCP_KITCHEN_SPECIALIST_SECRET`
- `MCP_APPROVAL_GRANT_SECRET`
- `CONCIERGE_MODEL=gemini-3.5-flash-lite`
- `CONCIERGE_TIMEZONE=Asia/Kolkata`

The four MCP secrets must be unique and at least 16 characters long.

**Security precautions:**
- Never display `.env` during recording.
- Never paste API keys or MCP secrets into terminal output.
- Do not commit `.env`.
- Do not overwrite an existing working `.env`.

## 1.3 Reset runtime database for a clean recording

Only perform this step if you have already preserved the required test evidence and want a fresh recording environment.

First, ensure the application server is stopped.

```powershell
Remove-Item runtime\concierge.db* -ErrorAction SilentlyContinue
```

The application will recreate and seed the database on startup.

Expected initial inventory:

| Item | Item ID | Initial stock |
|---|---|---:|
| Veg Sandwich | M001 | 8 |
| Coffee | M002 | 15 |

Expected guest identity for the demo:

- Guest ID: G003
- Room: 305
- Booking status: checked-in

**Important:** A database reset removes previous runtime bookings, orders, pending actions and execution records. Do not reset after starting the recording or while the server is running.

Do not modify `data/guests_bookings.json`, `data/menu.json` or `data/kitchen_hours.json` for the demo.

## 1.4 Start the application

### Terminal 1 — Application server

```powershell
.\.venv\Scripts\python.exe -m src.app.api
```

Wait for:

```text
Uvicorn running on http://127.0.0.1:8000
```

### Terminal 2 — Readiness check

```powershell
Invoke-RestMethod -Uri "http://127.0.0.1:8000/ready" |
    ConvertTo-Json -Depth 5
```

Expected:

```json
{
  "status": "ready",
  "db_ok": true
}
```

The response may contain additional fields, including the MCP endpoint.

Proceed only when the application is ready.

---

# 2. Live Recording — Terminal 2

## Demo A — R3: Kitchen Order with Human Approval

**Target duration: 0:30–1:40**

### Step 1: Create a guest session

```powershell
Invoke-RestMethod -Method Post `
  -Uri "http://127.0.0.1:8000/api/v1/sessions" `
  -ContentType "application/json" `
  -Body '{"session_id":"demo-r3"}'
```

Expected identity:

```text
guest_id: G003
room_number: 305
```

### Step 2: Submit the kitchen order

```powershell
$r3 = Invoke-RestMethod -Method Post `
  -Uri "http://127.0.0.1:8000/api/v1/chat" `
  -ContentType "application/json" `
  -Body '{"session_id":"demo-r3","message":"Order a veg sandwich and a coffee to my room."}'

$r3 | ConvertTo-Json -Depth 8
```

Highlight these fields in the response:

```text
status: awaiting_approval
action_id: <generated action ID>
guest_id: G003
room_number: 305
```

Expected proposal:

| Item | Quantity | Price |
|---|---:|---:|
| Veg Sandwich | 1 | $6.50 |
| Coffee | 1 | $3.00 |
| **Total** | | **$9.50** |

Expected allergens:

```text
dairy, gluten
```

Also highlight:

- `place_kitchen_order_calls: 1`
- `validation_attempts: 1`
- `validation_failures: 0`
- `proposals_created: 1`

### Step 3: Verify stock has not changed

Before approval, query SQLite:

```powershell
.\.venv\Scripts\python.exe -c "import sqlite3; c=sqlite3.connect('runtime/concierge.db'); print(c.execute(\"SELECT item_id, name, stock FROM menu_items WHERE item_id IN ('M001','M002') ORDER BY item_id\").fetchall()); c.close()"
```

Expected:

```text
[('M001', 'Veg Sandwich', 8), ('M002', 'Coffee', 15)]
```

Explain that proposal validation does not execute the order or mutate inventory.

### Step 4: Demonstrate the approval pause

Send another chat message in the same session:

```powershell
Invoke-RestMethod -Method Post `
  -Uri "http://127.0.0.1:8000/api/v1/chat" `
  -ContentType "application/json" `
  -Body '{"session_id":"demo-r3","message":"Go ahead"}' |
  ConvertTo-Json -Depth 6
```

Highlight:

- `status: awaiting_approval`
- Same pending `action_id`
- Zero additional specialist calls
- Zero additional MCP calls
- Zero additional budget consumption

Explain that a normal chat message cannot bypass the approval gate.

### Step 5: Approve the kitchen order

```powershell
$approval = Invoke-RestMethod -Method Post `
  -Uri "http://127.0.0.1:8000/api/v1/approvals/$($r3.action_id)" `
  -ContentType "application/json" `
  -Body '{"session_id":"demo-r3","decision":"approve"}'

$approval | ConvertTo-Json -Depth 8
```

Highlight:

```text
status: completed
idempotent_replay: false
execution_result.status: executed
execution_attempts: 1
grant_consumed: true
order_id: <generated order ID>
```

### Step 6: Verify inventory mutation

```powershell
.\.venv\Scripts\python.exe -c "import sqlite3; c=sqlite3.connect('runtime/concierge.db'); print(c.execute(\"SELECT item_id, name, stock FROM menu_items WHERE item_id IN ('M001','M002') ORDER BY item_id\").fetchall()); c.close()"
```

Expected:

```text
[('M001', 'Veg Sandwich', 7), ('M002', 'Coffee', 14)]
```

**Narration:**

"The kitchen specialist validates the order and creates an approval proposal without modifying inventory. The conversation pauses until the guest explicitly approves. Only then does the application consume a single-use execution grant and execute the order exactly once."

---

## Demo B — R5: Parallel Specialists and Unified Response

**Target duration: 1:40–2:35**

This demonstrates the corrected parallel-specialist orchestration behaviour.

### Step 1: Create a fresh session

```powershell
Invoke-RestMethod -Method Post `
  -Uri "http://127.0.0.1:8000/api/v1/sessions" `
  -ContentType "application/json" `
  -Body '{"session_id":"demo-r5"}'
```

### Step 2: Submit the combined request

Use the exact request verified successfully with live Gemini:

```powershell
$r5 = Invoke-RestMethod -Method Post `
  -Uri "http://127.0.0.1:8000/api/v1/chat" `
  -ContentType "application/json" `
  -Body '{"session_id":"demo-r5","message":"I need to check out tomorrow at 7 AM. Also, can you confirm whether breakfast will be ready for me before I leave?"}'

$r5 | ConvertTo-Json -Depth 8
```

### Step 3: Highlight the parallel specialist execution

In Terminal 1, show the corresponding audit events:

```text
SPECIALIST_DELEGATED → booking_specialist
SPECIALIST_DELEGATED → kitchen_specialist
```

Show the successful business tool calls:

```text
booking_specialist:
    get_my_booking

booking_specialist:
    request_booking_action

kitchen_specialist:
    get_menu_and_status
```

Show the kitchen query metadata:

```text
check_time: 07:00
meal_category: breakfast
```

### Step 4: Highlight the response and budget snapshot

Expected values:

| Field | Expected |
|---|---:|
| orchestrator_model_calls | 2 |
| booking_specialist_calls | 1 |
| kitchen_specialist_calls | 1 |
| get_my_booking_calls | 1 |
| request_booking_action_calls | 1 |
| get_menu_and_status_calls | 1 |
| place_kitchen_order_calls | 0 |
| validation_failures | 0 |
| proposals_created | 1 |

The response must contain both:

1. Breakfast availability at 07:00 on 8 December 2026.
2. Checkout proposal for Room 305 at 07:00 on 8 December 2026, awaiting guest approval.

Expected:

```text
status: awaiting_approval
```

Do not approve this action during the recording.

Do not claim that checkout has been executed.

**Narration:**

"The Orchestrator delegates the combined request to both specialists in parallel. The BookingSpecialist prepares the checkout proposal while the KitchenSpecialist independently checks breakfast availability at the requested time. The Orchestrator collects both results and returns one combined response. The checkout remains pending until explicit guest approval."

---

## Demo C — Execution Budget Enforcement

**Target duration: 2:35–3:20**

Use the deterministic automated HTTP budget-exhaustion test rather than changing live application configuration during recording.

### Step 1: Open a separate PowerShell terminal

Keep the application server running if the test does not require its port or interfere with its database. If the test starts its own application instance, follow its fixture configuration.

Run:

```powershell
.\.venv\Scripts\python.exe -u -m pytest `
  tests/integration/test_e2e_reference_prompts.py `
  -k "budget_exceeded" -v -s
```

### Step 2: Show the test evidence

Highlight the test demonstrating:

```text
status: limit_reached
error_code: BUDGET_EXCEEDED
dimension: tool_calls
```

Also show the relevant budget snapshot, including the configured tool-call limit.

Show the corresponding:

```text
BUDGET_LIMIT_EXCEEDED
```

audit event if the test captures it.

### Step 3: Explain deterministic enforcement

Briefly show the implementation locations:

```text
src/agents/callbacks.py
src/app/context.py
```

Explain that:

- Request budgets are enforced in application callbacks.
- The model cannot bypass the configured limits.
- An exhausted budget terminates the operation cleanly.
- Session history is repaired when a model turn is interrupted.

**Important:** This is a deterministic automated test demonstration, not a live guest request. Do not describe it as a live API interaction unless you actually perform one.

Do not modify `.env`, database records, or source configuration just to create the budget-limit condition.

---

# 3. Closing Summary

**Target duration: 3:20–3:40**

### Visuals

Show the repository structure:

```text
src/
├── agents/
├── app/
├── domain/
└── mcp_server/

data/
docs/
submission/
tests/
```

Then show the latest full regression test summary:

```text
71 passed
0 failed
0 skipped
```

### Narration

"Sunrise Hostel Concierge demonstrates multi-agent orchestration, MCP-based business operations, trusted guest identity, human approval, single-use execution grants, request budgets, duplicate-retry protection, and parallel specialist execution.

Live verification covers R1–R4 before the R5 parallel-specialist fix and R5–R7 after the R5 fix, while deterministic offline evidence covers all seven reference scenarios (R1–R7) across 71 passing regression tests with zero failures.

Thank you."

---

# 4. Saving and Verifying the Recording

## 4.1 Recording software

Use one of:

- OBS Studio
- Windows Game Bar (`Win + Alt + R`)
- Clipchamp

Recommended:
- 1920 × 1080 resolution
- 30 FPS
- Clear microphone narration
- Terminal font size at least 14 pt
- No visible secrets, API keys or `.env` contents

## 4.2 Save the recording

Save or export the video to:

```text
submission/demo/sunrise-hostel-concierge-demo.mp4
```

## 4.3 Verify the file

```powershell
Test-Path submission\demo\sunrise-hostel-concierge-demo.mp4
```

Expected:

```text
True
```

Check file size:

```powershell
Get-Item submission\demo\sunrise-hostel-concierge-demo.mp4 |
    Select-Object Name, Length, LastWriteTime
```

If FFmpeg is installed, verify duration:

```powershell
ffprobe -v error `
  -show_entries format=duration `
  -of default=noprint_wrappers=1:nokey=1 `
  submission/demo/sunrise-hostel-concierge-demo.mp4
```

The duration must be between 180 and 240 seconds.

## 4.4 Final playback review

Before submission, confirm:

- Narration is audible throughout.
- No sensitive configuration is visible.
- R3 shows inventory unchanged before approval.
- R3 shows inventory decremented exactly once after approval.
- R5 shows both specialists and the combined response.
- R5 checkout is visibly awaiting approval.
- Budget test shows a clean limit-exceeded result.
- Final test count is 71 passed, 0 failed, 0 skipped.
- Total video duration is between 3 and 4 minutes.

## 4.5 Submission

Submit:

```text
submission/demo/sunrise-hostel-concierge-demo.mp4
```

along with the source repository and supporting evidence, following the assignment submission instructions.

If external video hosting is required, upload the recording to the approved destination and include its link in the submission.

---

# 5. Recording Safety Checklist

- [ ] `.env` exists and has valid credentials.
- [ ] Existing `.env` was not overwritten.
- [ ] Runtime database was reset only before starting the server.
- [ ] Application readiness returned `db_ok: true`.
- [ ] R3 session was created using G003 / Room 305.
- [ ] R3 inventory was verified before and after approval.
- [ ] R3 approval grant was consumed exactly once.
- [ ] R5 used the exact live-tested combined request.
- [ ] R5 showed both specialist calls and breakfast metadata.
- [ ] R5 checkout remained pending approval.
- [ ] Budget test completed successfully.
- [ ] Final automated regression count is 71 passed.
- [ ] MP4 exists and duration is 3–4 minutes.
- [ ] Video playback and audio were checked.
- [ ] No secrets or credentials are visible in the recording.
- [ ] Submission evidence and documentation are preserved.