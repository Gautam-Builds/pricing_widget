from __future__ import annotations

from pathlib import Path

from widget.cache import (
    LocalPriceCache,
    format_local_timestamp,
    format_plain_decimal,
)


def _sample_snapshot() -> dict[str, object]:
    return {
        "revision": 3,
        "last_price_update": "2026-12-19T05:30:00+00:00",
        "categories": [
            {
                "id": 1,
                "name": "Type 2",
                "sort_order": 0,
                "version": 1,
                "updated_at": "2026-12-19T05:00:00+00:00",
                "items": [
                    {
                        "id": 10,
                        "category_id": 1,
                        "name": "Copper Flat",
                        "current_price_paise": 84550,
                        "previous_price_paise": None,
                        "sort_order": 1,
                        "version": 1,
                        "price_updated_at": "2026-12-19T05:30:00+00:00",
                        "updated_at": "2026-12-19T05:30:00+00:00",
                        "updated_by": 1,
                    },
                    {
                        "id": 11,
                        "category_id": 1,
                        "name": "CTS",
                        "current_price_paise": 12000,
                        "previous_price_paise": None,
                        "sort_order": 0,
                        "version": 1,
                        "price_updated_at": "2026-12-19T05:30:00+00:00",
                        "updated_at": "2026-12-19T05:30:00+00:00",
                        "updated_by": 1,
                    },
                ],
            }
        ],
    }


def test_replace_snapshot_orders_rows_and_formats_two_decimals(tmp_path: Path) -> None:
    cache = LocalPriceCache(tmp_path / "cache.db")
    catalog = cache.replace_snapshot(_sample_snapshot(), last_synced_at="2026-12-19T06:00:00+00:00")

    assert catalog.revision == 3
    assert len(catalog.categories) == 1
    items = catalog.categories[0].items
    assert [i.name for i in items] == ["CTS", "Copper Flat"]
    assert items[0].current_price_formatted == "₹120.00"
    assert items[1].current_price_formatted == "₹845.50"
    assert format_plain_decimal(items[1].current_price_paise) == "845.50"


def test_apply_events_handles_crud_price_updates_and_duplicate_skip(tmp_path: Path) -> None:
    cache = LocalPriceCache(tmp_path / "cache.db")
    cache.replace_snapshot(_sample_snapshot())

    events = [
        # Older/duplicate revision ignored
        {"revision": 3, "event_type": "item_deleted", "payload": {"id": 10}},
        {
            "revision": 4,
            "event_type": "price_updated",
            "payload": {
                "id": 10,
                "category_id": 1,
                "name": "Copper Flat",
                "current_price_paise": 85025,
                "previous_price_paise": None,
                "sort_order": 1,
                "version": 2,
                "price_updated_at": "2026-12-19T06:10:00+00:00",
                "updated_at": "2026-12-19T06:10:00+00:00",
                "updated_by": 1,
            },
        },
        {
            "revision": 5,
            "event_type": "category_created",
            "payload": {
                "id": 2,
                "name": "Type 3",
                "sort_order": 1,
                "version": 1,
                "updated_at": "2026-12-19T06:12:00+00:00",
            },
        },
        {
            "revision": 6,
            "event_type": "item_created",
            "payload": {
                "id": 20,
                "category_id": 2,
                "name": "CTS",
                "current_price_paise": 18000,
                "previous_price_paise": None,
                "sort_order": 0,
                "version": 1,
                "price_updated_at": "2026-12-19T06:12:00+00:00",
                "updated_at": "2026-12-19T06:12:00+00:00",
                "updated_by": 1,
            },
        },
        {"revision": 7, "event_type": "category_deleted", "payload": {"id": 1}},
    ]
    assert cache.apply_events(events) is True

    catalog = cache.load_catalog()
    assert catalog.revision == 7
    assert [c.name for c in catalog.categories] == ["Type 3"]
    assert catalog.categories[0].items[0].current_price_formatted == "₹180.00"


def test_apply_events_rolls_back_on_gap_or_incomplete_payload(tmp_path: Path) -> None:
    cache = LocalPriceCache(tmp_path / "cache.db")
    cache.replace_snapshot(_sample_snapshot())

    # Gap (revision 5 when local is 3)
    assert (
        cache.apply_events(
            [{"revision": 5, "event_type": "item_deleted", "payload": {"id": 10}}]
        )
        is False
    )
    assert cache.current_revision() == 3

    # Incomplete payload (missing updated_at / price_updated_at)
    assert (
        cache.apply_events(
            [
                {
                    "revision": 4,
                    "event_type": "category_created",
                    "payload": {"id": 9, "name": "Seeded", "sort_order": 0},
                }
            ]
        )
        is False
    )
    assert cache.current_revision() == 3


def test_clear_and_timestamp_formatting(tmp_path: Path) -> None:
    cache = LocalPriceCache(tmp_path / "cache.db")
    cache.replace_snapshot(_sample_snapshot())
    cache.clear()
    after = cache.load_catalog()
    assert after.revision == 0
    assert after.categories == []

    assert format_local_timestamp(None) == "—"
    assert format_local_timestamp("not-a-date") == "—"
    assert ":" in format_local_timestamp("2026-12-19T06:45:00+00:00")