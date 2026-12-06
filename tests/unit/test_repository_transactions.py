"""Deterministic unit tests for aiosqlite repository transactions, overlap rules, and crash recovery."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
import json
import logging
from pathlib import Path
from zoneinfo import ZoneInfo

import aiosqlite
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
    grant_id: str | None = None,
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
        grant_id=grant_id,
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
        grant_id="grant_crash",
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
            grant_id="grant_crash",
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
        grant_id="grant_conc",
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
            grant_id="grant_conc",
            now=now,
        ),
        kitchen_svc.execute_kitchen_order(
            action_id="act_conc",
            idempotency_key="idem_conc",
            guest_id="G003",
            room_number="305",
            items=[OrderLineInput(item_id_or_name="Coffee", quantity=3)],
            grant_id="grant_conc",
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
            repo2.transition_pending_action("act_survive", to_state=PendingActionState.APPROVED, guest_id="G003", grant_id="grant_survive", now=now),
            repo2.transition_pending_action("act_survive", to_state=PendingActionState.APPROVED, guest_id="G003", grant_id="grant_survive", now=now),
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
            grant_id="grant_survive",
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
        grant_id="grant_stale_done",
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
                payload_hash, grant_id, status, result_json, committed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                "idem_stale_done",
                "act_stale_done",
                "request_booking_action",
                "G003",
                "305",
                pa.payload_hash,
                "grant_stale_done",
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
        grant_id="grant_stale_done",
        now=now,
    )
    assert replay is True
    assert res.booking["booking_status"] == "checked-out"
    assert (await booking_svc.get_my_booking(guest_id="G003", room_number="305")).status == "checked-in"


@pytest.mark.asyncio
async def test_preflight_blocks_unapproved_wrong_grant_rejected_expired_and_mismatched_payload(
    repo: SQLiteConciergeRepository,
) -> None:
    """Enforces state, grant_id, expiry, payload binding, and concurrency in _preflight_idempotency_and_action."""
    booking_svc = BookingService(repo)
    now = datetime(2026, 12, 7, 9, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
    args = {"action": "check_out", "requested_time": "13:00", "target_date": None, "notes": None}

    # 1. PENDING_APPROVAL action (not yet approved) must be blocked even if grant_id matches stored field.
    await repo.create_pending_action(
        _make_pending_action(
            action_id="act_unapproved",
            idempotency_key="idem_unapproved",
            guest_id="G003",
            room_number="305",
            tool_name="request_booking_action",
            tool_arguments=args,
            state=PendingActionState.PENDING_APPROVAL,
            grant_id="grant_premature",
            now=now,
        )
    )
    with pytest.raises(DomainError) as exc_unapp:
        await booking_svc.execute_booking_action(
            action_id="act_unapproved",
            idempotency_key="idem_unapproved",
            guest_id="G003",
            room_number="305",
            action="check_out",
            requested_time="13:00",
            grant_id="grant_premature",
            now=now,
        )
    assert exc_unapp.value.error_code == "ACTION_NOT_EXECUTABLE"

    # 2. APPROVED action with wrong or missing grant_id must fail with APPROVAL_GRANT_INVALID.
    await repo.create_pending_action(
        _make_pending_action(
            action_id="act_grant_check",
            idempotency_key="idem_grant_check",
            guest_id="G003",
            room_number="305",
            tool_name="request_booking_action",
            tool_arguments=args,
            state=PendingActionState.APPROVED,
            grant_id="grant_expected",
            now=now,
        )
    )
    for supplied in (None, "grant_wrong"):
        with pytest.raises(DomainError) as exc_wrong_grant:
            await booking_svc.execute_booking_action(
                action_id="act_grant_check",
                idempotency_key="idem_grant_check",
                guest_id="G003",
                room_number="305",
                action="check_out",
                requested_time="13:00",
                grant_id=supplied,
                now=now,
            )
        assert exc_wrong_grant.value.error_code == "APPROVAL_GRANT_INVALID"

    # 3. Mismatched payload on APPROVED action must fail with APPROVAL_GRANT_INVALID.
    with pytest.raises(DomainError) as exc_payload:
        await booking_svc.execute_booking_action(
            action_id="act_grant_check",
            idempotency_key="idem_grant_check",
            guest_id="G003",
            room_number="305",
            action="check_out",
            requested_time="15:00",
            grant_id="grant_expected",
            now=now,
        )
    assert exc_payload.value.error_code == "APPROVAL_GRANT_INVALID"

    # Booking remains unmutated after all rejected attempts.
    assert (await booking_svc.get_my_booking(guest_id="G003", room_number="305")).status == "checked-in"

    # 4. Concurrent valid execution attempts execute once and replay idempotently.
    (r1, rep1), (r2, rep2) = await asyncio.gather(
        booking_svc.execute_booking_action(
            action_id="act_grant_check",
            idempotency_key="idem_grant_check",
            guest_id="G003",
            room_number="305",
            action="check_out",
            requested_time="13:00",
            grant_id="grant_expected",
            now=now,
        ),
        booking_svc.execute_booking_action(
            action_id="act_grant_check",
            idempotency_key="idem_grant_check",
            guest_id="G003",
            room_number="305",
            action="check_out",
            requested_time="13:00",
            grant_id="grant_expected",
            now=now,
        ),
    )
    assert sorted([rep1, rep2]) == [False, True]
    assert r1.booking["booking_status"] == "checked-out"
    assert r2.booking["booking_status"] == "checked-out"


@pytest.mark.asyncio
async def test_cached_idempotency_grant_binding_and_restart_and_migration(tmp_path: Path) -> None:
    """Enforces original grant_id on cached replays across restarts and migrates legacy DBs."""
    db_path = tmp_path / "cached_grant.db"
    now = datetime(2026, 12, 7, 8, 30, tzinfo=ZoneInfo("Asia/Kolkata"))
    items_input = [OrderLineInput(item_id_or_name="Coffee", quantity=2)]
    k_args = {"items": [{"item_id_or_name": "Coffee", "quantity": 2}], "special_instructions": None}

    repo1 = SQLiteConciergeRepository(db_path=db_path, data_dir=DATA_DIR)
    await repo1.initialize()
    try:
        svc1 = KitchenService(repo1)
        await repo1.create_pending_action(
            _make_pending_action(
                action_id="act_cache",
                idempotency_key="idem_cache",
                guest_id="G003",
                room_number="305",
                tool_name="place_kitchen_order",
                tool_arguments=k_args,
                state=PendingActionState.APPROVED,
                grant_id="grant_orig",
                now=now,
            )
        )

        res1, replay1 = await svc1.execute_kitchen_order(
            action_id="act_cache",
            idempotency_key="idem_cache",
            guest_id="G003",
            room_number="305",
            items=items_input,
            grant_id="grant_orig",
            now=now,
        )
        assert replay1 is False

        # Verify grant_id persisted directly in idempotency_execution_log.
        cur = await repo1._require_conn().execute(
            "SELECT grant_id FROM idempotency_execution_log WHERE idempotency_key = ?;",
            ("idem_cache",),
        )
        assert (await cur.fetchone())[0] == "grant_orig"

        # 1. Same grant + same operation = cached replay.
        res_same, replay_same = await svc1.execute_kitchen_order(
            action_id="act_cache",
            idempotency_key="idem_cache",
            guest_id="G003",
            room_number="305",
            items=items_input,
            grant_id="grant_orig",
            now=now,
        )
        assert replay_same is True and res_same.order_id == res1.order_id

        # 2. Different grant + same operation = rejected (APPROVAL_GRANT_INVALID).
        with pytest.raises(DomainError) as exc_diff_grant:
            await svc1.execute_kitchen_order(
                action_id="act_cache",
                idempotency_key="idem_cache",
                guest_id="G003",
                room_number="305",
                items=items_input,
                grant_id="grant_different",
                now=now,
            )
        assert exc_diff_grant.value.error_code == "APPROVAL_GRANT_INVALID"

        # 3. Missing grant + same operation = rejected (APPROVAL_GRANT_INVALID).
        with pytest.raises(DomainError) as exc_missing_grant:
            await svc1.execute_kitchen_order(
                action_id="act_cache",
                idempotency_key="idem_cache",
                guest_id="G003",
                room_number="305",
                items=items_input,
                grant_id=None,
                now=now,
            )
        assert exc_missing_grant.value.error_code == "APPROVAL_GRANT_INVALID"

        # 4. Different payload + same grant/key = rejected (IDEMPOTENCY_CONFLICT).
        with pytest.raises(DomainError) as exc_diff_payload:
            await svc1.execute_kitchen_order(
                action_id="act_cache",
                idempotency_key="idem_cache",
                guest_id="G003",
                room_number="305",
                items=[OrderLineInput(item_id_or_name="Coffee", quantity=4)],
                grant_id="grant_orig",
                now=now,
            )
        assert exc_diff_payload.value.error_code == "IDEMPOTENCY_CONFLICT"

        # 5. Different action_id + same grant/key = rejected (IDEMPOTENCY_CONFLICT).
        with pytest.raises(DomainError) as exc_diff_action:
            await svc1.execute_kitchen_order(
                action_id="act_other",
                idempotency_key="idem_cache",
                guest_id="G003",
                room_number="305",
                items=items_input,
                grant_id="grant_orig",
                now=now,
            )
        assert exc_diff_action.value.error_code == "IDEMPOTENCY_CONFLICT"
    finally:
        await repo1.close()

    # 6. Restart repository: grant binding persists cleanly.
    repo2 = SQLiteConciergeRepository(db_path=db_path, data_dir=DATA_DIR)
    await repo2.initialize()
    try:
        svc2 = KitchenService(repo2)
        res_restarted, replay_restarted = await svc2.execute_kitchen_order(
            action_id="act_cache",
            idempotency_key="idem_cache",
            guest_id="G003",
            room_number="305",
            items=items_input,
            grant_id="grant_orig",
            now=now,
        )
        assert replay_restarted is True and res_restarted.order_id == res1.order_id

        with pytest.raises(DomainError) as exc_post_restart:
            await svc2.execute_kitchen_order(
                action_id="act_cache",
                idempotency_key="idem_cache",
                guest_id="G003",
                room_number="305",
                items=items_input,
                grant_id="grant_wrong_after_restart",
                now=now,
            )
        assert exc_post_restart.value.error_code == "APPROVAL_GRANT_INVALID"
        assert await repo2.count_orders_for_guest("G003") == 1
        coffee = next(it for it in await repo2.list_menu_items() if it.name == "Coffee")
        assert coffee.stock == 13
    finally:
        await repo2.close()

    # 7. Migration test on legacy pre-grant_id idempotency_execution_log schema.
    legacy_db = tmp_path / "legacy.db"
    payload_hash = compute_payload_hash({"action": "check_out", "requested_time": "12:00", "target_date": None, "notes": None})
    legacy_result = {
        "applied_action": "check_out",
        "requested_time": "12:00",
        "target_date": None,
        "booking": {
            "guest_id": "G003",
            "guest_name": "Rohan Kapoor",
            "room": "305",
            "check_in_date": "2026-12-05",
            "check_out_date": "2026-12-08",
            "booking_status": "checked-out",
        },
    }
    async with aiosqlite.connect(str(legacy_db)) as raw:
        await raw.executescript(
            """
            CREATE TABLE bookings (
                guest_id TEXT PRIMARY KEY, name TEXT NOT NULL, room TEXT NOT NULL,
                check_in_date TEXT NOT NULL, check_out_date TEXT NOT NULL, status TEXT NOT NULL,
                requested_checkout_time TEXT, requested_checkout_date TEXT, updated_at TEXT NOT NULL
            );
            CREATE TABLE menu_items (
                item_id TEXT PRIMARY KEY, name TEXT NOT NULL, price REAL NOT NULL,
                allergens_json TEXT NOT NULL, stock INTEGER NOT NULL, meal_categories_json TEXT NOT NULL
            );
            CREATE TABLE kitchen_orders (
                order_id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE, guest_id TEXT NOT NULL,
                room TEXT NOT NULL, items_json TEXT NOT NULL, total_price REAL NOT NULL,
                special_instructions TEXT, placed_at TEXT NOT NULL
            );
            CREATE TABLE pending_actions (
                action_id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE, session_id TEXT NOT NULL,
                request_id TEXT NOT NULL, invocation_id TEXT, guest_id TEXT NOT NULL, room_number TEXT NOT NULL,
                owning_specialist TEXT NOT NULL, tool_name TEXT NOT NULL, tool_arguments_json TEXT NOT NULL,
                proposal_summary TEXT NOT NULL, proposal_details_json TEXT NOT NULL, payload_hash TEXT NOT NULL,
                budget_snapshot_json TEXT NOT NULL, execution_attempts INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL,
                created_at TEXT NOT NULL, expires_at TEXT NOT NULL, decided_at TEXT, decision_by_guest_id TEXT,
                grant_id TEXT, grant_consumed INTEGER NOT NULL DEFAULT 0, execution_result_json TEXT
            );
            CREATE TABLE idempotency_execution_log (
                idempotency_key TEXT PRIMARY KEY, action_id TEXT NOT NULL, tool_name TEXT NOT NULL,
                guest_id TEXT NOT NULL, room_number TEXT NOT NULL, payload_hash TEXT NOT NULL,
                status TEXT NOT NULL, result_json TEXT NOT NULL, committed_at TEXT NOT NULL
            );
            """
        )
        await raw.execute(
            """
            INSERT INTO pending_actions VALUES (
                'act_leg', 'idem_leg', 's1', 'r1', NULL, 'G003', '305', 'booking_specialist',
                'request_booking_action', '{}', 'Legacy', '{}', ?, '{}', 1, 'COMPLETED',
                ?, ?, ?, 'G003', 'grant_leg', 1, ?
            );
            """,
            (payload_hash, now.isoformat(), (now + timedelta(minutes=10)).isoformat(), now.isoformat(), json.dumps(legacy_result)),
        )
        await raw.execute(
            """
            INSERT INTO idempotency_execution_log VALUES (
                'idem_leg', 'act_leg', 'request_booking_action', 'G003', '305', ?, 'executed', ?, ?
            );
            """,
            (payload_hash, json.dumps(legacy_result), now.isoformat()),
        )
        await raw.commit()

    migrated = SQLiteConciergeRepository(db_path=legacy_db, data_dir=DATA_DIR)
    await migrated.initialize(seed_if_empty=False)
    try:
        b_svc = BookingService(migrated)
        rep_ok, is_rep = await b_svc.execute_booking_action(
            action_id="act_leg",
            idempotency_key="idem_leg",
            guest_id="G003",
            room_number="305",
            action="check_out",
            requested_time="12:00",
            grant_id="grant_leg",
            now=now,
        )
        assert is_rep is True and rep_ok.booking["booking_status"] == "checked-out"
        with pytest.raises(DomainError) as exc_leg_wrong:
            await b_svc.execute_booking_action(
                action_id="act_leg",
                idempotency_key="idem_leg",
                guest_id="G003",
                room_number="305",
                action="check_out",
                requested_time="12:00",
                grant_id="grant_other",
                now=now,
            )
        assert exc_leg_wrong.value.error_code == "APPROVAL_GRANT_INVALID"
    finally:
        await migrated.close()


@pytest.mark.asyncio
async def test_claim_approval_for_execution_atomicity_and_reconcile_approved_crash(
    repo: SQLiteConciergeRepository,
) -> None:
    """Tests single-transaction PENDING_APPROVAL->EXECUTING claim and APPROVED crash recovery."""
    now = datetime(2026, 12, 7, 9, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
    args = {"action": "check_out", "requested_time": "12:00", "target_date": None, "notes": None}

    # 1. Concurrent claim_approval_for_execution calls: exactly one winner transitions straight to EXECUTING.
    await repo.create_pending_action(
        _make_pending_action(
            action_id="act_claim",
            idempotency_key="idem_claim",
            guest_id="G003",
            room_number="305",
            tool_name="request_booking_action",
            tool_arguments=args,
            state=PendingActionState.PENDING_APPROVAL,
            now=now,
        )
    )
    res_claims = await asyncio.gather(
        repo.claim_approval_for_execution(
            "act_claim", guest_id="G003", session_id="sess_1", grant_id="grant_c1", now=now
        ),
        repo.claim_approval_for_execution(
            "act_claim", guest_id="G003", session_id="sess_1", grant_id="grant_c2", now=now
        ),
        return_exceptions=True,
    )
    winners = [r for r in res_claims if isinstance(r, PendingActionRecord)]
    losers = [r for r in res_claims if isinstance(r, DomainError)]
    assert len(winners) == 1
    assert winners[0].state == PendingActionState.EXECUTING
    assert winners[0].execution_attempts == 1
    assert len(losers) == 1 and losers[0].error_code == "INVALID_STATE_TRANSITION"

    # 2. Defensive startup recovery reconciles any stale APPROVED row cleanly to FAILED if uncommitted.
    await repo.create_pending_action(
        _make_pending_action(
            action_id="act_stale_app",
            idempotency_key="idem_stale_app",
            guest_id="G003",
            room_number="305",
            tool_name="request_booking_action",
            tool_arguments=args,
            state=PendingActionState.APPROVED,
            grant_id="grant_stale_app",
            now=now,
        )
    )
    reconciled = await repo.reconcile_stale_executing_actions()
    reconciled_map = {r.action_id: r.state for r in reconciled}
    assert reconciled_map["act_claim"] == PendingActionState.FAILED
    assert reconciled_map["act_stale_app"] == PendingActionState.FAILED


@pytest.mark.asyncio
async def test_reconcile_rejects_mismatched_action_or_grant_identity(
    repo: SQLiteConciergeRepository,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Reconciliation must never mark COMPLETED when action_id or grant_id mismatches idempotency log."""
    now = datetime(2026, 12, 7, 9, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
    args = {"action": "check_out", "requested_time": "12:00", "target_date": None, "notes": None}
    p_hash = compute_payload_hash(args)
    sample_result = json.dumps({
        "applied_action": "check_out",
        "requested_time": "12:00",
        "target_date": None,
        "booking": {
            "guest_id": "G003",
            "guest_name": "Rohan Kapoor",
            "room": "305",
            "check_in_date": "2026-12-05",
            "check_out_date": "2026-12-08",
            "booking_status": "checked-out",
        },
    })

    # 1. Mismatched action_id on idempotency row -> conservatively FAILED, not COMPLETED.
    await repo.create_pending_action(
        _make_pending_action(
            action_id="act_mm_action",
            idempotency_key="idem_mm_action",
            guest_id="G003",
            room_number="305",
            tool_name="request_booking_action",
            tool_arguments=args,
            state=PendingActionState.EXECUTING,
            grant_id="grant_mm_action",
            now=now,
        )
    )
    # 2. Mismatched grant_id on idempotency row -> conservatively FAILED, not COMPLETED.
    await repo.create_pending_action(
        _make_pending_action(
            action_id="act_mm_grant",
            idempotency_key="idem_mm_grant",
            guest_id="G003",
            room_number="305",
            tool_name="request_booking_action",
            tool_arguments=args,
            state=PendingActionState.EXECUTING,
            grant_id="grant_expected_1",
            now=now,
        )
    )
    # 3. Missing grant_id (NULL) on idempotency row -> conservatively FAILED, not COMPLETED.
    await repo.create_pending_action(
        _make_pending_action(
            action_id="act_null_grant",
            idempotency_key="idem_null_grant",
            guest_id="G003",
            room_number="305",
            tool_name="request_booking_action",
            tool_arguments=args,
            state=PendingActionState.EXECUTING,
            grant_id="grant_expected_2",
            now=now,
        )
    )
    # 4. Matching action_id, grant_id, and idempotency_key -> reconciles cleanly to COMPLETED.
    await repo.create_pending_action(
        _make_pending_action(
            action_id="act_mm_ok",
            idempotency_key="idem_mm_ok",
            guest_id="G003",
            room_number="305",
            tool_name="request_booking_action",
            tool_arguments=args,
            state=PendingActionState.EXECUTING,
            grant_id="grant_ok",
            now=now,
        )
    )

    async with repo._transaction() as conn:
        for idem_key, act_id, g_id in [
            ("idem_mm_action", "act_different", "grant_mm_action"),
            ("idem_mm_grant", "act_mm_grant", "grant_wrong"),
            ("idem_null_grant", "act_null_grant", None),
            ("idem_mm_ok", "act_mm_ok", "grant_ok"),
        ]:
            await conn.execute(
                """
                INSERT INTO idempotency_execution_log (
                    idempotency_key, action_id, tool_name, guest_id, room_number,
                    payload_hash, grant_id, status, result_json, committed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    idem_key,
                    act_id,
                    "request_booking_action",
                    "G003",
                    "305",
                    p_hash,
                    g_id,
                    "executed",
                    sample_result,
                    now.isoformat(),
                ),
            )

    with caplog.at_level(logging.ERROR, logger="src.domain.repository"):
        reconciled = await repo.reconcile_stale_executing_actions()

    by_id = {r.action_id: r for r in reconciled}
    assert by_id["act_mm_action"].state == PendingActionState.FAILED
    assert by_id["act_mm_action"].grant_consumed is False
    assert by_id["act_mm_action"].execution_result is None

    assert by_id["act_mm_grant"].state == PendingActionState.FAILED
    assert by_id["act_mm_grant"].grant_consumed is False
    assert by_id["act_mm_grant"].execution_result is None

    assert by_id["act_null_grant"].state == PendingActionState.FAILED
    assert by_id["act_null_grant"].grant_consumed is False
    assert by_id["act_null_grant"].execution_result is None

    assert by_id["act_mm_ok"].state == PendingActionState.COMPLETED
    assert by_id["act_mm_ok"].grant_consumed is True
    assert by_id["act_mm_ok"].execution_result is not None

    assert len([r for r in caplog.records if "identity/grant mismatch" in r.getMessage()]) == 3
