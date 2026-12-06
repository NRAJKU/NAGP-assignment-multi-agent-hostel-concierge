# Tool Contracts Specification — Sunrise Hostel Concierge

This document specifies the exact contracts for the **four MCP business tools** exposed by the Sunrise Hostel MCP Server.

> **Invariant**: The MCP server exposes **exactly four tools** (`TECH-001`). Do not add extra business tools. All four tools are served over the Model Context Protocol (MCP) and consumed by specialists as MCP clients.

---

## 1. Common Protocol & Trusted Context Rules

### 1.1 Ownership & Allow-List Summary

| Tool Name | Owning Specialist | Operation Type | Approval Required |
| :--- | :--- | :--- | :--- |
| `get_my_booking` | `BookingSpecialist` | Read-only | No |
| `request_booking_action` | `BookingSpecialist` | State-mutating (check-in / check-out) | **Yes** |
| `get_menu_and_status` | `KitchenSpecialist` | Read-only | No |
| `place_kitchen_order` | `KitchenSpecialist` | State-mutating (order + stock decrement) | **Yes** |

### 1.2 Trusted Context Propagation (`EC-001`, `EC-002`)

Model-visible JSON input schemas for **all four tools** MUST **NOT** declare `guest_id`, `room`, or `room_number` as authoritative input parameters, and MUST set `"additionalProperties": false`.

Instead, the Trusted Application Layer injects out-of-band signed HTTP headers on every MCP request:
- `X-Trusted-Guest-Id`: Authenticated guest ID (e.g., `"G003"`).
- `X-Trusted-Room-Number`: Authenticated room number (e.g., `"305"`).
- `X-Trusted-Request-Id`: Per-request UUID for tracing and budget correlation.
- `X-Execution-Phase`: `"read"` | `"validate"` | `"execute"` (set exclusively by Application Layer; never controllable by any LLM).
- `X-Approval-Grant-Id`: Single-use server-side grant ID (required **only** when `X-Execution-Phase == "execute"` on approval-gated tools).
- `X-Idempotency-Key`: Durable idempotency key (`idem_{action_id}_{payload_hash[:16]}`) required when `X-Execution-Phase == "execute"`.
- `X-Host-Id`, `X-Host-Timestamp`, `X-Host-Nonce`, `X-Host-Signature`: Cryptographic Host-to-MCP authentication headers (`X-Host-Id` must equal `CONFIGURED_HOST_ID = "concierge-host"`, signed with `HMAC-SHA256` using `MCP_HOST_SHARED_SECRET` over canonical `host_id` + headers + tool name + payload digest; **[Engineering Design Decision]**).

**Host Auth, Replay Protection & Model Override Protection**:
1. The MCP server: (1) verifies `X-Host-Signature` with `MCP_HOST_SHARED_SECRET`, (2) compares `X-Host-Id` with `CONFIGURED_HOST_ID` (`"concierge-host"`) and rejects any other host identity, (3) verifies `X-Host-Timestamp` (`±60s` window), and (4) performs an **atomic** `NonceReplayCache.check_and_register(host_id, nonce)` with retention `NONCE_TTL_SECONDS >= 2 * MAX_CLOCK_SKEW_SECONDS + NONCE_SAFETY_MARGIN_SECONDS` (`>= 120s`, default `150s`; shared store required in multi-worker deployments). Only after all four checks pass does the server trust `X-Trusted-*` or `X-Execution-Phase` headers; failures return `HOST_AUTH_FAILED` (`401`). Loopback connectivity alone is never trusted. *(Supporting multiple host identities would require distinct per-host secrets or a key registry and is out of scope for this assignment.)*
2. `ToolAuthorizationGuard` (`before_tool_callback`) inspects raw model tool arguments before dispatch. If `guest_id`, `room`, `room_number`, `execution_phase`, `approval_grant_id`, or `idempotency_key` appears in model-supplied arguments, the call is blocked immediately (`IDENTITY_OVERRIDE_BLOCKED`) and audit-logged.
3. The MCP server independently enforces `additionalProperties: false` and ignores/rejects any payload identity fields, reading identity solely from verified trusted headers.

---

## 2. Tool 1: `get_my_booking`

- **Owner**: `BookingSpecialist`
- **Description**: Retrieves the logged-in guest's own booking record (guest name, room number, check-in date, checkout date, and booking status) using the trusted guest context.
- **Approval Behavior**: Read-only; executes immediately without human approval (`FR-012`).

