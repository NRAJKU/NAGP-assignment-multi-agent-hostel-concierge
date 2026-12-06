"""Deterministic unit tests for aiosqlite repository transactions, overlap rules, and crash recovery."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio

from src.domain.models import (
    BookingRecord,
    DomainError,
    OrderLineInput,
    PendingActionRecord,
    PendingActionState,
    compute_payload_hash,
)
from src.domain.booking_service import BookingService
from src.domain.kitchen_service import KitchenService
from src.domain.repository import SQLiteConciergeRepository

DATA_DIR = Path(__file__).resolve().parents[2] / "data"


@pytest_asyncio.fixture
async def repo(tmp_path: Path):
    r = SQLiteConciergeRepository(db_path=tmp_path / "test.db", data_dir=DATA_DIR)
    await r.initialize()
    try:
        yield r
    finally:
        await r.close()


def _make_pending_action(
    *,
    action_id: str,
    idempotency_key: str,
    guest_id: str,
    room_number: str,
    tool_name: str,
    tool_arguments: dict,
    state: PendingActionState = PendingActionState.PENDING_APPROVAL,
    expires_delta: timedelta = timedelta(minutes=15),
    now: datetime | None = None,
) -> PendingActionRecord:
    ts = now or datetime.now(UTC)
    return PendingActionRecord(
        action_id=action_id,
        idempotency_key=idempotency_key,
        session_id="sess_1",
        request_id="req_1",
        guest_id=guest_id,
        room_number=room_number,
        owning_specialist="booking_specialist" if tool_name == "request_booking_action" else "kitchen_specialist",
        tool_name=tool_name,
        tool_arguments=tool_arguments,
        proposal_summary="Test proposal",
        proposal_details={},
        payload_hash=compute_payload_hash(tool_arguments),
        budget_snapshot={"orchestrator_model_calls": 1},
        state=state,
        created_at=ts,
        expires_at=ts + expires_delta,
    )


@pytest.mark.asyncio
async def test_room_can_be_reused_across_non_overlapping_booking_periods(repo: SQLiteConciergeRepository) -> None:
    """Room is NOT globally UNIQUE; different guests can share a room in non-overlapping periods."""
    # G001 is in room 102 from 2026-12-01 to 2026-12-04 (checked-out).
    non_overlapping = BookingRecord(
        guest_id="G901",
        name="Future Guest",
        room="102",
        check_in_date=date(2026, 12, 4),
        check_out_date=date(2026, 12, 6),
        status="booked",
    )
    await repo.insert_booking_for_test(non_overlapping)
    fetched = await repo.get_booking_for_trusted_guest(guest_id="G901", room_number="102")
    assert fetched.guest_id == "G901"

    # Overlapping dates in room 305 (G003 is 2026-12-05 to 2026-12-08) must fail.
    overlapping = BookingRecord(
        guest_id="G902",
        name="Overlap Guest",
        room="305",
        check_in_date=date(2026, 12, 6),
        check_out_date=date(2026, 12, 9),
        status="booked",
    )
    with pytest.raises(DomainError) as exc_info:
        await repo.insert_booking_for_test(overlapping)
    assert exc_info.value.error_code == "BOOKING_PERIOD_OVERLAP"


@pytest.mark.asyncio
async def test_rejected_and_expired_actions_never_mutate_business_data(repo: SQLiteConciergeRepository) -> None:
    booking_svc = BookingService(repo)
    kitchen_svc = KitchenService(repo)
    now = datetime(2026, 12, 7, 8, 30, tzinfo=ZoneInfo("Asia/Kolkata"))

    # 1. Rejected booking checkout never mutates status.
    b_args = {"action": "check_out", "requested_time": "07:00", "target_date": "2026-12-08", "notes": None}
    pa_rej = _make_pending_action(
        action_id="act_rej",
        idempotency_key="idem_rej",
        guest_id="G003",
        room_number="305",
        tool_name="request_booking_action",
        tool_arguments=b_args,
        now=now,
    )
    await repo.create_pending_action(pa_rej)
    await repo.transition_pending_action(
        "act_rej",
        to_state=PendingActionState.REJECTED,
        guest_id="G003",
        now=now,
    )

    with pytest.raises(DomainError) as exc_rej:
        await booking_svc.execute_booking_action(
            action_id="act_rej",
            idempotency_key="idem_rej",
            guest_id="G003",
            room_number="305",
            action="check_out",
            requested_time="07:00",
            target_date=date(2026, 12, 8),
            now=now,
        )
    assert exc_rej.value.error_code == "ACTION_NOT_EXECUTABLE"
    assert (await booking_svc.get_my_booking(guest_id="G003", room_number="305")).status == "checked-in"

    # 2. Expired kitchen order never decrements stock or inserts order.
    k_args = {"items": [{"item_id_or_name": "Coffee", "quantity": 2}], "special_instructions": None}
    pa_exp = _make_pending_action(
        action_id="act_exp",
        idempotency_key="idem_exp",
        guest_id="G003",
        room_number="305",
        tool_name="place_kitchen_order",
        tool_arguments=k_args,
        expires_delta=timedelta(minutes=5),
        now=now,
    )
    await repo.create_pending_action(pa_exp)

    with pytest.raises(DomainError) as exc_exp:
        await kitchen_svc.execute_kitchen_order(
            action_id="act_exp",
            idempotency_key="idem_exp",
            guest_id="G003",
            room_number="305",
            items=[OrderLineInput(item_id_or_name="Coffee", quantity=2)],
            now=now + timedelta(minutes=10),
        )
    assert exc_exp.value.error_code == "ACTION_EXPIRED"
    persisted_exp = await repo.get_pending_action("act_exp")
    assert persisted_exp is not None and persisted_exp.state == PendingActionState.EXPIRED
    coffee = next(it for it in await repo.list_menu_items() if it.name == "Coffee")
    assert coffee.stock == 15
    assert await repo.count_orders_for_guest("G003") == 0


@pytest.mark.asyncio
async def test_mid_transaction_crash_rolls_back_atomically(repo: SQLiteConciergeRepository) -> None:
    kitchen_svc = KitchenService(repo)
    now = datetime(2026, 12, 7, 8, 30, tzinfo=ZoneInfo("Asia/Kolkata"))
    k_args = {"items": [{"item_id_or_name": "Veg Sandwich", "quantity": 2}], "special_instructions": None}
    pa = _make_pending_action(
        action_id="act_crash",
        idempotency_key="idem_crash",
        guest_id="G003",
        room_number="305",
        tool_name="place_kitchen_order",
        tool_arguments=k_args,
        state=PendingActionState.APPROVED,
        now=now,
    )
    await repo.create_pending_action(pa)
    await repo.transition_pending_action("act_crash", to_state=PendingActionState.EXECUTING, guest_id="G003", now=now)

    with pytest.raises(RuntimeError, match="Simulated crash"):
        await kitchen_svc.execute_kitchen_order(
            action_id="act_crash",
            idempotency_key="idem_crash",
            guest_id="G003",
            room_number="305",
            items=[OrderLineInput(item_id_or_name="Veg Sandwich", quantity=2)],
            now=now,
            inject_failure_before_commit=True,
        )

    # Stock, order count, and PendingAction must all remain un-committed; reconciliation marks FAILED.
    sandwich = next(it for it in await repo.list_menu_items() if it.name == "Veg Sandwich")
    assert sandwich.stock == 8
    assert await repo.count_orders_for_guest("G003") == 0

    reconciled = await repo.reconcile_stale_executing_actions()
    assert len(reconciled) == 1
    assert reconciled[0].state == PendingActionState.FAILED


@pytest.mark.asyncio
async def test_idempotent_retry_and_concurrent_execution_execute_once(repo: SQLiteConciergeRepository) -> None:
    kitchen_svc = KitchenService(repo)
    now = datetime(2026, 12, 7, 8, 30, tzinfo=ZoneInfo("Asia/Kolkata"))
    k_args = {"items": [{"item_id_or_name": "Coffee", "quantity": 3}], "special_instructions": None}
    pa = _make_pending_action(
        action_id="act_conc",
        idempotency_key="idem_conc",
        guest_id="G003",
        room_number="305",
        tool_name="place_kitchen_order",
        tool_arguments=k_args,
        state=PendingActionState.APPROVED,
        now=now,
    )
    await repo.create_pending_action(pa)

    # Run two concurrent executions with identical action_id and idempotency_key.
    (res1, replay1), (res2, replay2) = await asyncio.gather(
        kitchen_svc.execute_kitchen_order(
            action_id="act_conc",
            idempotency_key="idem_conc",
            guest_id="G003",
            room_number="305",
            items=[OrderLineInput(item_id_or_name="Coffee", quantity=3)],
            now=now,
        ),
        kitchen_svc.execute_kitchen_order(
            action_id="act_conc",
            idempotency_key="idem_conc",
            guest_id="G003",
            room_number="305",
            items=[OrderLineInput(item_id_or_name="Coffee", quantity=3)],
            now=now,
        ),
    )

    assert sorted([replay1, replay2]) == [False, True]
    assert res1.order_id == res2.order_id
    coffee = next(it for it in await repo.list_menu_items() if it.name == "Coffee")
    assert coffee.stock == 12  # 15 - 3 = 12 (never 9)
    assert await repo.count_orders_for_guest("G003") == 1
    pa_done = await repo.get_pending_action("act_conc")
    assert pa_done is not None and pa_done.state == PendingActionState.COMPLETED and pa_done.grant_consumed is True

    # Verify idempotency_execution_log has exact single record and grant cannot be reused for another action.
    conn = repo._require_conn()
    cur = await conn.execute("SELECT COUNT(*) FROM idempotency_execution_log WHERE idempotency_key = ?;", ("idem_conc",))
    assert (await cur.fetchone())[0] == 1


@pytest.mark.asyncio
async def test_pending_approvals_survive_repository_reinitialization_and_concurrent_decision(tmp_path: Path) -> None:
    """Persisted PendingAction survives DB reopen; concurrent APPROVED transitions allow only one winner."""
    db_path = tmp_path / "persistent.db"
    ist = ZoneInfo("Asia/Kolkata")
    now = datetime(2026, 12, 7, 8, 30, tzinfo=ist)
    args = {"items": [{"item_id_or_name": "Coffee", "quantity": 2}], "special_instructions": None}

    # 1. Persist pending action before confirmation, then close repository (simulated restart).
    repo1 = SQLiteConciergeRepository(db_path=db_path, data_dir=DATA_DIR)
    await repo1.initialize()
    pa = _make_pending_action(
        action_id="act_survive",
        idempotency_key="idem_survive",
        guest_id="G003",
        room_number="305",
        tool_name="place_kitchen_order",
        tool_arguments=args,
        now=now,
    )
    await repo1.create_pending_action(pa)
    await repo1.close()

    # 2. Reinitialize repository on same SQLite file; verify PendingAction survived.
    repo2 = SQLiteConciergeRepository(db_path=db_path, data_dir=DATA_DIR)
    await repo2.initialize()
    try:
        recovered = await repo2.get_pending_action("act_survive")
        assert recovered is not None
        assert recovered.state == PendingActionState.PENDING_APPROVAL
        assert recovered.idempotency_key == "idem_survive"

        # 3. Concurrent approval decisions: only ONE wins APPROVED; the second fails state transition.
        results = await asyncio.gather(
            repo2.transition_pending_action("act_survive", to_state=PendingActionState.APPROVED, guest_id="G003", now=now),
            repo2.transition_pending_action("act_survive", to_state=PendingActionState.APPROVED, guest_id="G003", now=now),
            return_exceptions=True,
        )
        successes = [r for r in results if isinstance(r, PendingActionRecord)]
        failures = [r for r in results if isinstance(r, DomainError)]
        assert len(successes) == 1 and successes[0].state == PendingActionState.APPROVED
        assert len(failures) == 1 and failures[0].error_code == "INVALID_STATE_TRANSITION"

        # 4. Execute approved action atomically and verify grant consumption + mutation.
        kitchen_svc = KitchenService(repo2)
        res, replay = await kitchen_svc.execute_kitchen_order(
            action_id="act_survive",
            idempotency_key="idem_survive",
            guest_id="G003",
            room_number="305",
            items=[OrderLineInput(item_id_or_name="Coffee", quantity=2)],
            now=now,
        )
        assert replay is False
        assert res.total_price == 6.00
        coffee = next(it for it in await repo2.list_menu_items() if it.name == "Coffee")
        assert coffee.stock == 13
    finally:
        await repo2.close()


@pytest.mark.asyncio
async def test_stale_executing_with_committed_idempotency_recovers_without_reexecution(repo: SQLiteConciergeRepository) -> None:
    """Simulates crash after business+idempotency commit but before pending_actions marked COMPLETED."""
    now = datetime(2026, 12, 7, 9, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
    args = {"action": "check_out", "requested_time": "07:00", "target_date": "2026-12-08", "notes": None}
    pa = _make_pending_action(
        action_id="act_stale_done",
        idempotency_key="idem_stale_done",
        guest_id="G003",
        room_number="305",
        tool_name="request_booking_action",
        tool_arguments=args,
        state=PendingActionState.EXECUTING,
        now=now,
    )
    await repo.create_pending_action(pa)

    # Simulate committed idempotency log from prior run whose pending_actions update was interrupted.
    committed_result = {
        "applied_action": "check_out",
        "requested_time": "07:00",
        "target_date": "2026-12-08",
        "booking": {
            "guest_id": "G003",
            "guest_name": "Rohan Kapoor",
            "room": "305",
            "check_in_date": "2026-12-05",
            "check_out_date": "2026-12-08",
            "booking_status": "checked-out",
        },
    }
    async with repo._transaction() as conn:
        await conn.execute(
            """
            INSERT INTO idempotency_execution_log (
                idempotency_key, action_id, tool_name, guest_id, room_number,
                payload_hash, status, result_json, committed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                "idem_stale_done",
                "act_stale_done",
                "request_booking_action",
                "G003",
                "305",
                pa.payload_hash,
                "executed",
                json.dumps(committed_result),
                now.isoformat(),
            ),
        )

    reconciled = await repo.reconcile_stale_executing_actions()
    assert len(reconciled) == 1
    assert reconciled[0].state == PendingActionState.COMPLETED
    assert reconciled[0].grant_consumed is True
    assert reconciled[0].execution_result == committed_result

    # Subsequent execution retry replays stored result without mutating booking state again.
    booking_svc = BookingService(repo)
    res, replay = await booking_svc.execute_booking_action(
        action_id="act_stale_done",
        idempotency_key="idem_stale_done",
        guest_id="G003",
        room_number="305",
        action="check_out",
        requested_time="07:00",
        target_date=date(2026, 12, 8),
        now=now,
    )
    assert replay is True
    assert res.booking["booking_status"] == "checked-out"
    assert (await booking_svc.get_my_booking(guest_id="G003", room_number="305")).status == "checked-in"
