from __future__ import annotations

from pathlib import Path

from argon2 import PasswordHasher

from backend.app.database import read_connection
from backend.app.seed import seed_database


def test_seed_creates_one_admin_and_six_viewers_with_argon2id(temp_db: Path) -> None:
    created = seed_database(temp_db)
    assert len(created) == 7

    roles = [role for _, role, _ in created]
    assert roles.count("admin") == 1
    assert roles.count("viewer") == 6

    hasher = PasswordHasher()
    with read_connection(temp_db) as conn:
        rows = conn.execute("SELECT username, role, password_hash FROM users").fetchall()

    by_user = {row["username"]: row for row in rows}
    assert len(by_user) == 7

    for username, role, plain_pw in created:
        row = by_user[username]
        assert row["role"] == role
        assert row["password_hash"].startswith("$argon2id$")
        assert hasher.verify(row["password_hash"], plain_pw)


def test_seed_is_idempotent_and_preserves_existing_passwords(temp_db: Path) -> None:
    seed_database(temp_db)
    with read_connection(temp_db) as conn:
        before = dict(conn.execute("SELECT username, password_hash FROM users").fetchall())

    second = seed_database(temp_db)
    with read_connection(temp_db) as conn:
        after = dict(conn.execute("SELECT username, password_hash FROM users").fetchall())

    assert second == []
    assert after == before


def test_seed_with_sample_populates_decimal_catalog_once(temp_db: Path) -> None:
    seed_database(temp_db, with_sample=True)
    seed_database(temp_db, with_sample=True)

    with read_connection(temp_db) as conn:
        cat_count = conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0]
        item_count = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        cts_count = conn.execute("SELECT COUNT(*) FROM items WHERE name = 'CTS'").fetchone()[0]
        copper_price = conn.execute(
            "SELECT current_price_paise FROM items WHERE name = 'Copper Flat'"
        ).fetchone()[0]
        hist_count = conn.execute("SELECT COUNT(*) FROM price_history").fetchone()[0]
        event_count = conn.execute("SELECT COUNT(*) FROM change_events").fetchone()[0]
        sync_row = conn.execute(
            "SELECT current_revision, last_price_update FROM sync_state WHERE id = 1"
        ).fetchone()

    assert cat_count == 2
    assert item_count == 6
    assert cts_count == 2  # Same subheading allowed under Type 2 and Type 3
    assert copper_price == 84550  # ₹845.50
    assert hist_count == 6
    assert event_count == 8  # 2 categories + 6 items
    assert sync_row["current_revision"] == 8
    assert sync_row["last_price_update"] is not None
