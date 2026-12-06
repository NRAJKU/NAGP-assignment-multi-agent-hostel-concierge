"""Booking domain service (read + non-mutating validation + atomic idempotent execution)."""

from __future__ import annotations

from datetime import date, datetime

from src.domain.models import (
    BookingActionType,
    BookingExecutionResult,
    BookingProposal,
    BookingRecord,
    compute_payload_hash,
)
from src.domain.repository import SQLiteConciergeRepository, _validate_booking_transition


class BookingService:
    """Pure domain operations for Sunrise Hostel guest bookings."""

    def __init__(self, repository: SQLiteConciergeRepository) -> None:
        self._repo = repository

    async def get_my_booking(self, *, guest_id: str, room_number: str) -> BookingRecord:
        return await self._repo.get_booking_for_trusted_guest(
            guest_id=guest_id,
            room_number=room_number,
        )

    async def validate_booking_action(
        self,
        *,
        guest_id: str,
        room_number: str,
        action: BookingActionType,
        requested_time: str | None = None,
        target_date: date | None = None,
        notes: str | None = None,
    ) -> BookingProposal:
        """Validates booking state transition without mutating SQLite or JSON."""
        booking = await self._repo.get_booking_for_trusted_guest(
            guest_id=guest_id,
            room_number=room_number,
        )
        target_status = _validate_booking_transition(
            booking=booking,
            action=action,
            target_date=target_date,
        )
        canonical_args = {
            "action": action,
            "requested_time": requested_time,
            "target_date": target_date.isoformat() if target_date else None,
            "notes": notes,
        }
        payload_hash = compute_payload_hash(canonical_args)

        when_desc = ""
        if target_date is not None:
            when_desc += f" on {target_date.isoformat()}"
        if requested_time is not None:
            when_desc += f" at {requested_time}"
        action_label = "Check-in" if action == "check_in" else "Checkout"
        summary = (
            f"{action_label} for {booking.name} (Room {booking.room}){when_desc}: "
            f"{booking.status} -> {target_status}."
        )
        return BookingProposal(
            guest_id=guest_id,
            room=room_number,
            action=action,
            current_booking_status=booking.status,
            target_booking_status="checked-in" if target_status == "checked-in" else "checked-out",
            requested_time=requested_time,
            target_date=target_date,
            notes=notes,
            summary=summary,
            payload_hash=payload_hash,
        )

    async def execute_booking_action(
        self,
        *,
        action_id: str,
        idempotency_key: str,
        guest_id: str,
        room_number: str,
        action: BookingActionType,
        requested_time: str | None = None,
        target_date: date | None = None,
        notes: str | None = None,
        grant_id: str | None = None,
        now: datetime | None = None,
        inject_failure_before_commit: bool = False,
    ) -> tuple[BookingExecutionResult, bool]:
        canonical_args = {
            "action": action,
            "requested_time": requested_time,
            "target_date": target_date.isoformat() if target_date else None,
            "notes": notes,
        }
        payload_hash = compute_payload_hash(canonical_args)
        return await self._repo.execute_booking_mutation_atomically(
            action_id=action_id,
            idempotency_key=idempotency_key,
            guest_id=guest_id,
            room_number=room_number,
            action=action,
            requested_time=requested_time,
            target_date=target_date,
            payload_hash=payload_hash,
            grant_id=grant_id,
            now=now,
            inject_failure_before_commit=inject_failure_before_commit,
        )
