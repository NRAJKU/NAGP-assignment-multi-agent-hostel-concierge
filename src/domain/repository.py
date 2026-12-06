"""Single transactional SQLite repository seeded from plain JSON mock fixtures."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import contextlib
from datetime import UTC, date, datetime
import hmac
import json
import logging
from pathlib import Path
from typing import Any
import uuid

import aiosqlite

from src.domain.models import (
    BookingActionType,
    BookingExecutionResult,
    BookingRecord,
    DomainError,
    KitchenHoursConfig,
    MenuItem,
    OrderExecutionResult,
    PendingActionRecord,
    PendingActionState,
    ResolvedOrderLine,
    TERMINAL_PENDING_STATES,
)

logger = logging.getLogger(__name__)

_ALLOWED_TRANSITIONS: dict[PendingActionState, frozenset[PendingActionState]] = {
    PendingActionState.PENDING_APPROVAL: frozenset({
        PendingActionState.APPROVED,
        PendingActionState.REJECTED,
        PendingActionState.EXPIRED,
        PendingActionState.CANCELLED,
    }),
    PendingActionState.APPROVED: frozenset({
        PendingActionState.EXECUTING,
        PendingActionState.COMPLETED,
        PendingActionState.FAILED,
    }),
    PendingActionState.EXECUTING: frozenset({
        PendingActionState.COMPLETED,
        PendingActionState.FAILED,
    }),
}


def _utc_now() -> datetime:
    return datetime.now(UTC)


def validate_booking_periods(bookings: list[BookingRecord]) -> None:
    """Enforces non-overlapping booking periods per room without banning room reuse across dates."""
    by_room: dict[str, list[BookingRecord]] = {}
    for b in bookings:
        by_room.setdefault(b.room, []).append(b)

    for room, room_bookings in by_room.items():
        ordered = sorted(room_bookings, key=lambda r: (r.check_in_date, r.check_out_date))
        for idx in range(len(ordered) - 1):
            curr = ordered[idx]
            nxt = ordered[idx + 1]
            # Half-open intervals [check_in_date, check_out_date): back-to-back turnover on same date is valid.
            if curr.check_out_date > nxt.check_in_date:
                raise DomainError(
                    "BOOKING_PERIOD_OVERLAP",
                    f"Room {room} has overlapping booking periods for {curr.guest_id} and {nxt.guest_id}.",
                )


class SQLiteConciergeRepository:
    """Async SQLite repository (aiosqlite) providing a single ACID boundary for mutations and idempotency."""

    def __init__(
        self,
        *,
        db_path: Path | str,
        data_dir: Path | str,
    ) -> None:
        self._db_path = Path(db_path)
        self._data_dir = Path(data_dir)
        self._lock = asyncio.Lock()
        self._conn: aiosqlite.Connection | None = None
        self._kitchen_hours: KitchenHoursConfig | None = None

    async def initialize(self, *, seed_if_empty: bool = True) -> None:
        """Opens SQLite connection, initializes schema, and seeds from JSON mock fixtures if empty."""
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(
            str(self._db_path),
            isolation_level=None,  # Explicit BEGIN IMMEDIATE / COMMIT / ROLLBACK
        )
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode = WAL;")
        await self._conn.execute("PRAGMA busy_timeout = 5000;")
        await self._conn.execute("PRAGMA foreign_keys = ON;")

        await self._create_schema()
        self._kitchen_hours = self._load_kitchen_hours_from_json()
        if seed_if_empty:
            await self._seed_from_json_if_empty()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("SQLiteConciergeRepository.initialize() must be called before use.")
        return self._conn

    @contextlib.asynccontextmanager
    async def _transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        conn = self._require_conn()
        async with self._lock:
            await conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
            except BaseException:
                await conn.execute("ROLLBACK;")
                raise
            else:
                await conn.execute("COMMIT;")

    async def _create_schema(self) -> None:
        conn = self._require_conn()
        await conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS bookings (
                guest_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                room TEXT NOT NULL,
                check_in_date TEXT NOT NULL,
                check_out_date TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('booked', 'checked-in', 'checked-out')),
                requested_checkout_time TEXT,
                requested_checkout_date TEXT,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_bookings_room ON bookings(room);

            CREATE TABLE IF NOT EXISTS menu_items (
                item_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                price REAL NOT NULL CHECK(price > 0),
                allergens_json TEXT NOT NULL,
                stock INTEGER NOT NULL CHECK(stock >= 0),
                meal_categories_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS kitchen_orders (
                order_id TEXT PRIMARY KEY,
                idempotency_key TEXT NOT NULL UNIQUE,
                guest_id TEXT NOT NULL,
                room TEXT NOT NULL,
                items_json TEXT NOT NULL,
                total_price REAL NOT NULL,
                special_instructions TEXT,
                placed_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS pending_actions (
                action_id TEXT PRIMARY KEY,
                idempotency_key TEXT NOT NULL UNIQUE,
                session_id TEXT NOT NULL,
                request_id TEXT NOT NULL,
                invocation_id TEXT,
                guest_id TEXT NOT NULL,
                room_number TEXT NOT NULL,
                owning_specialist TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                tool_arguments_json TEXT NOT NULL,
                proposal_summary TEXT NOT NULL,
                proposal_details_json TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                budget_snapshot_json TEXT NOT NULL,
                execution_attempts INTEGER NOT NULL DEFAULT 0,
                state TEXT NOT NULL,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                decided_at TEXT,
                decision_by_guest_id TEXT,
                grant_id TEXT,
                grant_consumed INTEGER NOT NULL DEFAULT 0,
                execution_result_json TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_pending_session ON pending_actions(session_id, state);

            CREATE TABLE IF NOT EXISTS idempotency_execution_log (
                idempotency_key TEXT PRIMARY KEY,
                action_id TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                guest_id TEXT NOT NULL,
                room_number TEXT NOT NULL,
                payload_hash TEXT NOT NULL,
                grant_id TEXT,
                status TEXT NOT NULL,
                result_json TEXT NOT NULL,
                committed_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS mcp_nonce_replay (
                host_id TEXT NOT NULL,
                nonce TEXT NOT NULL,
                registered_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                PRIMARY KEY (host_id, nonce)
            );
            CREATE INDEX IF NOT EXISTS idx_mcp_nonce_expires ON mcp_nonce_replay(expires_at);
            """
        )
        await self._migrate_schema()

    async def _migrate_schema(self) -> None:
        """Applies additive, idempotent SQLite migrations for existing databases."""
        async with self._transaction() as conn:
            cur = await conn.execute("PRAGMA table_info(idempotency_execution_log);")
            cols = {row["name"] for row in await cur.fetchall()}
            if "grant_id" not in cols:
                await conn.execute("ALTER TABLE idempotency_execution_log ADD COLUMN grant_id TEXT;")
            await conn.execute(
                """
                UPDATE idempotency_execution_log
                SET grant_id = (
                    SELECT pa.grant_id
                    FROM pending_actions AS pa
                    WHERE pa.action_id = idempotency_execution_log.action_id
                )
                WHERE grant_id IS NULL;
                """
            )

    def _load_kitchen_hours_from_json(self) -> KitchenHoursConfig:
        hours_path = self._data_dir / "kitchen_hours.json"
        raw = json.loads(hours_path.read_text(encoding="utf-8"))
        return KitchenHoursConfig.model_validate(raw)

    def get_kitchen_hours(self) -> KitchenHoursConfig:
        if self._kitchen_hours is None:
            self._kitchen_hours = self._load_kitchen_hours_from_json()
        return self._kitchen_hours

    async def _seed_from_json_if_empty(self) -> None:
        guests_raw = json.loads((self._data_dir / "guests_bookings.json").read_text(encoding="utf-8"))
        bookings = [BookingRecord.model_validate(item) for item in guests_raw]
        validate_booking_periods(bookings)

        menu_raw = json.loads((self._data_dir / "menu.json").read_text(encoding="utf-8"))
        menu_items = [MenuItem.model_validate(item) for item in menu_raw]

        now_iso = _utc_now().isoformat()
        async with self._transaction() as conn:
            cur = await conn.execute("SELECT COUNT(*) FROM bookings;")
            booking_count = (await cur.fetchone())[0]
            if booking_count == 0:
                for b in bookings:
                    await conn.execute(
                        """
                        INSERT INTO bookings (
                            guest_id, name, room, check_in_date, check_out_date,
                            status, requested_checkout_time, requested_checkout_date, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            b.guest_id,
                            b.name,
                            b.room,
                            b.check_in_date.isoformat(),
                            b.check_out_date.isoformat(),
                            b.status,
                            b.requested_checkout_time,
                            b.requested_checkout_date.isoformat() if b.requested_checkout_date else None,
                            now_iso,
                        ),
                    )

            cur = await conn.execute("SELECT COUNT(*) FROM menu_items;")
            menu_count = (await cur.fetchone())[0]
            if menu_count == 0:
                for m in menu_items:
                    await conn.execute(
                        """
                        INSERT INTO menu_items (
                            item_id, name, price, allergens_json, stock, meal_categories_json
                        ) VALUES (?, ?, ?, ?, ?, ?);
                        """,
                        (
                            m.item_id,
                            m.name,
                            m.price,
                            json.dumps(m.allergens),
                            m.stock,
                            json.dumps(m.meal_categories),
                        ),
                    )

    @staticmethod
    def _row_to_booking(row: aiosqlite.Row) -> BookingRecord:
        return BookingRecord(
            guest_id=row["guest_id"],
            name=row["name"],
            room=row["room"],
            check_in_date=date.fromisoformat(row["check_in_date"]),
            check_out_date=date.fromisoformat(row["check_out_date"]),
            status=row["status"],
            requested_checkout_time=row["requested_checkout_time"],
            requested_checkout_date=(
                date.fromisoformat(row["requested_checkout_date"])
                if row["requested_checkout_date"]
                else None
            ),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    @staticmethod
    def _row_to_menu_item(row: aiosqlite.Row) -> MenuItem:
        return MenuItem(
            item_id=row["item_id"],
            name=row["name"],
            price=float(row["price"]),
            allergens=json.loads(row["allergens_json"]),
            stock=int(row["stock"]),
            meal_categories=json.loads(row["meal_categories_json"]),
        )

    @staticmethod
    def _row_to_pending_action(row: aiosqlite.Row) -> PendingActionRecord:
        return PendingActionRecord(
            action_id=row["action_id"],
            idempotency_key=row["idempotency_key"],
            session_id=row["session_id"],
            request_id=row["request_id"],
            invocation_id=row["invocation_id"],
            guest_id=row["guest_id"],
            room_number=row["room_number"],
            owning_specialist=row["owning_specialist"],
            tool_name=row["tool_name"],
            tool_arguments=json.loads(row["tool_arguments_json"]),
            proposal_summary=row["proposal_summary"],
            proposal_details=json.loads(row["proposal_details_json"]),
            payload_hash=row["payload_hash"],
            budget_snapshot=json.loads(row["budget_snapshot_json"]),
            execution_attempts=int(row["execution_attempts"]),
            state=PendingActionState(row["state"]),
            created_at=datetime.fromisoformat(row["created_at"]),
            expires_at=datetime.fromisoformat(row["expires_at"]),
            decided_at=datetime.fromisoformat(row["decided_at"]) if row["decided_at"] else None,
            decision_by_guest_id=row["decision_by_guest_id"],
            grant_id=row["grant_id"],
            grant_consumed=bool(row["grant_consumed"]),
            execution_result=(
                json.loads(row["execution_result_json"])
                if row["execution_result_json"]
                else None
            ),
        )

    async def get_booking_for_trusted_guest(self, *, guest_id: str, room_number: str) -> BookingRecord:
        """Looks up ONLY the booking matching the trusted (guest_id, room_number) pair."""
        conn = self._require_conn()
        async with self._lock:
            cur = await conn.execute(
                "SELECT * FROM bookings WHERE guest_id = ? AND room = ?;",
                (guest_id, room_number),
            )
            row = await cur.fetchone()
        if row is None:
            raise DomainError(
                "BOOKING_NOT_FOUND",
                f"No booking found for guest {guest_id} in room {room_number}.",
            )
        return self._row_to_booking(row)

    async def insert_booking_for_test(self, booking: BookingRecord) -> None:
        """Inserts a booking after validating room booking-period overlap (supporting room reuse across dates)."""
        async with self._transaction() as conn:
            cur = await conn.execute("SELECT * FROM bookings WHERE room = ?;", (booking.room,))
            existing = [self._row_to_booking(r) for r in await cur.fetchall()]
            validate_booking_periods([*existing, booking])
            await conn.execute(
                """
                INSERT INTO bookings (
                    guest_id, name, room, check_in_date, check_out_date,
                    status, requested_checkout_time, requested_checkout_date, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    booking.guest_id,
                    booking.name,
                    booking.room,
                    booking.check_in_date.isoformat(),
                    booking.check_out_date.isoformat(),
                    booking.status,
                    booking.requested_checkout_time,
                    booking.requested_checkout_date.isoformat() if booking.requested_checkout_date else None,
                    _utc_now().isoformat(),
                ),
            )

    async def list_menu_items(self) -> list[MenuItem]:
        conn = self._require_conn()
        async with self._lock:
            cur = await conn.execute("SELECT * FROM menu_items ORDER BY item_id ASC;")
            rows = await cur.fetchall()
        return [self._row_to_menu_item(r) for r in rows]

    async def create_pending_action(self, record: PendingActionRecord) -> PendingActionRecord:
        """Persists a PendingAction before requesting guest confirmation."""
        async with self._transaction() as conn:
            await conn.execute(
                """
                INSERT INTO pending_actions (
                    action_id, idempotency_key, session_id, request_id, invocation_id,
                    guest_id, room_number, owning_specialist, tool_name,
                    tool_arguments_json, proposal_summary, proposal_details_json,
                    payload_hash, budget_snapshot_json, execution_attempts,
                    state, created_at, expires_at, decided_at, decision_by_guest_id,
                    grant_id, grant_consumed, execution_result_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    record.action_id,
                    record.idempotency_key,
                    record.session_id,
                    record.request_id,
                    record.invocation_id,
                    record.guest_id,
                    record.room_number,
                    record.owning_specialist,
                    record.tool_name,
                    json.dumps(record.tool_arguments),
                    record.proposal_summary,
                    json.dumps(record.proposal_details),
                    record.payload_hash,
                    json.dumps(record.budget_snapshot),
                    record.execution_attempts,
                    record.state.value,
                    record.created_at.isoformat(),
                    record.expires_at.isoformat(),
                    record.decided_at.isoformat() if record.decided_at else None,
                    record.decision_by_guest_id,
                    record.grant_id,
                    int(record.grant_consumed),
                    json.dumps(record.execution_result) if record.execution_result else None,
                ),
            )
        return record

    async def get_pending_action(self, action_id: str) -> PendingActionRecord | None:
        conn = self._require_conn()
        async with self._lock:
            cur = await conn.execute("SELECT * FROM pending_actions WHERE action_id = ?;", (action_id,))
            row = await cur.fetchone()
        return self._row_to_pending_action(row) if row is not None else None

    async def get_active_pending_action_for_session(self, session_id: str) -> PendingActionRecord | None:
        """Returns the active paused or in-flight action for session_id, if any."""
        conn = self._require_conn()
        async with self._lock:
            cur = await conn.execute(
                """
                SELECT * FROM pending_actions
                WHERE session_id = ? AND state IN (?, ?, ?)
                ORDER BY created_at DESC LIMIT 1;
                """,
                (
                    session_id,
                    PendingActionState.PENDING_APPROVAL.value,
                    PendingActionState.APPROVED.value,
                    PendingActionState.EXECUTING.value,
                ),
            )
            row = await cur.fetchone()
        return self._row_to_pending_action(row) if row is not None else None

    async def list_pending_actions_for_session(self, session_id: str) -> list[PendingActionRecord]:
        conn = self._require_conn()
        async with self._lock:
            cur = await conn.execute(
                "SELECT * FROM pending_actions WHERE session_id = ? ORDER BY created_at DESC;",
                (session_id,),
            )
            rows = await cur.fetchall()
        return [self._row_to_pending_action(r) for r in rows]

    async def ping(self) -> bool:
        conn = self._require_conn()
        async with self._lock:
            cur = await conn.execute("SELECT 1;")
            row = await cur.fetchone()
        return row is not None and int(row[0]) == 1

    async def transition_pending_action(
        self,
        action_id: str,
        *,
        to_state: PendingActionState,
        guest_id: str,
        session_id: str | None = None,
        grant_id: str | None = None,
        now: datetime | None = None,
    ) -> PendingActionRecord:
        """Atomically validates and transitions a PendingAction without mutating business data."""
        current_time = now or _utc_now()
        try:
            async with self._transaction() as conn:
                cur = await conn.execute("SELECT * FROM pending_actions WHERE action_id = ?;", (action_id,))
                row = await cur.fetchone()
                if row is None:
                    raise DomainError("PENDING_ACTION_NOT_FOUND", f"Pending action {action_id} not found.")
                record = self._row_to_pending_action(row)
                if record.guest_id != guest_id or (session_id is not None and record.session_id != session_id):
                    raise DomainError("UNAUTHORIZED_APPROVAL_GUEST", "Guest cannot decide another guest's action.")

                if record.state == PendingActionState.PENDING_APPROVAL and current_time > record.expires_at:
                    await conn.execute(
                        "UPDATE pending_actions SET state = ?, decided_at = ? WHERE action_id = ?;",
                        (PendingActionState.EXPIRED.value, current_time.isoformat(), action_id),
                    )
                    if to_state != PendingActionState.EXPIRED:
                        raise DomainError("ACTION_EXPIRED", f"Pending action {action_id} has expired.")
                    record.state = PendingActionState.EXPIRED
                    record.decided_at = current_time
                    return record

                allowed = _ALLOWED_TRANSITIONS.get(record.state, frozenset())
                if to_state not in allowed:
                    raise DomainError(
                        "INVALID_STATE_TRANSITION",
                        f"Cannot transition action {action_id} from {record.state.value} to {to_state.value}.",
                    )

                decided_at = record.decided_at or current_time
                next_grant = grant_id if grant_id is not None else record.grant_id
                next_attempts = (
                    record.execution_attempts + 1
                    if to_state == PendingActionState.EXECUTING
                    else record.execution_attempts
                )
                await conn.execute(
                    """
                    UPDATE pending_actions
                    SET state = ?, decided_at = ?, decision_by_guest_id = ?, grant_id = ?, execution_attempts = ?
                    WHERE action_id = ?;
                    """,
                    (
                        to_state.value,
                        decided_at.isoformat(),
                        guest_id,
                        next_grant,
                        next_attempts,
                        action_id,
                    ),
                )
                cur2 = await conn.execute("SELECT * FROM pending_actions WHERE action_id = ?;", (action_id,))
                return self._row_to_pending_action(await cur2.fetchone())
        except DomainError as exc:
            if exc.error_code == "ACTION_EXPIRED":
                await self._mark_expired_safely(action_id=action_id, now=current_time)
            raise

    async def claim_approval_for_execution(
        self,
        action_id: str,
        *,
        guest_id: str,
        session_id: str | None = None,
        grant_id: str,
        max_execution_attempts: int = 1,
        now: datetime | None = None,
    ) -> PendingActionRecord:
        """Atomically validates approval and claims EXECUTING in one transaction (logical APPROVED->EXECUTING)."""
        current_time = now or _utc_now()
        try:
            async with self._transaction() as conn:
                cur = await conn.execute("SELECT * FROM pending_actions WHERE action_id = ?;", (action_id,))
                row = await cur.fetchone()
                if row is None:
                    raise DomainError("PENDING_ACTION_NOT_FOUND", f"Pending action {action_id} not found.")
                record = self._row_to_pending_action(row)
                if record.guest_id != guest_id or (session_id is not None and record.session_id != session_id):
                    raise DomainError("UNAUTHORIZED_APPROVAL_GUEST", "Guest cannot decide another guest's action.")

                if record.state == PendingActionState.PENDING_APPROVAL and current_time > record.expires_at:
                    raise DomainError("ACTION_EXPIRED", f"Pending action {action_id} has expired.")

                if record.state != PendingActionState.PENDING_APPROVAL:
                    raise DomainError(
                        "INVALID_STATE_TRANSITION",
                        f"Cannot approve action {action_id} from state {record.state.value}.",
                    )
                if record.execution_attempts >= max_execution_attempts:
                    raise DomainError(
                        "EXECUTION_BUDGET_EXCEEDED",
                        f"Execution attempt limit ({max_execution_attempts}) exceeded for {action_id}.",
                    )

                upd = await conn.execute(
                    """
                    UPDATE pending_actions
                    SET state = ?, decided_at = COALESCE(decided_at, ?),
                        decision_by_guest_id = ?, grant_id = ?, execution_attempts = execution_attempts + 1
                    WHERE action_id = ? AND state = ? AND execution_attempts < ?;
                    """,
                    (
                        PendingActionState.EXECUTING.value,
                        current_time.isoformat(),
                        guest_id,
                        grant_id,
                        action_id,
                        PendingActionState.PENDING_APPROVAL.value,
                        max_execution_attempts,
                    ),
                )
                if upd.rowcount != 1:
                    raise DomainError(
                        "INVALID_STATE_TRANSITION",
                        f"Concurrent state change prevented claiming action {action_id}.",
                    )
                cur2 = await conn.execute("SELECT * FROM pending_actions WHERE action_id = ?;", (action_id,))
                return self._row_to_pending_action(await cur2.fetchone())
        except DomainError as exc:
            if exc.error_code == "ACTION_EXPIRED":
                await self._mark_expired_safely(action_id=action_id, now=current_time)
            raise

    async def _preflight_idempotency_and_action(
        self,
        conn: aiosqlite.Connection,
        *,
        action_id: str,
        idempotency_key: str,
        tool_name: str,
        guest_id: str,
        room_number: str,
        payload_hash: str,
        now: datetime,
        grant_id: str | None = None,
    ) -> tuple[PendingActionRecord, dict[str, Any] | None]:
        """Checks IdempotencyExecutionLog and PendingAction eligibility inside active transaction."""
        cur_idem = await conn.execute(
            "SELECT * FROM idempotency_execution_log WHERE idempotency_key = ?;",
            (idempotency_key,),
        )
        idem_row = await cur_idem.fetchone()
        if idem_row is not None:
            if (
                idem_row["action_id"] != action_id
                or idem_row["tool_name"] != tool_name
                or idem_row["guest_id"] != guest_id
                or idem_row["room_number"] != room_number
                or idem_row["payload_hash"] != payload_hash
            ):
                raise DomainError("IDEMPOTENCY_CONFLICT", "Idempotency key does not match pending action.")

            cur_pa = await conn.execute("SELECT * FROM pending_actions WHERE action_id = ?;", (action_id,))
            pa_row = await cur_pa.fetchone()
            if pa_row is None:
                raise DomainError("PENDING_ACTION_NOT_FOUND", f"Pending action {action_id} not found.")
            pa_record = self._row_to_pending_action(pa_row)

            stored_pa_grant = pa_record.grant_id
            stored_idem_grant = idem_row["grant_id"]
            if (
                not stored_pa_grant
                or not grant_id
                or not hmac.compare_digest(stored_pa_grant, grant_id)
                or (stored_idem_grant is not None and not hmac.compare_digest(stored_idem_grant, grant_id))
            ):
                raise DomainError(
                    "APPROVAL_GRANT_INVALID",
                    "Approval grant does not match original committed execution.",
                )

            stored_result = json.loads(idem_row["result_json"])
            # Ensure pending_actions reflects COMPLETED if an earlier crash happened outside or during finalization.
            await conn.execute(
                """
                UPDATE pending_actions
                SET state = ?, grant_consumed = 1, execution_result_json = COALESCE(execution_result_json, ?)
                WHERE action_id = ? AND state != ?;
                """,
                (
                    PendingActionState.COMPLETED.value,
                    idem_row["result_json"],
                    action_id,
                    PendingActionState.COMPLETED.value,
                ),
            )
            cur_pa2 = await conn.execute("SELECT * FROM pending_actions WHERE action_id = ?;", (action_id,))
            pa_row2 = await cur_pa2.fetchone()
            assert pa_row2 is not None
            return self._row_to_pending_action(pa_row2), stored_result

        cur_pa = await conn.execute("SELECT * FROM pending_actions WHERE action_id = ?;", (action_id,))
        pa_row = await cur_pa.fetchone()
        if pa_row is None:
            raise DomainError("PENDING_ACTION_NOT_FOUND", f"Pending action {action_id} not found.")
        record = self._row_to_pending_action(pa_row)

        if (
            record.guest_id != guest_id
            or record.room_number != room_number
            or record.tool_name != tool_name
            or record.idempotency_key != idempotency_key
            or record.payload_hash != payload_hash
        ):
            raise DomainError("APPROVAL_GRANT_INVALID", "Execution parameters do not match persisted PendingAction.")

        if record.state == PendingActionState.COMPLETED:
            raise DomainError("ACTION_ALREADY_COMPLETED", f"Action {action_id} has already completed.")
        if record.state in TERMINAL_PENDING_STATES:
            raise DomainError(
                "ACTION_NOT_EXECUTABLE",
                f"Action {action_id} is in terminal state {record.state.value} and cannot execute.",
            )
        if record.state == PendingActionState.PENDING_APPROVAL and now > record.expires_at:
            await conn.execute(
                "UPDATE pending_actions SET state = ?, decided_at = ? WHERE action_id = ?;",
                (PendingActionState.EXPIRED.value, now.isoformat(), action_id),
            )
            raise DomainError("ACTION_EXPIRED", f"Pending action {action_id} expired before execution.")
        if record.state not in (PendingActionState.APPROVED, PendingActionState.EXECUTING):
            raise DomainError(
                "ACTION_NOT_EXECUTABLE",
                f"Action {action_id} is in state {record.state.value} and is not approved for execution.",
            )
        if (
            not record.grant_id
            or not grant_id
            or not hmac.compare_digest(record.grant_id, grant_id)
            or record.grant_consumed
        ):
            raise DomainError("APPROVAL_GRANT_INVALID", "Approval grant does not match pending action.")

        return record, None

    async def execute_booking_mutation_atomically(
        self,
        *,
        action_id: str,
        idempotency_key: str,
        guest_id: str,
        room_number: str,
        action: BookingActionType,
        requested_time: str | None,
        target_date: date | None,
        payload_hash: str,
        grant_id: str | None = None,
        now: datetime | None = None,
        inject_failure_before_commit: bool = False,
    ) -> tuple[BookingExecutionResult, bool]:
        """Atomically mutates booking, records idempotency log, and marks PendingAction COMPLETED."""
        exec_time = now or _utc_now()
        try:
            async with self._transaction() as conn:
                record, replay_dict = await self._preflight_idempotency_and_action(
                    conn,
                    action_id=action_id,
                    idempotency_key=idempotency_key,
                    tool_name="request_booking_action",
                    guest_id=guest_id,
                    room_number=room_number,
                    payload_hash=payload_hash,
                    now=exec_time,
                    grant_id=grant_id,
                )
                if replay_dict is not None:
                    return BookingExecutionResult.model_validate(replay_dict), True

                cur_b = await conn.execute(
                    "SELECT * FROM bookings WHERE guest_id = ? AND room = ?;",
                    (guest_id, room_number),
                )
                b_row = await cur_b.fetchone()
                if b_row is None:
                    raise DomainError(
                        "BOOKING_NOT_FOUND",
                        f"No booking found for guest {guest_id} in room {room_number}.",
                    )
                booking = self._row_to_booking(b_row)
                target_status = _validate_booking_transition(
                    booking=booking,
                    action=action,
                    target_date=target_date,
                )

                next_req_time = requested_time if action == "check_out" else booking.requested_checkout_time
                next_req_date = (
                    target_date.isoformat()
                    if action == "check_out" and target_date is not None
                    else (booking.requested_checkout_date.isoformat() if booking.requested_checkout_date else None)
                )

                await conn.execute(
                    """
                    UPDATE bookings
                    SET status = ?, requested_checkout_time = ?, requested_checkout_date = ?, updated_at = ?
                    WHERE guest_id = ? AND room = ?;
                    """,
                    (
                        target_status,
                        next_req_time,
                        next_req_date,
                        exec_time.isoformat(),
                        guest_id,
                        room_number,
                    ),
                )

                cur_b2 = await conn.execute(
                    "SELECT * FROM bookings WHERE guest_id = ? AND room = ?;",
                    (guest_id, room_number),
                )
                updated_booking = self._row_to_booking(await cur_b2.fetchone())
                result = BookingExecutionResult(
                    applied_action=action,
                    requested_time=requested_time,
                    target_date=target_date,
                    booking=updated_booking.to_tool_booking_dict(),
                )
                result_json = result.model_dump_json()

                if inject_failure_before_commit:
                    raise RuntimeError("Simulated crash before SQLite COMMIT")

                await conn.execute(
                    """
                    INSERT INTO idempotency_execution_log (
                        idempotency_key, action_id, tool_name, guest_id, room_number,
                        payload_hash, grant_id, status, result_json, committed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        idempotency_key,
                        action_id,
                        "request_booking_action",
                        guest_id,
                        room_number,
                        payload_hash,
                        record.grant_id,
                        "executed",
                        result_json,
                        exec_time.isoformat(),
                    ),
                )
                await conn.execute(
                    """
                    UPDATE pending_actions
                    SET state = ?, decided_at = COALESCE(decided_at, ?),
                        decision_by_guest_id = COALESCE(decision_by_guest_id, ?),
                        grant_consumed = 1,
                        execution_attempts = CASE WHEN execution_attempts = 0 THEN 1 ELSE execution_attempts END,
                        execution_result_json = ?
                    WHERE action_id = ?;
                    """,
                    (
                        PendingActionState.COMPLETED.value,
                        exec_time.isoformat(),
                        guest_id,
                        result_json,
                        action_id,
                    ),
                )
                return result, False
        except DomainError as exc:
            if exc.error_code == "ACTION_EXPIRED":
                # Persist EXPIRED transition in its own clean commit so expired status sticks.
                await self._mark_expired_safely(action_id=action_id, now=exec_time)
            raise

    async def execute_kitchen_order_atomically(
        self,
        *,
        action_id: str,
        idempotency_key: str,
        guest_id: str,
        room_number: str,
        resolved_lines: list[ResolvedOrderLine],
        special_instructions: str | None,
        payload_hash: str,
        grant_id: str | None = None,
        now: datetime | None = None,
        inject_failure_before_commit: bool = False,
    ) -> tuple[OrderExecutionResult, bool]:
        """Atomically re-validates hours/stock, decrements stock, inserts order, logs idempotency, and completes action."""
        exec_time = now or _utc_now()
        try:
            async with self._transaction() as conn:
                record, replay_dict = await self._preflight_idempotency_and_action(
                    conn,
                    action_id=action_id,
                    idempotency_key=idempotency_key,
                    tool_name="place_kitchen_order",
                    guest_id=guest_id,
                    room_number=room_number,
                    payload_hash=payload_hash,
                    now=exec_time,
                    grant_id=grant_id,
                )
                if replay_dict is not None:
                    return OrderExecutionResult.model_validate(replay_dict), True

                # 1. Re-verify guest is checked-in.
                cur_b = await conn.execute(
                    "SELECT * FROM bookings WHERE guest_id = ? AND room = ?;",
                    (guest_id, room_number),
                )
                b_row = await cur_b.fetchone()
                if b_row is None:
                    raise DomainError(
                        "BOOKING_NOT_FOUND",
                        f"No booking found for guest {guest_id} in room {room_number}.",
                    )
                if b_row["status"] != "checked-in":
                    raise DomainError(
                        "GUEST_NOT_CHECKED_IN",
                        f"Room orders require checked-in status (current status: {b_row['status']}).",
                    )

                # 2. Re-verify kitchen is open now in configured IANA timezone.
                hours = self.get_kitchen_hours()
                local_exec_time = hours.resolve_datetime(exec_time)
                if hours.meal_at(local_exec_time.time()) is None:
                    windows = ", ".join(f"{m.meal} {m.open_time}-{m.close_time}" for m in hours.meals)
                    raise DomainError(
                        "KITCHEN_CLOSED",
                        f"The kitchen is currently closed. Meal hours: {windows}.",
                    )

                # 3. Re-verify stock and decrement atomically.
                total_price = 0.0
                final_lines: list[ResolvedOrderLine] = []
                for line in resolved_lines:
                    cur_m = await conn.execute(
                        "SELECT * FROM menu_items WHERE item_id = ?;",
                        (line.item_id,),
                    )
                    m_row = await cur_m.fetchone()
                    if m_row is None:
                        raise DomainError("ITEM_NOT_FOUND", f"Menu item {line.item_id} not found.")
                    menu_item = self._row_to_menu_item(m_row)
                    if menu_item.stock == 0:
                        raise DomainError("OUT_OF_STOCK", f"{menu_item.name} is currently out of stock.")
                    if line.quantity > menu_item.stock:
                        raise DomainError(
                            "INSUFFICIENT_STOCK",
                            f"Only {menu_item.stock} unit(s) of {menu_item.name} remain in stock.",
                        )

                    upd = await conn.execute(
                        "UPDATE menu_items SET stock = stock - ? WHERE item_id = ? AND stock >= ?;",
                        (line.quantity, menu_item.item_id, line.quantity),
                    )
                    if upd.rowcount != 1:
                        raise DomainError(
                            "INSUFFICIENT_STOCK",
                            f"Concurrent stock update left insufficient {menu_item.name}.",
                        )

                    line_total = round(menu_item.price * line.quantity, 2)
                    total_price = round(total_price + line_total, 2)
                    final_lines.append(
                        ResolvedOrderLine(
                            item_id=menu_item.item_id,
                            name=menu_item.name,
                            quantity=line.quantity,
                            unit_price=round(menu_item.price, 2),
                            line_total=line_total,
                            allergens=list(menu_item.allergens),
                        )
                    )

                order_id = f"ord_{uuid.uuid4().hex[:10]}"
                await conn.execute(
                    """
                    INSERT INTO kitchen_orders (
                        order_id, idempotency_key, guest_id, room,
                        items_json, total_price, special_instructions, placed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        order_id,
                        idempotency_key,
                        guest_id,
                        room_number,
                        json.dumps([ln.model_dump() for ln in final_lines]),
                        total_price,
                        special_instructions,
                        exec_time.isoformat(),
                    ),
                )

                result = OrderExecutionResult(
                    order_id=order_id,
                    guest_id=guest_id,
                    room=room_number,
                    line_items=final_lines,
                    total_price=total_price,
                    placed_at=exec_time,
                )
                result_json = result.model_dump_json()

                if inject_failure_before_commit:
                    raise RuntimeError("Simulated crash before SQLite COMMIT")

                await conn.execute(
                    """
                    INSERT INTO idempotency_execution_log (
                        idempotency_key, action_id, tool_name, guest_id, room_number,
                        payload_hash, grant_id, status, result_json, committed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        idempotency_key,
                        action_id,
                        "place_kitchen_order",
                        guest_id,
                        room_number,
                        payload_hash,
                        record.grant_id,
                        "executed",
                        result_json,
                        exec_time.isoformat(),
                    ),
                )
                await conn.execute(
                    """
                    UPDATE pending_actions
                    SET state = ?, decided_at = COALESCE(decided_at, ?),
                        decision_by_guest_id = COALESCE(decision_by_guest_id, ?),
                        grant_consumed = 1,
                        execution_attempts = CASE WHEN execution_attempts = 0 THEN 1 ELSE execution_attempts END,
                        execution_result_json = ?
                    WHERE action_id = ?;
                    """,
                    (
                        PendingActionState.COMPLETED.value,
                        exec_time.isoformat(),
                        guest_id,
                        result_json,
                        action_id,
                    ),
                )
                return result, False
        except DomainError as exc:
            if exc.error_code == "ACTION_EXPIRED":
                await self._mark_expired_safely(action_id=action_id, now=exec_time)
            raise

    async def _mark_expired_safely(self, *, action_id: str, now: datetime) -> None:
        async with self._transaction() as conn:
            await conn.execute(
                "UPDATE pending_actions SET state = ?, decided_at = ? WHERE action_id = ? AND state = ?;",
                (
                    PendingActionState.EXPIRED.value,
                    now.isoformat(),
                    action_id,
                    PendingActionState.PENDING_APPROVAL.value,
                ),
            )

    async def reconcile_stale_executing_actions(self) -> list[PendingActionRecord]:
        """Crash recovery: reconciles stale APPROVED/EXECUTING rows against IdempotencyExecutionLog without re-executing."""
        reconciled: list[PendingActionRecord] = []
        async with self._transaction() as conn:
            cur = await conn.execute(
                "SELECT * FROM pending_actions WHERE state IN (?, ?);",
                (PendingActionState.APPROVED.value, PendingActionState.EXECUTING.value),
            )
            rows = await cur.fetchall()
            for row in rows:
                record = self._row_to_pending_action(row)
                cur_idem = await conn.execute(
                    "SELECT * FROM idempotency_execution_log WHERE idempotency_key = ?;",
                    (record.idempotency_key,),
                )
                idem_row = await cur_idem.fetchone()
                if idem_row is not None:
                    id_matches = (
                        idem_row["idempotency_key"] == record.idempotency_key
                        and idem_row["action_id"] == record.action_id
                        and idem_row["guest_id"] == record.guest_id
                        and idem_row["room_number"] == record.room_number
                        and idem_row["tool_name"] == record.tool_name
                        and idem_row["payload_hash"] == record.payload_hash
                    )
                    stored_grant = idem_row["grant_id"]
                    grant_matches = bool(
                        record.grant_id
                        and stored_grant
                        and hmac.compare_digest(stored_grant, record.grant_id)
                    )
                    if id_matches and grant_matches:
                        await conn.execute(
                            """
                            UPDATE pending_actions
                            SET state = ?, grant_consumed = 1, execution_result_json = ?
                            WHERE action_id = ?;
                            """,
                            (
                                PendingActionState.COMPLETED.value,
                                idem_row["result_json"],
                                record.action_id,
                            ),
                        )
                    else:
                        logger.error(
                            "Startup reconciliation detected idempotency identity/grant mismatch; "
                            "marking action FAILED instead of COMPLETED (action_id=%s, idempotency_key=%s, "
                            "idem_action_id=%s, grant_present=%s, grant_match=%s).",
                            record.action_id,
                            record.idempotency_key,
                            idem_row["action_id"],
                            bool(record.grant_id and stored_grant),
                            grant_matches,
                        )
                        await conn.execute(
                            "UPDATE pending_actions SET state = ? WHERE action_id = ?;",
                            (PendingActionState.FAILED.value, record.action_id),
                        )
                else:
                    await conn.execute(
                        "UPDATE pending_actions SET state = ? WHERE action_id = ?;",
                        (PendingActionState.FAILED.value, record.action_id),
                    )
                cur_upd = await conn.execute(
                    "SELECT * FROM pending_actions WHERE action_id = ?;",
                    (record.action_id,),
                )
                reconciled.append(self._row_to_pending_action(await cur_upd.fetchone()))
        return reconciled

    async def count_orders_for_guest(self, guest_id: str) -> int:
        conn = self._require_conn()
        async with self._lock:
            cur = await conn.execute("SELECT COUNT(*) FROM kitchen_orders WHERE guest_id = ?;", (guest_id,))
            return int((await cur.fetchone())[0])

    async def check_and_register_mcp_nonce(
        self,
        *,
        host_id: str,
        nonce: str,
        now_epoch: float,
        expires_at: float,
    ) -> bool:
        """Atomically evicts expired nonces and registers (host_id, nonce) in SQLite."""
        async with self._transaction() as conn:
            await conn.execute("DELETE FROM mcp_nonce_replay WHERE expires_at <= ?;", (now_epoch,))
            cur = await conn.execute(
                """
                INSERT OR IGNORE INTO mcp_nonce_replay (host_id, nonce, registered_at, expires_at)
                VALUES (?, ?, ?, ?);
                """,
                (host_id, nonce, now_epoch, expires_at),
            )
            return cur.rowcount == 1

    async def cleanup_expired_mcp_nonces(self, *, now_epoch: float) -> int:
        async with self._transaction() as conn:
            cur = await conn.execute("DELETE FROM mcp_nonce_replay WHERE expires_at <= ?;", (now_epoch,))
            return int(cur.rowcount)

    async def count_mcp_nonces(self) -> int:
        conn = self._require_conn()
        async with self._lock:
            cur = await conn.execute("SELECT COUNT(*) FROM mcp_nonce_replay;")
            return int((await cur.fetchone())[0])


