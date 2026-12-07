"""Typed domain models, error envelopes, and deterministic hashing helpers."""

from __future__ import annotations

from datetime import date, datetime, time
from enum import StrEnum
import hashlib
import json
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

BookingStatus = Literal["booked", "checked-in", "checked-out"]
BookingActionType = Literal["check_in", "check_out"]
MealCategory = Literal["breakfast", "lunch", "dinner", "all_day"]


class PendingActionState(StrEnum):
    """Explicit lifecycle states for approval-gated actions."""

    PENDING_APPROVAL = "PENDING_APPROVAL"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXECUTING = "EXECUTING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"


TERMINAL_PENDING_STATES: frozenset[PendingActionState] = frozenset({
    PendingActionState.REJECTED,
    PendingActionState.COMPLETED,
    PendingActionState.FAILED,
    PendingActionState.EXPIRED,
    PendingActionState.CANCELLED,
})


class DomainError(Exception):
    """Structured domain or persistence error carrying an explicit error_code."""

    def __init__(self, error_code: str, message: str) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message

    def to_dict(self) -> dict[str, str]:
        return {
            "status": "error",
            "error_code": self.error_code,
            "message": self.message,
        }


def compute_payload_hash(payload: dict[str, Any]) -> str:
    """Computes a canonical SHA-256 digest over a JSON-serializable payload."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return f"sha256:{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


def _parse_hhmm(value: str) -> time:
    parts = value.split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid HH:MM time format: {value!r}")
    hour = int(parts[0])
    minute = int(parts[1])
    return time(hour=hour, minute=minute)


class BookingRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    guest_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    room: str = Field(min_length=1)
    check_in_date: date
    check_out_date: date
    status: BookingStatus
    requested_checkout_time: str | None = None
    requested_checkout_date: date | None = None
    updated_at: datetime | None = None

    @model_validator(mode="after")
    def _validate_stay_dates(self) -> BookingRecord:
        if self.check_in_date >= self.check_out_date:
            raise ValueError(
                f"check_in_date ({self.check_in_date}) must precede check_out_date ({self.check_out_date})"
            )
        return self

    def to_tool_booking_dict(self) -> dict[str, Any]:
        return {
            "guest_id": self.guest_id,
            "guest_name": self.name,
            "room": self.room,
            "check_in_date": self.check_in_date.isoformat(),
            "check_out_date": self.check_out_date.isoformat(),
            "booking_status": self.status,
        }


class BookingProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    guest_id: str
    room: str
    action: BookingActionType
    current_booking_status: BookingStatus
    target_booking_status: Literal["checked-in", "checked-out"]
    requested_time: str | None = None
    target_date: date | None = None
    notes: str | None = None
    summary: str
    payload_hash: str


class BookingExecutionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    applied_action: BookingActionType
    requested_time: str | None = None
    target_date: date | None = None
    booking: dict[str, Any]


class MenuItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    price: float = Field(gt=0)
    allergens: list[str] = Field(default_factory=list)
    stock: int = Field(ge=0)
    meal_categories: list[MealCategory] = Field(default_factory=lambda: ["all_day"])

    @property
    def available(self) -> bool:
        return self.stock > 0

    def to_tool_item_dict(self) -> dict[str, Any]:
        return {
            "item_id": self.item_id,
            "name": self.name,
            "price": round(self.price, 2),
            "allergens": list(self.allergens),
            "stock": self.stock,
            "available": self.available,
            "meal_categories": list(self.meal_categories),
        }


class MealWindow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    meal: str = Field(min_length=1)
    open_time: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    close_time: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")

    @model_validator(mode="after")
    def _validate_window(self) -> MealWindow:
        if _parse_hhmm(self.open_time) >= _parse_hhmm(self.close_time):
            raise ValueError(
                f"Meal {self.meal!r} open_time ({self.open_time}) must precede close_time ({self.close_time})"
            )
        return self

    def contains(self, target_time: time) -> bool:
        return _parse_hhmm(self.open_time) <= target_time < _parse_hhmm(self.close_time)


class KitchenHoursConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timezone: str = Field(min_length=1)
    meals: list[MealWindow] = Field(min_length=1)

    def meal_at(self, target_time: time) -> str | None:
        for window in self.meals:
            if window.contains(target_time):
                return window.meal
        return None

    def resolve_datetime(self, now: datetime | None = None) -> datetime:
        """Resolves current or injected datetime strictly into the configured IANA timezone."""
        tz = ZoneInfo(self.timezone)
        if now is None:
            return datetime.now(tz)
        if now.tzinfo is None:
            return now.replace(tzinfo=tz)
        return now.astimezone(tz)


class CheckTimeResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    check_time: str
    is_open_at_time: bool
    meal_at_time: str | None


class MenuAndStatusResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    evaluated_at: datetime
    is_open_now: bool
    current_meal: str | None
    check_time_result: CheckTimeResult | None = None
    kitchen_hours: list[MealWindow]
    items: list[dict[str, Any]]


class OrderLineInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_id_or_name: str = Field(
        min_length=1,
        max_length=80,
        description="Menu item ID (e.g. 'M001') or exact/unique item name (e.g. 'Veg Sandwich').",
    )
    quantity: int = Field(
        ge=1,
        le=20,
        description="Integer count of units to order (1 to 20).",
    )


class ResolvedOrderLine(BaseModel):
    model_config = ConfigDict(extra="forbid")

    item_id: str
    name: str
    quantity: int
    unit_price: float
    line_total: float
    allergens: list[str]


class OrderProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    guest_id: str
    room: str
    line_items: list[ResolvedOrderLine]
    total_price: float
    allergens_present: list[str]
    special_instructions: str | None = None
    summary: str
    payload_hash: str


class OrderExecutionResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: str
    guest_id: str
    room: str
    line_items: list[ResolvedOrderLine]
    total_price: float
    placed_at: datetime


class PendingActionRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_id: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    request_id: str = Field(min_length=1)
    invocation_id: str | None = None
    guest_id: str = Field(min_length=1)
    room_number: str = Field(min_length=1)
    owning_specialist: str = Field(min_length=1)
    tool_name: str = Field(min_length=1)
    tool_arguments: dict[str, Any]
    proposal_summary: str
    proposal_details: dict[str, Any]
    payload_hash: str
    budget_snapshot: dict[str, int] = Field(default_factory=dict)
    execution_attempts: int = 0
    state: PendingActionState = PendingActionState.PENDING_APPROVAL
    created_at: datetime
    expires_at: datetime
    decided_at: datetime | None = None
    decision_by_guest_id: str | None = None
    grant_id: str | None = None
    grant_consumed: bool = False
    execution_result: dict[str, Any] | None = None


class IdempotencyRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idempotency_key: str
    action_id: str
    tool_name: str
    guest_id: str
    room_number: str
    payload_hash: str
    status: str
    result: dict[str, Any]
    committed_at: datetime
