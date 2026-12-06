"""Deterministic unit tests for BookingService read, validation, and execution."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio

from src.domain.booking_service import BookingService
from src.domain.models import (
    DomainError,
    PendingActionRecord,
    PendingActionState,
    compute_payload_hash,
)
from src.domain.repository import SQLiteConciergeRepository

DATA_DIR = Path(__file__).resolve().parents[2] / "data"


@pytest_asyncio.fixture
async def booking_env(tmp_path: Path):
    repo = SQLiteConciergeRepository(db_path=tmp_path / "booking.db", data_dir=DATA_DIR)
    await repo.initialize()
    svc = BookingService(repo)
    try:
        yield repo, svc
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_get_my_booking_and_not_found(booking_env) -> None:
    _repo, svc = booking_env
    booking = await svc.get_my_booking(guest_id="G003", room_number="305")
    assert booking.room == "305"
    assert booking.status == "checked-in"
    assert booking.check_out_date == date(2026, 12, 8)

    with pytest.raises(DomainError) as exc:
        await svc.get_my_booking(guest_id="G003", room_number="204")
    assert exc.value.error_code == "BOOKING_NOT_FOUND"


@pytest.mark.asyncio
async def test_booking_validation_rules_and_non_mutation(booking_env) -> None:
    _repo, svc = booking_env

    # Valid check-in for booked guest G002 (room 201)
    prop_in = await svc.validate_booking_action(guest_id="G002", room_number="201", action="check_in")
    assert prop_in.target_booking_status == "checked-in"
    assert (await svc.get_my_booking(guest_id="G002", room_number="201")).status == "booked"

    # Valid R2 checkout for checked-in guest G003 (room 305)
    prop_out = await svc.validate_booking_action(
        guest_id="G003",
        room_number="305",
        action="check_out",
        requested_time="07:00",
        target_date=date(2026, 12, 8),
    )
    assert prop_out.target_booking_status == "checked-out"
    assert (await svc.get_my_booking(guest_id="G003", room_number="305")).status == "checked-in"

    # Invalid transitions
    with pytest.raises(DomainError) as exc_before:
        await svc.validate_booking_action(guest_id="G002", room_number="201", action="check_out")
    assert exc_before.value.error_code == "CHECKOUT_BEFORE_CHECKIN"

    with pytest.raises(DomainError) as exc_already_in:
        await svc.validate_booking_action(guest_id="G003", room_number="305", action="check_in")
    assert exc_already_in.value.error_code == "ALREADY_CHECKED_IN"

    with pytest.raises(DomainError) as exc_already_out:
        await svc.validate_booking_action(guest_id="G001", room_number="102", action="check_out")
    assert exc_already_out.value.error_code == "ALREADY_CHECKED_OUT"

    with pytest.raises(DomainError) as exc_bad_date:
        await svc.validate_booking_action(
            guest_id="G003",
            room_number="305",
            action="check_out",
            target_date=date(2026, 12, 1),
        )
    assert exc_bad_date.value.error_code == "INVALID_BOOKING_ACTION"


@pytest.mark.asyncio
async def test_r2_simulated_checkout_executes_once_and_replays_idempotently(booking_env) -> None:
    repo, svc = booking_env
    now = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
    args = {"action": "check_out", "requested_time": "07:00", "target_date": "2026-12-08", "notes": None}
    pa = PendingActionRecord(
        action_id="act_r2",
        idempotency_key="idem_r2",
        session_id="sess_305",
        request_id="req_r2",
        guest_id="G003",
        room_number="305",
        owning_specialist="booking_specialist",
        tool_name="request_booking_action",
        tool_arguments=args,
        proposal_summary="Checkout room 305",
        proposal_details={},
        payload_hash=compute_payload_hash(args),
        state=PendingActionState.APPROVED,
        grant_id="grant_r2",
        created_at=now,
        expires_at=now + timedelta(minutes=15),
    )
    await repo.create_pending_action(pa)

    result, replay = await svc.execute_booking_action(
        action_id="act_r2",
        idempotency_key="idem_r2",
        guest_id="G003",
        room_number="305",
        action="check_out",
        requested_time="07:00",
        target_date=date(2026, 12, 8),
        grant_id="grant_r2",
        now=now,
    )
    assert replay is False
    assert result.booking["booking_status"] == "checked-out"
    assert result.requested_time == "07:00"

    updated = await svc.get_my_booking(guest_id="G003", room_number="305")
    assert updated.status == "checked-out"
    assert updated.requested_checkout_time == "07:00"

    # Second call with same idempotency_key replays stored result without error or re-mutation.
    result2, replay2 = await svc.execute_booking_action(
        action_id="act_r2",
        idempotency_key="idem_r2",
        guest_id="G003",
        room_number="305",
        action="check_out",
        requested_time="07:00",
        target_date=date(2026, 12, 8),
        grant_id="grant_r2",
        now=now,
    )
    assert replay2 is True
    assert result2 == result
