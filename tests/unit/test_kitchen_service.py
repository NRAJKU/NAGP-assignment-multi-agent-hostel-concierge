"""Deterministic unit tests for KitchenService hours, menu filtering, order validation, and execution."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest
import pytest_asyncio

from src.domain.kitchen_service import KitchenService
from src.domain.models import (
    DomainError,
    OrderLineInput,
    PendingActionRecord,
    PendingActionState,
    compute_payload_hash,
)
from src.domain.repository import SQLiteConciergeRepository

DATA_DIR = Path(__file__).resolve().parents[2] / "data"


@pytest_asyncio.fixture
async def kitchen_env(tmp_path: Path):
    repo = SQLiteConciergeRepository(db_path=tmp_path / "kitchen.db", data_dir=DATA_DIR)
    await repo.initialize()
    svc = KitchenService(repo)
    try:
        yield repo, svc
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_menu_and_kitchen_hours_open_closed_and_r5_breakfast_check(kitchen_env) -> None:
    _repo, svc = kitchen_env
    ist = ZoneInfo("Asia/Kolkata")

    # Default clock (now=None) strictly resolves to configured Asia/Kolkata timezone (no OS fallback).
    default_clock_res = await svc.get_menu_and_status()
    assert default_clock_res.evaluated_at.tzinfo == ist

    # UTC timestamp (03:00 UTC == 08:30 IST) converts deterministically to Asia/Kolkata breakfast window.
    utc_breakfast = await svc.get_menu_and_status(now=datetime(2026, 12, 7, 3, 0, tzinfo=UTC))
    assert utc_breakfast.evaluated_at.tzinfo == ist
    assert utc_breakfast.evaluated_at.hour == 8 and utc_breakfast.evaluated_at.minute == 30
    assert utc_breakfast.is_open_now is True
    assert utc_breakfast.current_meal == "breakfast"

    # UTC timestamp (17:00 UTC == 22:30 IST) converts to exact closing boundary -> closed.
    utc_closed = await svc.get_menu_and_status(now=datetime(2026, 12, 7, 17, 0, tzinfo=UTC))
    assert utc_closed.evaluated_at.hour == 22 and utc_closed.evaluated_at.minute == 30
    assert utc_closed.is_open_now is False

    # Open during breakfast (08:30 IST)
    open_res = await svc.get_menu_and_status(now=datetime(2026, 12, 7, 8, 30, tzinfo=ist))
    assert open_res.is_open_now is True
    assert open_res.current_meal == "breakfast"
    assert len(open_res.items) == 7

    # Closed between breakfast & lunch (11:00 IST), plus R5 check_time="07:00" & meal_category="breakfast"
    r5_res = await svc.get_menu_and_status(
        meal_category="breakfast",
        check_time="07:00",
        now=datetime(2026, 12, 7, 11, 0, tzinfo=ist),
    )
    assert r5_res.is_open_now is False
    assert r5_res.current_meal is None
    assert r5_res.check_time_result is not None
    assert r5_res.check_time_result.is_open_at_time is True
    assert r5_res.check_time_result.meal_at_time == "breakfast"
    item_names = {it["name"] for it in r5_res.items}
    assert {"Veg Sandwich", "Coffee", "Peanut Butter Toast", "Masala Omelette", "Masala Chai"}.issubset(item_names)
    assert "Vegetable Biryani" not in item_names

    # Substring query filter + empty match
    coffee_res = await svc.get_menu_and_status(query="coffee", now=datetime(2026, 12, 7, 8, 30, tzinfo=ist))
    assert [it["name"] for it in coffee_res.items] == ["Coffee"]
    empty_res = await svc.get_menu_and_status(query="nonexistent", now=datetime(2026, 12, 7, 8, 30, tzinfo=ist))
    assert empty_res.items == []


def test_invalid_timezone_raises_explicitly_without_os_fallback() -> None:
    from src.domain.models import KitchenHoursConfig, MealWindow

    cfg = KitchenHoursConfig(
        timezone="Invalid/Nonexistent_Zone",
        meals=[MealWindow(meal="breakfast", open_time="07:00", close_time="10:30")],
    )
    with pytest.raises(ZoneInfoNotFoundError):
        cfg.resolve_datetime()


@pytest.mark.asyncio
async def test_kitchen_order_validation_errors_and_non_mutation(kitchen_env) -> None:
    repo, svc = kitchen_env
    ist = ZoneInfo("Asia/Kolkata")
    open_now = datetime(2026, 12, 7, 8, 30, tzinfo=ist)
    closed_now = datetime(2026, 12, 7, 23, 30, tzinfo=ist)

    # Kitchen closed
    with pytest.raises(DomainError) as exc_closed:
        await svc.validate_kitchen_order(
            guest_id="G003",
            room_number="305",
            items=[OrderLineInput(item_id_or_name="Coffee", quantity=1)],
            now=closed_now,
        )
    assert exc_closed.value.error_code == "KITCHEN_CLOSED"

    # Out of stock (Masala Omelette stock == 0)
    with pytest.raises(DomainError) as exc_oos:
        await svc.validate_kitchen_order(
            guest_id="G003",
            room_number="305",
            items=[OrderLineInput(item_id_or_name="Masala Omelette", quantity=1)],
            now=open_now,
        )
    assert exc_oos.value.error_code == "OUT_OF_STOCK"

    # Duplicate line aggregation exceeds stock (Coffee stock == 15; 10 + 6 = 16)
    with pytest.raises(DomainError) as exc_insuff:
        await svc.validate_kitchen_order(
            guest_id="G003",
            room_number="305",
            items=[
                OrderLineInput(item_id_or_name="Coffee", quantity=10),
                OrderLineInput(item_id_or_name="Coffee", quantity=6),
            ],
            now=open_now,
        )
    assert exc_insuff.value.error_code == "INSUFFICIENT_STOCK"

    # Unknown item
    with pytest.raises(DomainError) as exc_missing:
        await svc.validate_kitchen_order(
            guest_id="G003",
            room_number="305",
            items=[OrderLineInput(item_id_or_name="Pizza", quantity=1)],
            now=open_now,
        )
    assert exc_missing.value.error_code == "ITEM_NOT_FOUND"

    # Guest not checked in (G001 checked-out, G002 booked)
    with pytest.raises(DomainError) as exc_guest:
        await svc.validate_kitchen_order(
            guest_id="G001",
            room_number="102",
            items=[OrderLineInput(item_id_or_name="Coffee", quantity=1)],
            now=open_now,
        )
    assert exc_guest.value.error_code == "GUEST_NOT_CHECKED_IN"

    # Valid R3 validation does NOT decrement stock
    proposal = await svc.validate_kitchen_order(
        guest_id="G003",
        room_number="305",
        items=[
            OrderLineInput(item_id_or_name="Veg Sandwich", quantity=1),
            OrderLineInput(item_id_or_name="Coffee", quantity=1),
        ],
        now=open_now,
    )
    assert proposal.total_price == 9.50
    assert proposal.room == "305"
    assert sorted(proposal.allergens_present) == ["dairy", "gluten"]
    items_map = {it.name: it.stock for it in await repo.list_menu_items()}
    assert items_map["Veg Sandwich"] == 8
    assert items_map["Coffee"] == 15


@pytest.mark.asyncio
async def test_r3_kitchen_order_execution_and_post_validate_stock_depletion(kitchen_env) -> None:
    repo, svc = kitchen_env
    open_now = datetime(2026, 12, 7, 8, 30, tzinfo=ZoneInfo("Asia/Kolkata"))

    # Create two pending orders for Veg Sandwich (stock 8): first takes 6, second tries 5 -> fails cleanly!
    args1 = {"items": [{"item_id_or_name": "Veg Sandwich", "quantity": 6}, {"item_id_or_name": "Coffee", "quantity": 1}], "special_instructions": None}
    args2 = {"items": [{"item_id_or_name": "Veg Sandwich", "quantity": 5}], "special_instructions": None}

    await repo.create_pending_action(
        PendingActionRecord(
            action_id="act_k1",
            idempotency_key="idem_k1",
            session_id="s1",
            request_id="r1",
            guest_id="G003",
            room_number="305",
            owning_specialist="kitchen_specialist",
            tool_name="place_kitchen_order",
            tool_arguments=args1,
            proposal_summary="Order 1",
            proposal_details={},
            payload_hash=compute_payload_hash(args1),
            state=PendingActionState.APPROVED,
            grant_id="grant_k1",
            created_at=open_now,
            expires_at=open_now + timedelta(minutes=15),
        )
    )
    await repo.create_pending_action(
        PendingActionRecord(
            action_id="act_k2",
            idempotency_key="idem_k2",
            session_id="s2",
            request_id="r2",
            guest_id="G003",
            room_number="305",
            owning_specialist="kitchen_specialist",
            tool_name="place_kitchen_order",
            tool_arguments=args2,
            proposal_summary="Order 2",
            proposal_details={},
            payload_hash=compute_payload_hash(args2),
            state=PendingActionState.APPROVED,
            grant_id="grant_k2",
            created_at=open_now,
            expires_at=open_now + timedelta(minutes=15),
        )
    )

    res1, replay1 = await svc.execute_kitchen_order(
        action_id="act_k1",
        idempotency_key="idem_k1",
        guest_id="G003",
        room_number="305",
        items=[
            OrderLineInput(item_id_or_name="Veg Sandwich", quantity=6),
            OrderLineInput(item_id_or_name="Coffee", quantity=1),
        ],
        grant_id="grant_k1",
        now=open_now,
    )
    assert replay1 is False
    assert res1.total_price == 42.00

    # Second order only sees 2 Veg Sandwiches remaining -> fails with INSUFFICIENT_STOCK.
    with pytest.raises(DomainError) as exc_dep:
        await svc.execute_kitchen_order(
            action_id="act_k2",
            idempotency_key="idem_k2",
            guest_id="G003",
            room_number="305",
            items=[OrderLineInput(item_id_or_name="Veg Sandwich", quantity=5)],
            grant_id="grant_k2",
            now=open_now,
        )
    assert exc_dep.value.error_code == "INSUFFICIENT_STOCK"

    items_map = {it.name: it.stock for it in await repo.list_menu_items()}
    assert items_map["Veg Sandwich"] == 2
    assert items_map["Coffee"] == 14