### 2.1 Input JSON Schema (Model-Facing)

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "type": "object",
  "properties": {},
  "required": [],
  "additionalProperties": false
}
```

### 2.2 Output JSON Schema

**Success (`200` / `status: "ok"`)**:
```json
{
  "type": "object",
  "required": ["status", "booking"],
  "properties": {
    "status": { "type": "string", "enum": ["ok"] },
    "booking": {
      "type": "object",
      "required": ["guest_id", "guest_name", "room", "check_in_date", "check_out_date", "booking_status"],
      "properties": {
        "guest_id": { "type": "string" },
        "guest_name": { "type": "string" },
        "room": { "type": "string" },
        "check_in_date": { "type": "string", "format": "date" },
        "check_out_date": { "type": "string", "format": "date" },
        "booking_status": { "type": "string", "enum": ["booked", "checked-in", "checked-out"] }
      }
    }
  }
}
```

**Error (`status: "error"`)**:
```json
{
  "type": "object",
  "required": ["status", "error_code", "message"],
  "properties": {
    "status": { "type": "string", "enum": ["error"] },
    "error_code": {
      "type": "string",
      "enum": ["BOOKING_NOT_FOUND", "TRUSTED_CONTEXT_MISSING", "IDENTITY_OVERRIDE_BLOCKED"]
    },
    "message": { "type": "string" }
  }
}
```

### 2.3 Validation, Errors & Idempotency
- **Validation**: Verify `X-Trusted-Guest-Id` and `X-Trusted-Room-Number` exist and match a booking record in the SQLite runtime `bookings` table (seeded from `data/guests_bookings.json`).
- **Error Conditions**:
  - `TRUSTED_CONTEXT_MISSING`: Trusted headers missing/malformed.
  - `BOOKING_NOT_FOUND`: No booking matches `(guest_id, room_number)` (or mismatch between guest ID and room in mock data).
  - `IDENTITY_OVERRIDE_BLOCKED`: Caller attempted to supply `room` or `guest_id` in tool args.
- **Idempotency**: Pure read operation; inherently idempotent.

---

## 3. Tool 2: `request_booking_action`

- **Owner**: `BookingSpecialist`
- **Description**: Requests a state transition (`check_in` or `check_out`) on the logged-in guest's own booking. Supports two server-enforced phases: `"validate"` (checks eligibility and returns a proposal for guest approval without mutating data) and `"execute"` (requires a valid single-use `X-Approval-Grant-Id` and commits the state transition).
- **Approval Behavior**: **Approval-gated** (`TECH-006`). Never mutates SQLite `bookings` state (or `data/guests_bookings.json` seed fixtures) without an approved `PendingAction` and valid `X-Approval-Grant-Id`.

### 3.1 Input JSON Schema (Model-Facing)

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "type": "object",
  "properties": {
    "action": {
      "type": "string",
      "enum": ["check_in", "check_out"],
      "description": "Explicit booking action requested by the guest. Must never be guessed."
    },
    "requested_time": {
      "type": ["string", "null"],
      "pattern": "^([01]\\d|2[0-3]):[0-5]\\d$",
      "description": "Optional requested local time in HH:MM (24h) format, e.g. '07:00'."
    },
    "target_date": {
      "type": ["string", "null"],
      "format": "date",
      "description": "Optional target ISO date (YYYY-MM-DD) mentioned by the guest, e.g. tomorrow's date."
    },
    "notes": {
      "type": ["string", "null"],
      "maxLength": 200,
      "description": "Optional guest note such as early checkout request."
    }
  },
  "required": ["action"],
  "additionalProperties": false
}
```

### 3.2 Output JSON Schema

**Validation Phase (`X-Execution-Phase: validate`, eligible)**:
```json
{
  "type": "object",
  "required": ["status", "phase", "proposal"],
  "properties": {
    "status": { "type": "string", "enum": ["proposal_ready"] },
    "phase": { "type": "string", "enum": ["validate"] },
    "proposal": {
      "type": "object",
      "required": ["guest_id", "room", "action", "current_booking_status", "target_booking_status", "summary", "payload_hash"],
      "properties": {
        "guest_id": { "type": "string" },
        "room": { "type": "string" },
        "action": { "type": "string", "enum": ["check_in", "check_out"] },
        "current_booking_status": { "type": "string", "enum": ["booked", "checked-in", "checked-out"] },
        "target_booking_status": { "type": "string", "enum": ["checked-in", "checked-out"] },
        "requested_time": { "type": ["string", "null"] },
        "target_date": { "type": ["string", "null"] },
        "summary": { "type": "string" },
        "payload_hash": { "type": "string" }
      }
    }
  }
}
```