def _validate_booking_transition(
    *,
    booking: BookingRecord,
    action: BookingActionType,
    target_date: date | None,
) -> str:
    """Validates booking state transitions per tool-contracts.md §3.3."""
    if booking.status == "checked-out":
        raise DomainError(
            "ALREADY_CHECKED_OUT",
            f"Booking for room {booking.room} is already checked-out.",
        )

    if action == "check_in":
        if booking.status == "checked-in":
            raise DomainError(
                "ALREADY_CHECKED_IN",
                f"Guest {booking.name} in room {booking.room} is already checked-in.",
            )
        if target_date is not None and target_date > booking.check_out_date:
            raise DomainError(
                "INVALID_BOOKING_ACTION",
                f"Check-in date {target_date} cannot be after checkout date {booking.check_out_date}.",
            )
        return "checked-in"

    if action == "check_out":
        if booking.status == "booked":
            raise DomainError(
                "CHECKOUT_BEFORE_CHECKIN",
                f"Guest {booking.name} in room {booking.room} has status 'booked' and must check in before checking out.",
            )
        if target_date is not None and target_date < booking.check_in_date:
            raise DomainError(
                "INVALID_BOOKING_ACTION",
                f"Checkout date {target_date} cannot precede check-in date {booking.check_in_date}.",
            )
        return "checked-out"

    raise DomainError("INVALID_BOOKING_ACTION", f"Unsupported booking action: {action!r}")
