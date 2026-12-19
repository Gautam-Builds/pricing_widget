from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from shared.money import format_inr

_CACHE_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS cache_meta (
        id                  INTEGER PRIMARY KEY CHECK (id = 1),
        current_revision    INTEGER NOT NULL DEFAULT 0,
        last_price_update   TEXT,
        last_synced_at      TEXT
    )
    """,
    "INSERT OR IGNORE INTO cache_meta (id, current_revision) VALUES (1, 0)",
    """
    CREATE TABLE IF NOT EXISTS categories (
        id          INTEGER PRIMARY KEY,
        name        TEXT    NOT NULL,
        sort_order  INTEGER NOT NULL DEFAULT 0,
        version     INTEGER NOT NULL DEFAULT 1,
        updated_at  TEXT    NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS items (
        id                      INTEGER PRIMARY KEY,
        category_id             INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
        name                    TEXT    NOT NULL,
        current_price_paise     INTEGER NOT NULL,
        previous_price_paise    INTEGER,
        sort_order              INTEGER NOT NULL DEFAULT 0,
        version                 INTEGER NOT NULL DEFAULT 1,
        price_updated_at        TEXT    NOT NULL,
        updated_at              TEXT    NOT NULL,
        updated_by              INTEGER NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_cache_items_category_sort
        ON items (category_id, sort_order, id)
    """,
)

_REQUIRED_CATEGORY_KEYS = {"id", "name", "sort_order", "version", "updated_at"}
_REQUIRED_ITEM_KEYS = {
    "id",
    "category_id",
    "name",
    "current_price_paise",
    "sort_order",
    "version",
    "price_updated_at",
    "updated_at",
    "updated_by",
}


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def format_local_timestamp(iso_str: str | None) -> str:
    """Convert a UTC ISO-8601 timestamp into concise local time (e.g. '19 Dec, 12:15 PM')."""
    if not iso_str:
        return "—"
    try:
        dt = datetime.fromisoformat(iso_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        local_dt = dt.astimezone()
        return local_dt.strftime("%d %b, %I:%M %p").lstrip("0")
    except ValueError:
        return "—"


def format_plain_decimal(paise: int) -> str:
    """Format integer paise as an ungrouped 2-decimal number for spreadsheets (e.g. '845.50')."""
    sign = "-" if paise < 0 else ""
    rupees, rem = divmod(abs(int(paise)), 100)
    return f"{sign}{rupees}.{rem:02d}"


def is_changed_today(
    iso_str: str | None,
    *,
    now_local: datetime | None = None,
) -> bool:
    """Return True if a UTC ISO-8601 timestamp falls on today's local calendar date."""
    if not iso_str:
        return False
    try:
        dt = datetime.fromisoformat(iso_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        ref = now_local if now_local is not None else datetime.now().astimezone()
        return dt.astimezone().date() == ref.astimezone().date()
    except ValueError:
        return False


class _RollbackTx(Exception):
    pass

@dataclass(frozen=True)
class CachedItem:
    id: int
    category_id: int
    name: str
    current_price_paise: int
    current_price_formatted: str
    previous_price_paise: int | None
    sort_order: int
    version: int
    price_updated_at: str
    updated_at: str
    updated_by: int


@dataclass(frozen=True)
class CachedCategory:
    id: int
    name: str
    sort_order: int
    version: int
    updated_at: str
    items: list[CachedItem]


@dataclass(frozen=True)
class CachedCatalog:
    revision: int
    last_price_update: str | None
    last_synced_at: str | None
    categories: list[CachedCategory]


class LocalPriceCache:
    """SQLite WAL local read cache for instant cold boot and offline viewing."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._lock = threading.RLock()
        self.init_schema()

    def _connect(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self._db_path),
            timeout=5.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 5000")
        return conn

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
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

    def init_schema(self) -> None:
        with self._write_tx() as conn:
            for stmt in _CACHE_SCHEMA:
                conn.execute(stmt)

    def current_revision(self) -> int:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT current_revision FROM cache_meta WHERE id = 1"
                ).fetchone()
                return int(row["current_revision"]) if row else 0
            finally:
                conn.close()

    def load_catalog(self) -> CachedCatalog:
        with self._lock:
            conn = self._connect()
            try:
                meta = conn.execute(
                    "SELECT current_revision, last_price_update, last_synced_at "
                    "FROM cache_meta WHERE id = 1"
                ).fetchone()
                cat_rows = conn.execute(
                    "SELECT * FROM categories ORDER BY sort_order ASC, id ASC"
                ).fetchall()
                item_rows = conn.execute(
                    "SELECT * FROM items ORDER BY category_id ASC, sort_order ASC, id ASC"
                ).fetchall()
            finally:
                conn.close()

        grouped: dict[int, list[CachedItem]] = {}
        for row in item_rows:
            cid = int(row["category_id"])
            paise = int(row["current_price_paise"])
            prev_raw = row["previous_price_paise"]
            grouped.setdefault(cid, []).append(
                CachedItem(
                    id=int(row["id"]),
                    category_id=cid,
                    name=str(row["name"]),
                    current_price_paise=paise,
                    current_price_formatted=format_inr(paise),
                    previous_price_paise=int(prev_raw) if prev_raw is not None else None,
                    sort_order=int(row["sort_order"]),
                    version=int(row["version"]),
                    price_updated_at=str(row["price_updated_at"]),
                    updated_at=str(row["updated_at"]),
                    updated_by=int(row["updated_by"]),
                )
            )

        categories = [
            CachedCategory(
                id=int(row["id"]),
                name=str(row["name"]),
                sort_order=int(row["sort_order"]),
                version=int(row["version"]),
                updated_at=str(row["updated_at"]),
                items=grouped.get(int(row["id"]), []),
            )
            for row in cat_rows
        ]
        return CachedCatalog(
            revision=int(meta["current_revision"]) if meta else 0,
            last_price_update=meta["last_price_update"] if meta else None,
            last_synced_at=meta["last_synced_at"] if meta else None,
            categories=categories,
        )

    def replace_snapshot(
        self,
        snapshot: dict[str, Any],
        *,
        last_synced_at: str | None = None,
    ) -> CachedCatalog:
        synced_at = last_synced_at or utc_now_iso()
        with self._write_tx() as conn:
            conn.execute("DELETE FROM items")
            conn.execute("DELETE FROM categories")

            for cat in snapshot.get("categories", []):
                conn.execute(
                    """
                    INSERT INTO categories (id, name, sort_order, version, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        int(cat["id"]),
                        str(cat["name"]),
                        int(cat["sort_order"]),
                        int(cat["version"]),
                        str(cat["updated_at"]),
                    ),
                )
                for item in cat.get("items", []):
                    prev_raw = item.get("previous_price_paise")
                    conn.execute(
                        """
                        INSERT INTO items
                            (id, category_id, name, current_price_paise, previous_price_paise,
                             sort_order, version, price_updated_at, updated_at, updated_by)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            int(item["id"]),
                            int(item["category_id"]),
                            str(item["name"]),
                            int(item["current_price_paise"]),
                            int(prev_raw) if prev_raw is not None else None,
                            int(item["sort_order"]),
                            int(item["version"]),
                            str(item["price_updated_at"]),
                            str(item["updated_at"]),
                            int(item["updated_by"]),
                        ),
                    )

            conn.execute(
                """
                UPDATE cache_meta
                SET current_revision = ?, last_price_update = ?, last_synced_at = ?
                WHERE id = 1
                """,
                (
                    int(snapshot["revision"]),
                    snapshot.get("last_price_update"),
                    synced_at,
                ),
            )
        return self.load_catalog()

    def apply_events(
        self,
        events: list[dict[str, Any]],
        *,
        last_price_update: str | None = None,
        last_synced_at: str | None = None,
    ) -> bool:
        """Apply ordered change events atomically.

        Returns False (rolling back cleanly) if a revision gap, missing row,
        or incomplete payload means a full catalog snapshot should be fetched.
        """
        synced_at = last_synced_at or utc_now_iso()
        ordered = sorted(events, key=lambda e: int(e["revision"]))

        try:
            with self._write_tx() as conn:
                meta = conn.execute(
                    "SELECT current_revision, last_price_update FROM cache_meta WHERE id = 1"
                ).fetchone()
                local_rev = int(meta["current_revision"]) if meta else 0
                latest_price_ts: str | None = (
                    last_price_update
                    if last_price_update is not None
                    else meta["last_price_update"]
                )

                for ev in ordered:
                    ev_rev = int(ev["revision"])
                    if ev_rev <= local_rev:
                        continue
                    if ev_rev != local_rev + 1:
                        raise _RollbackTx

                    ok, price_ts = self._apply_single_event(conn, ev)
                    if not ok:
                        raise _RollbackTx

                    local_rev = ev_rev
                    if last_price_update is None and price_ts is not None:
                        latest_price_ts = price_ts

                conn.execute(
                    """
                    UPDATE cache_meta
                    SET current_revision = ?, last_price_update = ?, last_synced_at = ?
                    WHERE id = 1
                    """,
                    (local_rev, latest_price_ts, synced_at),
                )
        except _RollbackTx:
            return False
        return True


    def _apply_single_event(
        self,
        conn: sqlite3.Connection,
        event: dict[str, Any],
    ) -> tuple[bool, str | None]:
        ev_type = str(event.get("event_type", ""))
        payload = event.get("payload")
        if not isinstance(payload, dict):
            return False, None

        if ev_type == "category_created":
            if not _REQUIRED_CATEGORY_KEYS.issubset(payload):
                return False, None
            conn.execute(
                """
                INSERT OR REPLACE INTO categories (id, name, sort_order, version, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    int(payload["id"]),
                    str(payload["name"]),
                    int(payload["sort_order"]),
                    int(payload["version"]),
                    str(payload["updated_at"]),
                ),
            )
            return True, None

        if ev_type == "category_updated":
            if not _REQUIRED_CATEGORY_KEYS.issubset(payload):
                return False, None
            cur = conn.execute(
                """
                UPDATE categories
                SET name = ?, sort_order = ?, version = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    str(payload["name"]),
                    int(payload["sort_order"]),
                    int(payload["version"]),
                    str(payload["updated_at"]),
                    int(payload["id"]),
                ),
            )
            return cur.rowcount == 1, None

        if ev_type == "category_deleted":
            if "id" not in payload:
                return False, None
            cat_id = int(payload["id"])
            conn.execute("DELETE FROM items WHERE category_id = ?", (cat_id,))
            conn.execute("DELETE FROM categories WHERE id = ?", (cat_id,))
            return True, None

        if ev_type == "item_created":
            if not _REQUIRED_ITEM_KEYS.issubset(payload):
                return False, None
            prev_raw = payload.get("previous_price_paise")
            try:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO items
                        (id, category_id, name, current_price_paise, previous_price_paise,
                         sort_order, version, price_updated_at, updated_at, updated_by)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(payload["id"]),
                        int(payload["category_id"]),
                        str(payload["name"]),
                        int(payload["current_price_paise"]),
                        int(prev_raw) if prev_raw is not None else None,
                        int(payload["sort_order"]),
                        int(payload["version"]),
                        str(payload["price_updated_at"]),
                        str(payload["updated_at"]),
                        int(payload["updated_by"]),
                    ),
                )
            except sqlite3.IntegrityError:
                return False, None
            return True, str(payload["price_updated_at"])

        if ev_type in ("item_updated", "price_updated"):
            if not _REQUIRED_ITEM_KEYS.issubset(payload):
                return False, None
            prev_raw = payload.get("previous_price_paise")
            try:
                cur = conn.execute(
                    """
                    UPDATE items
                    SET category_id = ?, name = ?, current_price_paise = ?,
                        previous_price_paise = ?, sort_order = ?, version = ?,
                        price_updated_at = ?, updated_at = ?, updated_by = ?
                    WHERE id = ?
                    """,
                    (
                        int(payload["category_id"]),
                        str(payload["name"]),
                        int(payload["current_price_paise"]),
                        int(prev_raw) if prev_raw is not None else None,
                        int(payload["sort_order"]),
                        int(payload["version"]),
                        str(payload["price_updated_at"]),
                        str(payload["updated_at"]),
                        int(payload["updated_by"]),
                        int(payload["id"]),
                    ),
                )
            except sqlite3.IntegrityError:
                return False, None
            price_ts = str(payload["price_updated_at"]) if ev_type == "price_updated" else None
            return cur.rowcount == 1, price_ts

        if ev_type == "item_deleted":
            if "id" not in payload:
                return False, None
            conn.execute("DELETE FROM items WHERE id = ?", (int(payload["id"]),))
            return True, None

        return False, None

    def mark_synced(self, last_synced_at: str | None = None) -> None:
        with self._write_tx() as conn:
            conn.execute(
                "UPDATE cache_meta SET last_synced_at = ? WHERE id = 1",
                (last_synced_at or utc_now_iso(),),
            )

    def clear(self) -> None:
        with self._write_tx() as conn:
            conn.execute("DELETE FROM items")
            conn.execute("DELETE FROM categories")
            conn.execute(
                "UPDATE cache_meta "
                "SET current_revision = 0, last_price_update = NULL, last_synced_at = NULL "
                "WHERE id = 1"
            )