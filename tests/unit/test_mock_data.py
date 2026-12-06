"""Deterministic validation of plain JSON mock fixtures (DATA-001 through DATA-005)."""

from __future__ import annotations

import json
from pathlib import Path

from src.domain.models import BookingRecord, KitchenHoursConfig, MenuItem

DATA_DIR = Path(__file__).resolve().parents[2] / "data"


def test_guests_bookings_json_conforms_to_data_requirements() -> None:
    raw = json.loads((DATA_DIR / "guests_bookings.json").read_text(encoding="utf-8"))
    assert isinstance(raw, list)
    assert 4 <= len(raw) <= 6

    records = [BookingRecord.model_validate(item) for item in raw]
    statuses = {r.status for r in records}
    assert "checked-out" in statuses
    assert "booked" in statuses

    ref_guest = next((r for r in records if r.room == "305"), None)
    assert ref_guest is not None
    assert ref_guest.status == "checked-in"
    # Room 204 is optional per DATA-002; no mandatory assertion for room 204.


def test_menu_json_conforms_to_data_requirements() -> None:
    raw = json.loads((DATA_DIR / "menu.json").read_text(encoding="utf-8"))
    assert isinstance(raw, list)
    assert 6 <= len(raw) <= 8

    items = [MenuItem.model_validate(item) for item in raw]
    assert any(it.stock == 0 for it in items)
    assert any("peanuts" in [a.lower() for a in it.allergens] for it in items)

    names = {it.name.lower(): it for it in items}
    assert "veg sandwich" in names and names["veg sandwich"].stock > 0
    assert "coffee" in names and names["coffee"].stock > 0
    assert any("breakfast" in it.meal_categories and it.stock > 0 for it in items)


def test_kitchen_hours_json_conforms_to_data_requirements() -> None:
    raw = json.loads((DATA_DIR / "kitchen_hours.json").read_text(encoding="utf-8"))
    cfg = KitchenHoursConfig.model_validate(raw)
    meal_names = {m.meal for m in cfg.meals}
    assert {"breakfast", "lunch", "dinner"}.issubset(meal_names)