**Execution Phase (`X-Execution-Phase: execute`, after approval)**:
```json
{
  "type": "object",
  "required": ["status", "phase", "booking", "applied_action"],
  "properties": {
    "status": { "type": "string", "enum": ["executed"] },
    "phase": { "type": "string", "enum": ["execute"] },
    "applied_action": { "type": "string", "enum": ["check_in", "check_out"] },
    "requested_time": { "type": ["string", "null"] },
    "target_date": { "type": ["string", "null"] },
    "booking": {
      "type": "object",
      "required": ["guest_id", "guest_name", "room", "check_in_date", "check_out_date", "booking_status"],
      "properties": {
        "guest_id": { "type": "string" },
        "guest_name": { "type": "string" },
        "room": { "type": "string" },
        "check_in_date": { "type": "string", "format": "date" },
        "check_out_date": { "type": "string", "format": "date" },
        "booking_status": { "type": "string", "enum": ["checked-in", "checked-out"] }
      }
    }
  }
}
```

**Error (`status: "error"`)**:
- `error_code` enum: `BOOKING_NOT_FOUND`, `INVALID_BOOKING_ACTION`, `ALREADY_CHECKED_IN`, `ALREADY_CHECKED_OUT`, `CHECKOUT_BEFORE_CHECKIN`, `APPROVAL_GRANT_REQUIRED`, `APPROVAL_GRANT_INVALID`, `HOST_AUTH_FAILED`, `TRUSTED_CONTEXT_MISSING`, `IDENTITY_OVERRIDE_BLOCKED`.

### 3.3 Business Validation Rules (`FR-014`) & `R2` Checkout Semantics

| Current `booking_status` | `action == "check_in"` | `action == "check_out"` |
| :--- | :--- | :--- |
| `"booked"` | **Allowed** -> transitions to `"checked-in"` (provided `target_date` if given is not wildly inconsistent; see note below) | **Refused** (`CHECKOUT_BEFORE_CHECKIN`) |
| `"checked-in"` | **Refused** (`ALREADY_CHECKED_IN`) | **Allowed** -> transitions to `"checked-out"` |
| `"checked-out"` | **Refused** (`ALREADY_CHECKED_OUT`) | **Refused** (`ALREADY_CHECKED_OUT`) |

> **R2 Checkout Semantics (`[Engineering Design Decision]`)**: The assignment mock schema includes only `status` (`booked`, `checked-in`, `checked-out`) and `check_out_date`, with no deferred job scheduler. Accordingly, when a checked-in guest approves `"Check me out tomorrow at 7 am"`, `execute` performs an **immediate simulated checkout** in the SQLite `bookings` table (`booking_status -> "checked-out"`, recording optional `requested_checkout_time: "07:00"` / `requested_checkout_date` metadata; `data/guests_bookings.json` seed file remains unchanged) and confirms the checkout request cleanly. There is no background timer executing a deferred mutation tomorrow morning. If `target_date` precedes `check_in_date`, validation refuses with `INVALID_BOOKING_ACTION`.

### 3.4 Idempotency, Crash Recovery & Security
- **Validation phase** is read-only and idempotent.
- **Execution phase** requires both a single-use `X-Approval-Grant-Id` and durable `X-Idempotency-Key` bound to `(action_id, guest_id, room, payload_hash)`. Inside the SQLite `BEGIN IMMEDIATE` transaction, the MCP server checks `idempotency_execution_log`: if `idempotency_key` already committed, it returns the stored result (`idempotent_replay: true`) without re-mutating `bookings`; if a different grant attempts replay, it rejects with `APPROVAL_GRANT_INVALID`.

---

## 4. Tool 3: `get_menu_and_status`

- **Owner**: `KitchenSpecialist`
- **Description**: Returns current kitchen open/closed status (evaluated deterministically in the configured IANA timezone, e.g., `Asia/Kolkata` via `tzdata`), active meal period (if open), full meal schedule from `data/kitchen_hours.json`, and menu items with prices, allergens, and current stock levels from the SQLite `menu_items` table (seeded from `data/menu.json`).
- **Approval Behavior**: Read-only; executes immediately without human approval (`FR-016`).

