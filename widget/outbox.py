from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

OutboxStatus = Literal["pending", "conflict", "error"]
EntityType = Literal["category", "item"]

_OUTBOX_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS outbox (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        mutation_id         TEXT    NOT NULL UNIQUE,
        op_type             TEXT    NOT NULL,
        entity_type         TEXT    NOT NULL CHECK (entity_type IN ('category', 'item')),
        entity_id           INTEGER,
        category_id         INTEGER,
        label               TEXT    NOT NULL,
        payload_json        TEXT    NOT NULL,
        status              TEXT    NOT NULL DEFAULT 'pending'
                                    CHECK (status IN ('pending', 'conflict', 'error')),
        attempts            INTEGER NOT NULL DEFAULT 0,
        chained_after_id    INTEGER,
        conflict_code       TEXT,
        conflict_message    TEXT,
        server_current_json TEXT,
        created_at          TEXT    NOT NULL,
        updated_at          TEXT    NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS ix_outbox_status_id
        ON outbox (status, id)
    """,
)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass(frozen=True)
class OutboxEntry:
    id: int
    mutation_id: str
    op_type: str
    entity_type: EntityType
    entity_id: int | None
    category_id: int | None
    label: str
    payload: dict[str, Any]
    status: OutboxStatus
    attempts: int
    chained_after_id: int | None
    conflict_code: str | None
    conflict_message: str | None
    server_current: dict[str, Any] | None
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class OutboxSnapshot:
    entries: list[OutboxEntry]

    @property
    def pending_count(self) -> int:
        return sum(1 for e in self.entries if e.status == "pending")

    @property
    def conflict_count(self) -> int:
        return sum(1 for e in self.entries if e.status == "conflict")

    @property
    def error_count(self) -> int:
        return sum(1 for e in self.entries if e.status == "error")

    @property
    def attention_count(self) -> int:
        return self.conflict_count + self.error_count

    @property
    def total_count(self) -> int:
        return len(self.entries)

    def pending_prices_by_item(self) -> dict[int, OutboxEntry]:
        """Return the latest queued price_updated entry per item_id (pending/conflict/error)."""
        latest: dict[int, OutboxEntry] = {}
        for entry in self.entries:
            if entry.op_type == "price_updated" and entry.entity_id is not None:
                latest[entry.entity_id] = entry
        return latest

    def first_needing_attention(self) -> OutboxEntry | None:
        for entry in self.entries:
            if entry.status in ("conflict", "error"):
                return entry
        return None


def _row_to_entry(row: sqlite3.Row) -> OutboxEntry:
    raw_current = row["server_current_json"]
    return OutboxEntry(
        id=int(row["id"]),
        mutation_id=str(row["mutation_id"]),
        op_type=str(row["op_type"]),
        entity_type=row["entity_type"],
        entity_id=int(row["entity_id"]) if row["entity_id"] is not None else None,
        category_id=int(row["category_id"]) if row["category_id"] is not None else None,
        label=str(row["label"]),
        payload=json.loads(str(row["payload_json"])),
        status=row["status"],
        attempts=int(row["attempts"]),
        chained_after_id=(
            int(row["chained_after_id"]) if row["chained_after_id"] is not None else None
        ),
        conflict_code=row["conflict_code"],
        conflict_message=row["conflict_message"],
        server_current=json.loads(str(raw_current)) if raw_current else None,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


class OfflineOutbox:
    """Durable write-ahead FIFO mutation queue with coalescing and version chaining."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self._db_path),
            timeout=5.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA synchronous = FULL")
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

    def _init_schema(self) -> None:
        with self._write_tx() as conn:
            for stmt in _OUTBOX_SCHEMA:
                conn.execute(stmt)

    def snapshot(self) -> OutboxSnapshot:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT * FROM outbox ORDER BY id ASC").fetchall()
            finally:
                conn.close()
        return OutboxSnapshot(entries=[_row_to_entry(r) for r in rows])

    def _insert_entry(
        self,
        conn: sqlite3.Connection,
        *,
        op_type: str,
        entity_type: EntityType,
        entity_id: int | None,
        category_id: int | None,
        label: str,
        payload: dict[str, Any],
        chained_after_id: int | None = None,
    ) -> OutboxEntry:
        now = _utc_now_iso()
        mutation_id = str(uuid.uuid4())
        cur = conn.execute(
            """
            INSERT INTO outbox
                (mutation_id, op_type, entity_type, entity_id, category_id,
                 label, payload_json, status, attempts, chained_after_id,
                 created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?)
            """,
            (
                mutation_id,
                op_type,
                entity_type,
                entity_id,
                category_id,
                label,
                json.dumps(payload),
                chained_after_id,
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM outbox WHERE id = ?", (int(cur.lastrowid),)).fetchone()
        return _row_to_entry(row)

    def enqueue_price_update(
        self,
        *,
        item_id: int,
        category_id: int,
        item_name: str,
        price_paise: int,
        expected_version: int,
        previous_price_paise: int | None,
    ) -> OutboxEntry:
        """Queue a price update, coalescing unsent edits for the same item."""
        now = _utc_now_iso()
        with self._write_tx() as conn:
            latest = conn.execute(
                """
                SELECT * FROM outbox
                WHERE entity_type = 'item' AND entity_id = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (item_id,),
            ).fetchone()

            if (
                latest is not None
                and str(latest["op_type"]) == "price_updated"
                and str(latest["status"]) == "pending"
                and int(latest["attempts"]) == 0
            ):
                payload = json.loads(str(latest["payload_json"]))
                payload["price_paise"] = int(price_paise)
                new_mutation_id = str(uuid.uuid4())
                conn.execute(
                    """
                    UPDATE outbox
                    SET mutation_id = ?, payload_json = ?, label = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (new_mutation_id, json.dumps(payload), item_name, now, int(latest["id"])),
                )
                row = conn.execute(
                    "SELECT * FROM outbox WHERE id = ?", (int(latest["id"]),)
                ).fetchone()
                return _row_to_entry(row)

            chained_after_id = int(latest["id"]) if latest is not None else None
            payload = {
                "item_id": int(item_id),
                "price_paise": int(price_paise),
                "expected_version": int(expected_version),
                "previous_price_paise": previous_price_paise,
            }
            return self._insert_entry(
                conn,
                op_type="price_updated",
                entity_type="item",
                entity_id=item_id,
                category_id=category_id,
                label=item_name,
                payload=payload,
                chained_after_id=chained_after_id,
            )

    def enqueue_operation(
        self,
        *,
        op_type: str,
        entity_type: EntityType,
        entity_id: int | None,
        category_id: int | None,
        label: str,
        payload: dict[str, Any],
    ) -> OutboxEntry:
        """Queue a structural category or item mutation in FIFO order."""
        with self._write_tx() as conn:
            chained_after_id: int | None = None
            if entity_id is not None:
                latest = conn.execute(
                    """
                    SELECT id FROM outbox
                    WHERE entity_type = ? AND entity_id = ?
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (entity_type, entity_id),
                ).fetchone()
                if latest is not None:
                    chained_after_id = int(latest["id"])

            return self._insert_entry(
                conn,
                op_type=op_type,
                entity_type=entity_type,
                entity_id=entity_id,
                category_id=category_id,
                label=label,
                payload=payload,
                chained_after_id=chained_after_id,
            )

    def next_drainable(self) -> OutboxEntry | None:
        """Return the earliest pending entry not blocked by an unresolved conflict/error."""
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT * FROM outbox ORDER BY id ASC").fetchall()
            finally:
                conn.close()

        blocked_entities: set[tuple[str, int]] = set()
        blocked_categories: set[int] = set()
        present_ids: set[int] = {int(r["id"]) for r in rows}

        for row in rows:
            entry_id = int(row["id"])
            status = str(row["status"])
            entity_type = str(row["entity_type"])
            entity_id = int(row["entity_id"]) if row["entity_id"] is not None else None
            cat_id = int(row["category_id"]) if row["category_id"] is not None else None
            chained_after = (
                int(row["chained_after_id"]) if row["chained_after_id"] is not None else None
            )

            is_blocked = (
                (entity_id is not None and (entity_type, entity_id) in blocked_entities)
                or (cat_id is not None and cat_id in blocked_categories)
                or (chained_after is not None and chained_after in present_ids)
            )
            if status != "pending" or is_blocked:
                if entity_id is not None:
                    blocked_entities.add((entity_type, entity_id))
                if entity_type == "category" and entity_id is not None:
                    blocked_categories.add(entity_id)
                elif status != "pending" and cat_id is not None and row["op_type"] == "category_deleted":
                    blocked_categories.add(cat_id)
                if status != "pending":
                    continue
                if is_blocked:
                    continue
                _ = entry_id
            return _row_to_entry(row)

        return None

    def mark_attempt(self, entry_id: int) -> OutboxEntry | None:
        now = _utc_now_iso()
        with self._write_tx() as conn:
            conn.execute(
                "UPDATE outbox SET attempts = attempts + 1, updated_at = ? WHERE id = ?",
                (now, entry_id),
            )
            row = conn.execute("SELECT * FROM outbox WHERE id = ?", (entry_id,)).fetchone()
            return _row_to_entry(row) if row is not None else None

    def mark_succeeded(self, entry_id: int, *, new_version: int | None = None) -> None:
        """Delete a committed entry and advance expected_version on chained followers."""
        now = _utc_now_iso()
        with self._write_tx() as conn:
            followers = conn.execute(
                "SELECT id, payload_json FROM outbox WHERE chained_after_id = ?",
                (entry_id,),
            ).fetchall()
            for follower in followers:
                payload = json.loads(str(follower["payload_json"]))
                if new_version is not None and "expected_version" in payload:
                    payload["expected_version"] = int(new_version)
                conn.execute(
                    """
                    UPDATE outbox
                    SET payload_json = ?, chained_after_id = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (json.dumps(payload), now, int(follower["id"])),
                )
            conn.execute("DELETE FROM outbox WHERE id = ?", (entry_id,))

    def mark_conflict(
        self,
        entry_id: int,
        *,
        code: str | None,
        message: str,
        server_current: dict[str, Any] | None,
    ) -> OutboxEntry | None:
        now = _utc_now_iso()
        with self._write_tx() as conn:
            conn.execute(
                """
                UPDATE outbox
                SET status = 'conflict',
                    conflict_code = ?,
                    conflict_message = ?,
                    server_current_json = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    code,
                    message,
                    json.dumps(server_current) if server_current is not None else None,
                    now,
                    entry_id,
                ),
            )
            row = conn.execute("SELECT * FROM outbox WHERE id = ?", (entry_id,)).fetchone()
            return _row_to_entry(row) if row is not None else None

    def mark_error(
        self,
        entry_id: int,
        *,
        code: str | None,
        message: str,
    ) -> OutboxEntry | None:
        now = _utc_now_iso()
        with self._write_tx() as conn:
            conn.execute(
                """
                UPDATE outbox
                SET status = 'error',
                    conflict_code = ?,
                    conflict_message = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (code, message, now, entry_id),
            )
            row = conn.execute("SELECT * FROM outbox WHERE id = ?", (entry_id,)).fetchone()
            return _row_to_entry(row) if row is not None else None

    def resolve_apply_mine(self, entry_id: int) -> OutboxEntry | None:
        """Re-base a version_conflict entry onto server_current['version'] and re-queue."""
        now = _utc_now_iso()
        with self._write_tx() as conn:
            row = conn.execute("SELECT * FROM outbox WHERE id = ?", (entry_id,)).fetchone()
            if row is None:
                return None
            raw_current = row["server_current_json"]
            if not raw_current:
                return None
            server_current = json.loads(str(raw_current))
            if "version" not in server_current:
                return None
            payload = json.loads(str(row["payload_json"]))
            payload["expected_version"] = int(server_current["version"])
            if "current_price_paise" in server_current and "previous_price_paise" in payload:
                payload["previous_price_paise"] = int(server_current["current_price_paise"])

            conn.execute(
                """
                UPDATE outbox
                SET mutation_id = ?,
                    payload_json = ?,
                    status = 'pending',
                    attempts = 0,
                    conflict_code = NULL,
                    conflict_message = NULL,
                    server_current_json = NULL,
                    updated_at = ?
                WHERE id = ?
                """,
                (str(uuid.uuid4()), json.dumps(payload), now, entry_id),
            )
            updated = conn.execute("SELECT * FROM outbox WHERE id = ?", (entry_id,)).fetchone()
            return _row_to_entry(updated) if updated is not None else None

    def discard(self, entry_id: int) -> None:
        """Remove an entry and detach any chained follower so it is checked against server."""
        now = _utc_now_iso()
        with self._write_tx() as conn:
            conn.execute(
                "UPDATE outbox SET chained_after_id = NULL, updated_at = ? WHERE chained_after_id = ?",
                (now, entry_id),
            )
            conn.execute("DELETE FROM outbox WHERE id = ?", (entry_id,))

    def clear(self) -> None:
        with self._write_tx() as conn:
            conn.execute("DELETE FROM outbox")