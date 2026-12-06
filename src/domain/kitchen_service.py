"""Kitchen domain service (menu/hours read + order validation + atomic idempotent execution)."""

from __future__ import annotations

from datetime import datetime, time

from src.domain.models import (
    CheckTimeResult,
    DomainError,
    MealCategory,
    MenuAndStatusResult,
    MenuItem,
    OrderExecutionResult,
    OrderLineInput,
    OrderProposal,
    ResolvedOrderLine,
    compute_payload_hash,
)
from src.domain.repository import SQLiteConciergeRepository


def _parse_hhmm(value: str) -> time:
    parts = value.split(":")
    if len(parts) != 2:
        raise DomainError("INVALID_TIME_FORMAT", f"Expected HH:MM time, got {value!r}.")
    return time(hour=int(parts[0]), minute=int(parts[1]))


class KitchenService:
    """Pure domain operations for Sunrise Hostel kitchen status, menu, and orders."""

    def __init__(self, repository: SQLiteConciergeRepository) -> None:
        self._repo = repository

    def _evaluate_now(self, now: datetime | None) -> datetime:
        hours = self._repo.get_kitchen_hours()
        return hours.resolve_datetime(now)

    async def get_menu_and_status(
        self,
        *,
        query: str | None = None,
        meal_category: MealCategory | None = None,
        check_time: str | None = None,
        now: datetime | None = None,
    ) -> MenuAndStatusResult:
        hours = self._repo.get_kitchen_hours()
        eval_dt = self._evaluate_now(now)
        current_meal = hours.meal_at(eval_dt.time())

        check_result: CheckTimeResult | None = None
        if check_time is not None:
            target_t = _parse_hhmm(check_time)
            meal_at_t = hours.meal_at(target_t)
            check_result = CheckTimeResult(
                check_time=check_time,
                is_open_at_time=meal_at_t is not None,
                meal_at_time=meal_at_t,
            )

        items = await self._repo.list_menu_items()
        if meal_category is not None:
            items = [
                it
                for it in items
                if meal_category in it.meal_categories or "all_day" in it.meal_categories
            ]
        if query is not None and query.strip():
            needle = query.strip().lower()
            items = [it for it in items if needle in it.name.lower()]

        return MenuAndStatusResult(
            evaluated_at=eval_dt,
            is_open_now=current_meal is not None,
            current_meal=current_meal,
            check_time_result=check_result,
            kitchen_hours=hours.meals,
            items=[it.to_tool_item_dict() for it in items],
        )

    @staticmethod
    def _resolve_menu_item(token: str, menu_items: list[MenuItem]) -> MenuItem:
        normalized = token.strip().lower()
        exact_id = [it for it in menu_items if it.item_id.lower() == normalized]
        if len(exact_id) == 1:
            return exact_id[0]

        exact_name = [it for it in menu_items if it.name.lower() == normalized]
        if len(exact_name) == 1:
            return exact_name[0]

        partial = [it for it in menu_items if normalized in it.name.lower()]
        if len(partial) == 1:
            return partial[0]
        if len(partial) > 1:
            names = ", ".join(it.name for it in partial)
            raise DomainError(
                "AMBIGUOUS_ITEM",
                f"Item {token!r} matched multiple menu items ({names}). Please specify the exact item.",
            )
        raise DomainError("ITEM_NOT_FOUND", f"Menu item {token!r} was not found on the Sunrise Hostel menu.")

    async def resolve_and_validate_lines(
        self,
        *,
        guest_id: str,
        room_number: str,
        items: list[OrderLineInput],
        now: datetime | None = None,
    ) -> list[ResolvedOrderLine]:
        if not items:
            raise DomainError("EMPTY_ORDER", "At least one menu item is required to place an order.")

        booking = await self._repo.get_booking_for_trusted_guest(
            guest_id=guest_id,
            room_number=room_number,
        )
        if booking.status != "checked-in":
            raise DomainError(
                "GUEST_NOT_CHECKED_IN",
                f"Room orders are only available for checked-in guests (current status: {booking.status}).",
            )

        eval_dt = self._evaluate_now(now)
        hours = self._repo.get_kitchen_hours()
        if hours.meal_at(eval_dt.time()) is None:
            windows = ", ".join(f"{m.meal} {m.open_time}-{m.close_time}" for m in hours.meals)
            raise DomainError(
                "KITCHEN_CLOSED",
                f"The kitchen is currently closed. Meal hours: {windows}.",
            )

        menu_items = await self._repo.list_menu_items()
        aggregated: dict[str, tuple[MenuItem, int]] = {}
        for line in items:
            resolved_item = self._resolve_menu_item(line.item_id_or_name, menu_items)
            prev_qty = aggregated[resolved_item.item_id][1] if resolved_item.item_id in aggregated else 0
            aggregated[resolved_item.item_id] = (resolved_item, prev_qty + line.quantity)

        resolved_lines: list[ResolvedOrderLine] = []
        for menu_item, total_qty in aggregated.values():
            if menu_item.stock == 0:
                raise DomainError("OUT_OF_STOCK", f"{menu_item.name} is currently out of stock.")
            if total_qty > menu_item.stock:
                raise DomainError(
                    "INSUFFICIENT_STOCK",
                    f"Only {menu_item.stock} unit(s) of {menu_item.name} remain in stock (requested {total_qty}).",
                )
            line_total = round(menu_item.price * total_qty, 2)
            resolved_lines.append(
                ResolvedOrderLine(
                    item_id=menu_item.item_id,
                    name=menu_item.name,
                    quantity=total_qty,
                    unit_price=round(menu_item.price, 2),
                    line_total=line_total,
                    allergens=list(menu_item.allergens),
                )
            )
        return resolved_lines

    async def validate_kitchen_order(
        self,
        *,
        guest_id: str,
        room_number: str,
        items: list[OrderLineInput],
        special_instructions: str | None = None,
        now: datetime | None = None,
    ) -> OrderProposal:
        """Validates guest status, kitchen hours, items, and stock without decrementing stock."""
        resolved_lines = await self.resolve_and_validate_lines(
            guest_id=guest_id,
            room_number=room_number,
            items=items,
            now=now,
        )
        total_price = round(sum(ln.line_total for ln in resolved_lines), 2)
        allergens = sorted({a for ln in resolved_lines for a in ln.allergens})
        canonical_args = {
            "items": [
                {"item_id_or_name": line.item_id_or_name, "quantity": line.quantity}
                for line in items
            ],
            "special_instructions": special_instructions,
        }
        payload_hash = compute_payload_hash(canonical_args)

        items_desc = ", ".join(f"{ln.quantity}x {ln.name} (${ln.line_total:.2f})" for ln in resolved_lines)
        allergen_note = f" Allergens: {', '.join(allergens)}." if allergens else ""
        summary = f"Order for Room {room_number}: {items_desc}. Total: ${total_price:.2f}.{allergen_note}"

        return OrderProposal(
            guest_id=guest_id,
            room=room_number,
            line_items=resolved_lines,
            total_price=total_price,
            allergens_present=allergens,
            special_instructions=special_instructions,
            summary=summary,
            payload_hash=payload_hash,
        )

    async def execute_kitchen_order(
        self,
        *,
        action_id: str,
        idempotency_key: str,
        guest_id: str,
        room_number: str,
        items: list[OrderLineInput],
        special_instructions: str | None = None,
        grant_id: str | None = None,
        now: datetime | None = None,
        inject_failure_before_commit: bool = False,
    ) -> tuple[OrderExecutionResult, bool]:
        eval_dt = self._evaluate_now(now)
        menu_items = await self._repo.list_menu_items()
        aggregated: dict[str, tuple[MenuItem, int]] = {}
        for line in items:
            resolved_item = self._resolve_menu_item(line.item_id_or_name, menu_items)
            prev_qty = aggregated[resolved_item.item_id][1] if resolved_item.item_id in aggregated else 0
            aggregated[resolved_item.item_id] = (resolved_item, prev_qty + line.quantity)

        resolved_lines = [
            ResolvedOrderLine(
                item_id=m.item_id,
                name=m.name,
                quantity=qty,
                unit_price=round(m.price, 2),
                line_total=round(m.price * qty, 2),
                allergens=list(m.allergens),
            )
            for m, qty in aggregated.values()
        ]
        canonical_args = {
            "items": [
                {"item_id_or_name": line.item_id_or_name, "quantity": line.quantity}
                for line in items
            ],
            "special_instructions": special_instructions,
        }
        payload_hash = compute_payload_hash(canonical_args)

        return await self._repo.execute_kitchen_order_atomically(
            action_id=action_id,
            idempotency_key=idempotency_key,
            guest_id=guest_id,
            room_number=room_number,
            resolved_lines=resolved_lines,
            special_instructions=special_instructions,
            payload_hash=payload_hash,
            grant_id=grant_id,
            now=eval_dt,
            inject_failure_before_commit=inject_failure_before_commit,
        )
