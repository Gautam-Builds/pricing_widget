from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from widget.cache import is_changed_today
from widget.outbox import OfflineOutbox


def test_outbox_persists_fifo_and_coalesces_unsent_price_edits(tmp_path: Path) -> None:
    db = tmp_path / "outbox.db"
    outbox = OfflineOutbox(db)

    e1 = outbox.enqueue_price_update(
        item_id=10,
        category_id=1,
        item_name="Copper Flat",
        price_paise=85000,
        expected_version=1,
        previous_price_paise=84550,
    )
    e2 = outbox.enqueue_price_update(
        item_id=10,
        category_id=1,
        item_name="Copper Flat",
        price_paise=85525,
        expected_version=1,
        previous_price_paise=84550,
    )
    assert e2.id == e1.id
    assert e2.mutation_id != e1.mutation_id
    assert e2.payload["price_paise"] == 85525

    # Persists across reopen
    reopened = OfflineOutbox(db)
    snap = reopened.snapshot()
    assert snap.pending_count == 1
    assert snap.pending_prices_by_item()[10].payload["price_paise"] == 85525


def test_outbox_chains_after_attempted_edit_and_blocks_on_conflict(tmp_path: Path) -> None:
    outbox = OfflineOutbox(tmp_path / "outbox.db")
    first = outbox.enqueue_price_update(
        item_id=10,
        category_id=1,
        item_name="Copper Flat",
        price_paise=85000,
        expected_version=1,
        previous_price_paise=84550,
    )
    outbox.mark_attempt(first.id)

    # Because first already has attempts == 1, second must chain instead of coalescing
    second = outbox.enqueue_price_update(
        item_id=10,
        category_id=1,
        item_name="Copper Flat",
        price_paise=85500,
        expected_version=1,
        previous_price_paise=84550,
    )
    unrelated = outbox.enqueue_price_update(
        item_id=20,
        category_id=2,
        item_name="CTS",
        price_paise=19000,
        expected_version=1,
        previous_price_paise=18000,
    )
    assert second.id != first.id
    assert second.chained_after_id == first.id

    # Mark first as 409 conflict -> second stays blocked, unrelated item still drains
    outbox.mark_conflict(
        first.id,
        code="version_conflict",
        message="Modified elsewhere",
        server_current={"id": 10, "current_price_paise": 86000, "version": 2},
    )
    nxt = outbox.next_drainable()
    assert nxt is not None and nxt.id == unrelated.id

    # Apply Mine rebases first onto version 2 and clears conflict
    rebased = outbox.resolve_apply_mine(first.id)
    assert rebased is not None
    assert rebased.status == "pending"
    assert rebased.payload["expected_version"] == 2
    assert rebased.mutation_id != first.mutation_id
    assert outbox.next_drainable() is not None
    assert outbox.next_drainable().id == first.id  # type: ignore[union-attr]

    # When first succeeds with version 3, second automatically bumps expected_version -> 3
    outbox.mark_succeeded(first.id, new_version=3)
    ready_second = outbox.next_drainable()
    assert ready_second is not None and ready_second.id == second.id
    assert ready_second.payload["expected_version"] == 3


def test_outbox_discard_detaches_chained_follower(tmp_path: Path) -> None:
    outbox = OfflineOutbox(tmp_path / "outbox.db")
    first = outbox.enqueue_price_update(
        item_id=10,
        category_id=1,
        item_name="Copper Flat",
        price_paise=85000,
        expected_version=1,
        previous_price_paise=84550,
    )
    outbox.mark_attempt(first.id)
    second = outbox.enqueue_price_update(
        item_id=10,
        category_id=1,
        item_name="Copper Flat",
        price_paise=85500,
        expected_version=1,
        previous_price_paise=84550,
    )
    outbox.discard(first.id)
    nxt = outbox.next_drainable()
    assert nxt is not None and nxt.id == second.id
    assert nxt.chained_after_id is None


def test_is_changed_today_compares_in_local_timezone() -> None:
    now_local = datetime.now(UTC).astimezone()
    yesterday_iso = (now_local - timedelta(days=1)).astimezone(UTC).isoformat(timespec="seconds")
    today_iso = now_local.astimezone(UTC).isoformat(timespec="seconds")

    assert is_changed_today(today_iso, now_local=now_local) is True
    assert is_changed_today(yesterday_iso, now_local=now_local) is False
    assert is_changed_today(None, now_local=now_local) is False
    assert is_changed_today("invalid", now_local=now_local) is False