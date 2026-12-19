from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

_write_lock = threading.RLock()

SCHEMA_V1_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version     INTEGER PRIMARY KEY,
        applied_at  TEXT    NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS users (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        username        TEXT    NOT NULL UNIQUE COLLATE NOCASE,
        display_name    TEXT    NOT NULL,
        password_hash   TEXT    NOT NULL,
        role            TEXT    NOT NULL CHECK (role IN ('admin', 'viewer')),
        is_active       INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
        created_at      TEXT    NOT NULL,
        last_login_at   TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_sessions (
        id                  TEXT    PRIMARY KEY,
        user_id             INTEGER NOT NULL REFERENCES users(id),
        refresh_token_hash  TEXT    NOT NULL UNIQUE,
        device_label        TEXT,
        expires_at          TEXT    NOT NULL,
        revoked_at          TEXT,
        created_at          TEXT    NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_state (
        id                  INTEGER PRIMARY KEY CHECK (id = 1),
        current_revision    INTEGER NOT NULL DEFAULT 0,
        last_price_update   TEXT
    )
    """,
    "INSERT OR IGNORE INTO sync_state (id, current_revision) VALUES (1, 0)",
    """
    CREATE TABLE IF NOT EXISTS categories (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        name        TEXT    NOT NULL CHECK (LENGTH(TRIM(name)) > 0),
        sort_order  INTEGER NOT NULL DEFAULT 0,
        is_active   INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
        version     INTEGER NOT NULL DEFAULT 1,
        updated_at  TEXT    NOT NULL,
        deleted_at  TEXT
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ux_categories_active_name
        ON categories (LOWER(TRIM(name)))
        WHERE is_active = 1
    """,
    """
    CREATE TABLE IF NOT EXISTS items (
        id                      INTEGER PRIMARY KEY AUTOINCREMENT,
        category_id             INTEGER NOT NULL REFERENCES categories(id),
        name                    TEXT    NOT NULL CHECK (LENGTH(TRIM(name)) > 0),
        current_price_paise     INTEGER NOT NULL CHECK (current_price_paise >= 0),
        previous_price_paise    INTEGER,
        sort_order              INTEGER NOT NULL DEFAULT 0,
        is_active               INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
        version                 INTEGER NOT NULL DEFAULT 1,
        price_updated_at        TEXT    NOT NULL,
        updated_at              TEXT    NOT NULL,
        updated_by              INTEGER NOT NULL REFERENCES users(id),
        deleted_at              TEXT
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS ux_items_active_category_name
        ON items (category_id, LOWER(TRIM(name)))
        WHERE is_active = 1
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_items_category_sort
        ON items (category_id, sort_order, id)
    """,
    """
    CREATE TABLE IF NOT EXISTS price_history (
        id                      INTEGER PRIMARY KEY AUTOINCREMENT,
        item_id                 INTEGER NOT NULL REFERENCES items(id),
        category_name_snapshot  TEXT    NOT NULL,
        item_name_snapshot      TEXT    NOT NULL,
        previous_price_paise    INTEGER,
        new_price_paise         INTEGER NOT NULL,
        changed_by_user_id      INTEGER NOT NULL REFERENCES users(id),
        changed_by_name         TEXT    NOT NULL,
        changed_at              TEXT    NOT NULL,
        revision                INTEGER NOT NULL,
        mutation_id             TEXT    NOT NULL UNIQUE
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_price_history_item_time
        ON price_history (item_id, changed_at DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_price_history_revision
        ON price_history (revision)
    """,
    """
    CREATE TABLE IF NOT EXISTS change_events (
        revision        INTEGER PRIMARY KEY,
        event_type      TEXT    NOT NULL,
        entity_type     TEXT    NOT NULL CHECK (entity_type IN ('category', 'item')),
        entity_id       INTEGER NOT NULL,
        payload_json    TEXT    NOT NULL,
        created_at      TEXT    NOT NULL,
        mutation_id     TEXT    UNIQUE
    )
    """,
)


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 seconds format."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def connect(db_path: Path) -> sqlite3.Connection:
    """Open a configured SQLite connection using WAL mode and strict foreign keys."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(db_path),
        timeout=5.0,
        isolation_level=None,  # Manual transaction boundaries
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA synchronous = FULL")
    return conn


@contextmanager
def read_connection(db_path: Path) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path)
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def write_transaction(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Serialize write transactions with BEGIN IMMEDIATE to avoid busy-upgrade deadlocks."""
    with _write_lock:
        conn = connect(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def init_db(db_path: Path) -> None:
    """Apply schema migrations idempotently."""
    with write_transaction(db_path) as conn:
        conn.execute(SCHEMA_V1_STATEMENTS[0])
        row = conn.execute("SELECT MAX(version) AS v FROM schema_migrations").fetchone()
        current_version = int(row["v"]) if row and row["v"] is not None else 0

        if current_version < 1:
            for statement in SCHEMA_V1_STATEMENTS[1:]:
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (1, ?)",
                (utc_now_iso(),),
            )