### 4.1 Input JSON Schema (Model-Facing)

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "type": "object",
  "properties": {
    "query": {
      "type": ["string", "null"],
      "maxLength": 100,
      "description": "Optional case-insensitive substring filter for menu item names (e.g. 'coffee', 'sandwich'). Omit or null for full menu."
    },
    "meal_category": {
      "type": ["string", "null"],
      "enum": ["breakfast", "lunch", "dinner", "all_day", null],
      "description": "Optional meal category filter (Engineering Design Decision for R5 breakfast queries; matches item meal_categories including 'all_day')."
    },
    "check_time": {
      "type": ["string", "null"],
      "pattern": "^([01]\\d|2[0-3]):[0-5]\\d$",
      "description": "Optional HH:MM (24h) hypothetical time to check meal schedule availability (e.g. '07:00' for R5). Does not alter current open/closed status."
    }
  },
  "required": [],
  "additionalProperties": false
}
```

### 4.2 Output JSON Schema

```json
{
  "type": "object",
  "required": ["status", "evaluated_at", "is_open_now", "current_meal", "kitchen_hours", "items"],
  "properties": {
    "status": { "type": "string", "enum": ["ok"] },
    "evaluated_at": { "type": "string", "format": "date-time" },
    "is_open_now": { "type": "boolean" },
    "current_meal": { "type": ["string", "null"] },
    "check_time_result": {
      "type": ["object", "null"],
      "properties": {
        "check_time": { "type": "string" },
        "is_open_at_time": { "type": "boolean" },
        "meal_at_time": { "type": ["string", "null"] }
      }
    },
    "kitchen_hours": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["meal", "open_time", "close_time"],
        "properties": {
          "meal": { "type": "string" },
          "open_time": { "type": "string" },
          "close_time": { "type": "string" }
        }
      }
    },
    "items": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["item_id", "name", "price", "allergens", "stock", "available"],
        "properties": {
          "item_id": { "type": "string" },
          "name": { "type": "string" },
          "price": { "type": "number", "minimum": 0 },
          "allergens": { "type": "array", "items": { "type": "string" } },
          "stock": { "type": "integer", "minimum": 0 },
          "available": { "type": "boolean" },
          "meal_categories": { "type": "array", "items": { "type": "string" } }
        }
      }
    }
  }
}
```

### 4.3 Validation, Errors, `R5` Semantics & Idempotency
- **Validation**: If `query` or `meal_category` matches no items, return `items: []` with `status: "ok"` (never error on empty filter). Note that `available` is strictly `stock > 0`.
- **`R5` Breakfast Semantics (`[Engineering Design Decision]`)**: `get_menu_and_status(check_time="07:00", meal_category="breakfast")` establishes breakfast feasibility deterministically from two sources: (1) `kitchen_hours.json` (`check_time_result` shows whether `07:00` falls inside the `breakfast` window), and (2) `menu.json` `meal_categories` (`"breakfast"` or `"all_day"`), listing in-stock breakfast items, prices, and allergens.
- **Trusted Context**: Accepts signed host + trusted headers for audit correlation; returns the same hostel-wide menu/hours to any authenticated guest. Rejects any injected `guest_id`/`room` argument (`IDENTITY_OVERRIDE_BLOCKED`) and invalid host auth (`HOST_AUTH_FAILED`).
- **Idempotency**: Pure read operation; inherently idempotent.

---

## 5. Tool 4: `place_kitchen_order`

- **Owner**: `KitchenSpecialist`
- **Description**: Validates and places a kitchen order for delivery to the logged-in guest's trusted room. In `"validate"` phase, checks kitchen open status, guest eligibility, menu item existence, and stock sufficiency without decrementing stock. In `"execute"` phase (requiring a single-use `X-Approval-Grant-Id`), atomically decrements item stock and persists the order.
- **Approval Behavior**: **Approval-gated** (`TECH-006`). Never decrements stock or places an order without an approved `PendingAction` and valid `X-Approval-Grant-Id`.

### 5.1 Input JSON Schema (Model-Facing)

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "type": "object",
  "properties": {
    "items": {
      "type": "array",
      "minItems": 1,
      "maxItems": 20,
      "items": {
        "type": "object",
        "properties": {
          "item_id_or_name": {
            "type": "string",
            "minLength": 1,
            "maxLength": 80,
            "description": "Exact menu item_id (e.g. 'M001') or unambiguous item name (e.g. 'Veg Sandwich')."
          },
          "quantity": {
            "type": "integer",
            "minimum": 1,
            "maximum": 20
          }
        },
        "required": ["item_id_or_name", "quantity"],
        "additionalProperties": false
      }
    },
    "special_instructions": {
      "type": ["string", "null"],
      "maxLength": 200
    }
  },
  "required": ["items"],
  "additionalProperties": false
}
```

> **Note**: Notice `room` / `room_number` is **absent** from `place_kitchen_order`'s input schema (`EC-002`). Delivery room is always `X-Trusted-Room-Number`.

### 5.2 Output JSON Schema

