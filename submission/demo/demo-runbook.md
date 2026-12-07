# Demo Recording Runbook (`3–4 Minutes`)

Use this runbook to record `submission/demo/sunrise-hostel-concierge-demo.mp4` locally on Windows once `GOOGLE_API_KEY` is configured in `.env`.

## 1. Pre-Recording Setup
1. From `C:\NAGP\Hostel-Concierge`, verify dependencies and `.env`:
   ```powershell
   Copy-Item .env.example .env   # if .env does not already exist
   ```
   Populate `GOOGLE_API_KEY` and four unique secrets (`>= 16` characters each) for `MCP_HOST_SHARED_SECRET`, `MCP_BOOKING_SPECIALIST_SECRET`, `MCP_KITCHEN_SPECIALIST_SECRET`, and `MCP_APPROVAL_GRANT_SECRET`.
2. Reset runtime DB so `M001`/`M002` stock starts at clean fixture defaults (`8` and `15`):
   ```powershell
   Remove-Item runtime\concierge.db* -ErrorAction SilentlyContinue
   ```
3. **Terminal 1** — Start the FastAPI + embedded MCP host server:
   ```powershell
   .\.venv\Scripts\python.exe -m src.app.api
   ```
   Wait for `Uvicorn running on http://127.0.0.1:8000` and confirm readiness in **Terminal 2**:
   ```powershell
   Invoke-RestMethod -Uri "http://127.0.0.1:8000/ready"
   ```

## 2. Live Recording Commands (Terminal 2)

### Demo A — `R3` Kitchen Order Approval Pause & Resume
```powershell
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/v1/sessions" `
  -ContentType "application/json" -Body '{"session_id":"demo-r3"}'

$r3 = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/v1/chat" `
  -ContentType "application/json" -Body '{"session_id":"demo-r3","message":"Order a veg sandwich and a coffee to my room."}'
$r3 | ConvertTo-Json -Depth 6

# Verify stock is untouched while PENDING_APPROVAL:
.\.venv\Scripts\python.exe -c "import sqlite3; print(sqlite3.connect('runtime/concierge.db').execute('SELECT item_id, name, stock FROM menu_items ORDER BY item_id').fetchall())"

# Approve pending action:
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/v1/approvals/$($r3.action_id)" `
  -ContentType "application/json" -Body '{"session_id":"demo-r3","decision":"approve"}' | ConvertTo-Json -Depth 6

# Verify stock decremented once:
.\.venv\Scripts\python.exe -c "import sqlite3; print(sqlite3.connect('runtime/concierge.db').execute('SELECT item_id, name, stock FROM menu_items ORDER BY item_id').fetchall())"
```
*(Note: Kitchen order validation checks current `Asia/Kolkata` kitchen hours `[07:00–10:30, 12:00–15:00, 19:00–22:30]`. If recording outside meal hours, either adjust `data/kitchen_hours.json` temporarily—and restore before submitting—or note kitchen-closed handling.)*

### Demo B — `R5` Both Specialists & Unified Response
```powershell
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/v1/sessions" `
  -ContentType "application/json" -Body '{"session_id":"demo-r5"}'

Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/v1/chat" `
  -ContentType "application/json" -Body '{"session_id":"demo-r5","message":"I check out at 7 am tomorrow, can I get breakfast ready?"}' | ConvertTo-Json -Depth 5
```
Show `budget_snapshot.booking_specialist_calls: 1` and `budget_snapshot.kitchen_specialist_calls: 1` alongside Terminal 1 `SPECIALIST_DELEGATED` logs.

### Demo C — Execution Budget Halting a Loop Cleanly
Run the deterministic HTTP budget-cap test directly on camera (zero ambiguity and reproduces exact loop termination cleanly):
```powershell
.\.venv\Scripts\python.exe -u -m pytest tests/integration/test_e2e_reference_prompts.py -k "budget_exceeded" -v -s
```
Or restart Terminal 1 briefly with `MAX_MODEL_CALLS_ORCHESTRATOR=1` / `MAX_CALLS_GET_MY_BOOKING=1` and run a multi-step booking prompt against `/api/v1/chat` to display `status: "limit_reached"` and `error_code: "BUDGET_EXCEEDED"`.

## 3. Saving & Uploading the Video
1. Record screen + microphone (Windows Game Bar `Win+Alt+R`, OBS Studio, or Clipchamp) keeping total runtime between **3:00 and 4:00**.
2. Save or export as **`submission/demo/sunrise-hostel-concierge-demo.mp4`**.
3. Verify audio clarity, readable terminal font size (`14pt+`), and clear visibility of `PENDING_APPROVAL`, post-approve SQLite change, dual-specialist `R5` call counts, and `BUDGET_EXCEEDED`.
4. Upload to your assignment submission destination per course instructions if external video hosting is used.
