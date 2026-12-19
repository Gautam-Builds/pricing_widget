from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from backend.app.database import init_db, read_connection, utc_now_iso, write_transaction


def _insert_user(conn: sqlite3.Connection, username: str = "admin") -> int:
    cur = conn.execute(
        """
        INSERT INTO users (username, display_name, password_hash, role, created_at)
        VALUES (?, 'Admin', 'hash', 'admin', ?)
        """,
        (username, utc_now_iso()),
    )
    return int(cur.lastrowid)


def _insert_category(conn: sqlite3.Connection, name: str, sort_order: int = 0) -> int:
    cur = conn.execute(
        "INSERT INTO categories (name, sort_order, updated_at) VALUES (?, ?, ?)",
        (name, sort_order, utc_now_iso()),
    )
    return int(cur.lastrowid)


def test_init_db_enables_wal_foreign_keys_and_is_idempotent(temp_db: Path) -> None:
    init_db(temp_db)
    init_db(temp_db)

    with read_connection(temp_db) as conn:
        journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
        fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        migrations = conn.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0]
        sync_rows = conn.execute("SELECT COUNT(*), current_revision FROM sync_state").fetchone()

    assert str(journal).lower() == "wal"
    assert fk == 1
    assert migrations == 1
    assert sync_rows[0] == 1
    assert sync_rows[1] == 0


def test_same_subheading_allowed_across_categories_blocked_within_same(temp_db: Path) -> None:
    init_db(temp_db)
    now = utc_now_iso()

    with write_transaction(temp_db) as conn:
        uid = _insert_user(conn)
        cat2 = _insert_category(conn, "Type 2", 0)
        cat3 = _insert_category(conn, "Type 3", 1)
        conn.execute(
            """
            INSERT INTO items (category_id, name, current_price_paise, price_updated_at, updated_at, updated_by)
            VALUES (?, 'CTS', 12000, ?, ?, ?)
            """,
            (cat2, now, now, uid),
        )
        conn.execute(
            """
            INSERT INTO items (category_id, name, current_price_paise, price_updated_at, updated_at, updated_by)
            VALUES (?, 'CTS', 18000, ?, ?, ?)
            """,
            (cat3, now, now, uid),
        )

    with (
        pytest.raises(sqlite3.IntegrityError),
        write_transaction(temp_db) as conn,
    ):
        conn.execute(
            """
            INSERT INTO items (category_id, name, current_price_paise, price_updated_at, updated_at, updated_by)
            VALUES (?, '  cts  ', 19000, ?, ?, ?)
            """,
            (cat2, now, now, uid),
        )


def test_soft_delete_allows_recreating_same_name(temp_db: Path) -> None:
    init_db(temp_db)
    now = utc_now_iso()

    with write_transaction(temp_db) as conn:
        uid = _insert_user(conn)
        cat = _insert_category(conn, "Type 2")
        cur = conn.execute(
            """
            INSERT INTO items (category_id, name, current_price_paise, price_updated_at, updated_at, updated_by)
            VALUES (?, 'Copper Flat', 84550, ?, ?, ?)
            """,
            (cat, now, now, uid),
        )
        old_id = int(cur.lastrowid)
        conn.execute(
            "UPDATE items SET is_active = 0, deleted_at = ? WHERE id = ?",
            (now, old_id),
        )
        conn.execute(
            """
            INSERT INTO items (category_id, name, current_price_paise, price_updated_at, updated_at, updated_by)
            VALUES (?, 'Copper Flat', 85000, ?, ?, ?)
            """,
            (cat, now, now, uid),
        )

    with read_connection(temp_db) as conn:
        total = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        active = conn.execute("SELECT COUNT(*) FROM items WHERE is_active = 1").fetchone()[0]

    assert total == 2
    assert active == 1


def test_constraints_block_negative_price_orphan_fk_and_duplicate_mutation(temp_db: Path) -> None:
    init_db(temp_db)
    now = utc_now_iso()

    with write_transaction(temp_db) as conn:
        uid = _insert_user(conn)
        cat = _insert_category(conn, "Type 2")
        cur = conn.execute(
            """
            INSERT INTO items (category_id, name, current_price_paise, price_updated_at, updated_at, updated_by)
            VALUES (?, 'CTS', 12000, ?, ?, ?)
            """,
            (cat, now, now, uid),
        )
        item_id = int(cur.lastrowid)

    # Negative price rejected
    with (
        pytest.raises(sqlite3.IntegrityError),
        write_transaction(temp_db) as conn,
    ):
        conn.execute(
            """
            INSERT INTO items (category_id, name, current_price_paise, price_updated_at, updated_at, updated_by)
            VALUES (?, 'Bad', -1, ?, ?, ?)
            """,
            (cat, now, now, uid),
        )

    # Orphan category FK rejected
    with (
        pytest.raises(sqlite3.IntegrityError),
        write_transaction(temp_db) as conn,
    ):
        conn.execute(
            """
            INSERT INTO items (category_id, name, current_price_paise, price_updated_at, updated_at, updated_by)
            VALUES (9999, 'Orphan', 1000, ?, ?, ?)
            """,
            (now, now, uid),
        )

    # sync_state singleton enforced
    with pytest.raises(sqlite3.IntegrityError), write_transaction(temp_db) as conn:
        conn.execute("INSERT INTO sync_state (id, current_revision) VALUES (2, 1)")

    # Duplicate mutation_id in price_history rejected (idempotency guard)
    with write_transaction(temp_db) as conn:
        conn.execute(
            """
            INSERT INTO price_history
                (item_id, category_name_snapshot, item_name_snapshot,
                 previous_price_paise, new_price_paise, changed_by_user_id,
                 changed_by_name, changed_at, revision, mutation_id)
            VALUES (?, 'Type 2', 'CTS', NULL, 12000, ?, 'Admin', ?, 1, 'mut-dup-1')
            """,
            (item_id, uid, now),
        )

    with pytest.raises(sqlite3.IntegrityError), write_transaction(temp_db) as conn:
        conn.execute(
            """
                INSERT INTO price_history
                    (item_id, category_name_snapshot, item_name_snapshot,
                     previous_price_paise, new_price_paise, changed_by_user_id,
                     changed_by_name, changed_at, revision, mutation_id)
                VALUES (?, 'Type 2', 'CTS', 12000, 12500, ?, 'Admin', ?, 2, 'mut-dup-1')
                """,
            (item_id, uid, now),
        )


def test_write_transaction_rolls_back_on_error(temp_db: Path) -> None:
    init_db(temp_db)

    with pytest.raises(RuntimeError, match="boom"), write_transaction(temp_db) as conn:
        _insert_category(conn, "Rolled Back")
        raise RuntimeError("boom")

    with read_connection(temp_db) as conn:
        count = conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0]

    assert count == 0