**Validation Phase (`X-Execution-Phase: validate`, eligible)**:
```json
{
  "type": "object",
  "required": ["status", "phase", "proposal"],
  "properties": {
    "status": { "type": "string", "enum": ["proposal_ready"] },
    "phase": { "type": "string", "enum": ["validate"] },
    "proposal": {
      "type": "object",
      "required": ["guest_id", "room", "line_items", "total_price", "allergens_present", "summary", "payload_hash"],
      "properties": {
        "guest_id": { "type": "string" },
        "room": { "type": "string" },
        "line_items": {
          "type": "array",
          "items": {
            "type": "object",
            "required": ["item_id", "name", "quantity", "unit_price", "line_total", "allergens"],
            "properties": {
              "item_id": { "type": "string" },
              "name": { "type": "string" },
              "quantity": { "type": "integer" },
              "unit_price": { "type": "number" },
              "line_total": { "type": "number" },
              "allergens": { "type": "array", "items": { "type": "string" } }
            }
          }
        },
        "total_price": { "type": "number" },
        "allergens_present": { "type": "array", "items": { "type": "string" } },
        "special_instructions": { "type": ["string", "null"] },
        "summary": { "type": "string" },
        "payload_hash": { "type": "string" }
      }
    }
  }
}
```

**Execution Phase (`X-Execution-Phase: execute`, after approval)**:
```json
{
  "type": "object",
  "required": ["status", "phase", "order_id", "room", "line_items", "total_price"],
  "properties": {
    "status": { "type": "string", "enum": ["executed"] },
    "phase": { "type": "string", "enum": ["execute"] },
    "order_id": { "type": "string" },
    "guest_id": { "type": "string" },
    "room": { "type": "string" },
    "line_items": { "type": "array" },
    "total_price": { "type": "number" },
    "placed_at": { "type": "string", "format": "date-time" }
  }
}
```

**Error (`status: "error"`)**:
- `error_code` enum: `KITCHEN_CLOSED`, `ITEM_NOT_FOUND`, `AMBIGUOUS_ITEM`, `OUT_OF_STOCK`, `INSUFFICIENT_STOCK`, `GUEST_NOT_CHECKED_IN`, `BOOKING_NOT_FOUND`, `APPROVAL_GRANT_REQUIRED`, `APPROVAL_GRANT_INVALID`, `HOST_AUTH_FAILED`, `TRUSTED_CONTEXT_MISSING`, `IDENTITY_OVERRIDE_BLOCKED`.

### 5.3 Business Validation Rules (`FR-018`, `FR-019`) & `R3` Quantity Rule
1. **Quantity Clarification vs. Singular Articles (`[Engineering Design Decision]`)**: Calling `place_kitchen_order` requires an explicit positive integer `quantity` per item. In natural language, singular articles (`"a veg sandwich and a coffee"` in `R3`) and explicit numbers (`"2 coffees"`) resolve to `1` or `N` without guessing; vague plurals or missing item/quantity details (`"some coffee"`, `"order breakfast"`) must be clarified with the guest before calling `place_kitchen_order`.
2. **Trusted Guest Eligibility**: Guest `(guest_id, room)` must exist and have `status == "checked-in"` (reject room orders for `"checked-out"` or `"booked"` guests with `GUEST_NOT_CHECKED_IN`; **[Engineering Design Decision]**).
3. **Kitchen Open Check**: Current evaluated time must fall inside at least one meal window in `kitchen_hours.json`; otherwise refuse with `KITCHEN_CLOSED` and include the next opening window in `message`.
4. **Item Resolution & Stock Check**:
   - Aggregate duplicate line items in the same request before checking stock (e.g., two lines of `coffee` sum to `quantity = 2`).
   - Unknown item -> `ITEM_NOT_FOUND`.
   - `stock == 0` -> `OUT_OF_STOCK`.
   - `requested_qty > stock` -> `INSUFFICIENT_STOCK` (include available stock).
5. **Atomic Re-Validation on Execute**: When `X-Execution-Phase: execute` runs after human approval (potentially minutes later), the MCP server acquires the repository lock and **re-verifies** kitchen hours and stock before decrementing stock, failing gracefully with `OUT_OF_STOCK` / `KITCHEN_CLOSED` if state changed while waiting for approval.

### 5.4 Idempotency, Crash Recovery & Security
- **Validation phase**: Pure read/compute, no stock mutation.
- **Execution phase**: Bound to single-use `X-Approval-Grant-Id` and durable `X-Idempotency-Key`. Inside the repository lock, the MCP server checks `IdempotencyExecutionLog` before decrementing stock or writing the order record. If `idempotency_key` already executed (e.g., retry after a host crash post-commit), it returns the stored `executed` response (`idempotent_replay: true`) without double-decrementing stock; mismatched or already-consumed grants fail with `APPROVAL_GRANT_INVALID`.
