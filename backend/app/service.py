from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt

from backend.app.config import Settings
from backend.app.database import read_connection, utc_now_iso, write_transaction
from backend.app.schemas import (
    AuthenticatedUser,
    CatalogSnapshotOut,
    CategoryCreateRequest,
    CategoryDeleteOut,
    CategoryMutationOut,
    CategoryOut,
    CategoryUpdateRequest,
    CategoryWithItemsOut,
    ChangeEventOut,
    ChangesResponseOut,
    HealthOut,
    HistoryResponseOut,
    ItemCreateRequest,
    ItemDeleteOut,
    ItemMutationOut,
    ItemOut,
    ItemUpdateRequest,
    PriceHistoryOut,
    PriceUpdateRequest,
    SessionOut,
    TokenResponse,
    UserOut,
)
from backend.app.security import (
    create_access_token,
    decode_access_token,
    generate_refresh_token,
    hash_password,
    hash_refresh_token,
    verify_password,
    verify_password_dummy,
)
from backend.app.ws_hub import sanitize_event_payload
from shared.money import format_inr, parse_inr_to_paise


class DomainError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        code: str,
        current: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.current = current


class UnauthorizedError(DomainError):
    def __init__(self, message: str = "Authentication required.", code: str = "unauthorized"):
        super().__init__(message, status_code=401, code=code)


class ForbiddenError(DomainError):
    def __init__(self, message: str = "Forbidden.", code: str = "forbidden"):
        super().__init__(message, status_code=403, code=code)


class NotFoundError(DomainError):
    def __init__(self, message: str = "Resource not found.", code: str = "not_found"):
        super().__init__(message, status_code=404, code=code)


class ConflictError(DomainError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "conflict",
        current: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, status_code=409, code=code, current=current)


class InvalidInputError(DomainError):
    def __init__(self, message: str, code: str = "invalid_input") -> None:
        super().__init__(message, status_code=422, code=code)


def _clean_name(raw: str, label: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        raise InvalidInputError(f"{label} cannot be blank.")
    return cleaned


def _resolve_price_paise(
    *,
    price: str | None,
    price_paise: int | None,
    max_price_paise: int,
) -> int:
    has_text = price is not None
    has_int = price_paise is not None
    if has_text == has_int:
        raise InvalidInputError("Provide either 'price' or 'price_paise', not both.")

    if has_text:
        assert price is not None
        try:
            return parse_inr_to_paise(price, max_paise=max_price_paise)
        except (ValueError, TypeError) as exc:
            raise InvalidInputError(str(exc), code="invalid_price") from exc

    if isinstance(price_paise, bool) or price_paise is None:
        raise InvalidInputError("price_paise must be an integer.", code="invalid_price")
    if price_paise < 0:
        raise InvalidInputError("Price cannot be negative.", code="invalid_price")
    if price_paise > max_price_paise:
        raise InvalidInputError(
            f"Price exceeds allowed maximum ({format_inr(max_price_paise)}).",
            code="invalid_price",
        )
    return int(price_paise)


def _row_to_category(row: sqlite3.Row) -> CategoryOut:
    return CategoryOut(
        id=int(row["id"]),
        name=str(row["name"]),
        sort_order=int(row["sort_order"]),
        version=int(row["version"]),
        updated_at=str(row["updated_at"]),
    )


def _row_to_item(row: sqlite3.Row, *, include_previous: bool) -> ItemOut:
    current_paise = int(row["current_price_paise"])
    prev_raw = row["previous_price_paise"]
    prev_paise = int(prev_raw) if (include_previous and prev_raw is not None) else None
    return ItemOut(
        id=int(row["id"]),
        category_id=int(row["category_id"]),
        name=str(row["name"]),
        current_price_paise=current_paise,
        current_price_formatted=format_inr(current_paise),
        previous_price_paise=prev_paise,
        previous_price_formatted=format_inr(prev_paise) if prev_paise is not None else None,
        sort_order=int(row["sort_order"]),
        version=int(row["version"]),
        price_updated_at=str(row["price_updated_at"]),
        updated_at=str(row["updated_at"]),
        updated_by=int(row["updated_by"]),
    )


def _row_to_event(row: sqlite3.Row) -> ChangeEventOut:
    return ChangeEventOut(
        revision=int(row["revision"]),
        event_type=str(row["event_type"]),
        entity_type=str(row["entity_type"]),  # type: ignore[arg-type]
        entity_id=int(row["entity_id"]),
        payload=json.loads(str(row["payload_json"])),
        created_at=str(row["created_at"]),
    )


def _category_from_payload(payload: dict[str, Any]) -> CategoryOut:
    return CategoryOut(
        id=int(payload["id"]),
        name=str(payload["name"]),
        sort_order=int(payload["sort_order"]),
        version=int(payload["version"]),
        updated_at=str(payload["updated_at"]),
    )


def _item_from_payload(payload: dict[str, Any]) -> ItemOut:
    current_paise = int(payload["current_price_paise"])
    prev_raw = payload.get("previous_price_paise")
    prev_paise = int(prev_raw) if prev_raw is not None else None
    return ItemOut(
        id=int(payload["id"]),
        category_id=int(payload["category_id"]),
        name=str(payload["name"]),
        current_price_paise=current_paise,
        current_price_formatted=format_inr(current_paise),
        previous_price_paise=prev_paise,
        previous_price_formatted=format_inr(prev_paise) if prev_paise is not None else None,
        sort_order=int(payload["sort_order"]),
        version=int(payload["version"]),
        price_updated_at=str(payload["price_updated_at"]),
        updated_at=str(payload["updated_at"]),
        updated_by=int(payload["updated_by"]),
    )


def _next_revision(
    conn: sqlite3.Connection,
    *,
    now: str,
    update_price_timestamp: bool = False,
) -> int:
    row = conn.execute("SELECT current_revision FROM sync_state WHERE id = 1").fetchone()
    next_rev = int(row["current_revision"]) + 1
    if update_price_timestamp:
        conn.execute(
            "UPDATE sync_state SET current_revision = ?, last_price_update = ? WHERE id = 1",
            (next_rev, now),
        )
    else:
        conn.execute(
            "UPDATE sync_state SET current_revision = ? WHERE id = 1",
            (next_rev,),
        )
    return next_rev


def _insert_event(
    conn: sqlite3.Connection,
    *,
    revision: int,
    event_type: str,
    entity_type: str,
    entity_id: int,
    payload: dict[str, Any],
    created_at: str,
    mutation_id: str,
) -> ChangeEventOut:
    conn.execute(
        """
        INSERT INTO change_events
            (revision, event_type, entity_type, entity_id, payload_json, created_at, mutation_id)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            revision,
            event_type,
            entity_type,
            entity_id,
            json.dumps(payload),
            created_at,
            mutation_id,
        ),
    )
    return ChangeEventOut(
        revision=revision,
        event_type=event_type,
        entity_type=entity_type,  # type: ignore[arg-type]
        entity_id=entity_id,
        payload=payload,
        created_at=created_at,
    )


def _find_replayed_event(
    conn: sqlite3.Connection,
    mutation_id: str,
    *,
    expected_event_type: str,
    expected_entity_id: int | None = None,
) -> ChangeEventOut | None:
    row = conn.execute(
        "SELECT * FROM change_events WHERE mutation_id = ?",
        (mutation_id,),
    ).fetchone()
    if row is None:
        return None
    if str(row["event_type"]) != expected_event_type or (
        expected_entity_id is not None and int(row["entity_id"]) != expected_entity_id
    ):
        raise ConflictError(
            "mutation_id was already used for a different operation.",
            code="mutation_id_reused",
        )
    return _row_to_event(row)


class PricingService:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    @property
    def db_path(self):
        return self._settings.db_path

    def health(self) -> HealthOut:
        with read_connection(self.db_path) as conn:
            row = conn.execute("SELECT current_revision FROM sync_state WHERE id = 1").fetchone()
        return HealthOut(
            revision=int(row["current_revision"]) if row else 0,
            server_time=utc_now_iso(),
        )

    def _issue_session_tokens(
        self,
        conn: sqlite3.Connection,
        *,
        user_row: sqlite3.Row,
        device_label: str | None,
        now: str,
    ) -> TokenResponse:
        session_id = str(uuid.uuid4())
        refresh_token = generate_refresh_token()
        expires_at = (
            datetime.now(UTC) + timedelta(days=self._settings.refresh_token_days)
        ).isoformat(timespec="seconds")

        conn.execute(
            """
            INSERT INTO user_sessions
                (id, user_id, refresh_token_hash, device_label, expires_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                int(user_row["id"]),
                hash_refresh_token(refresh_token),
                device_label.strip() if device_label else None,
                expires_at,
                now,
            ),
        )
        conn.execute(
            "UPDATE users SET last_login_at = ? WHERE id = ?",
            (now, int(user_row["id"])),
        )
        access_token, expires_in = create_access_token(
            user_id=int(user_row["id"]),
            session_id=session_id,
            role=str(user_row["role"]),
            username=str(user_row["username"]),
            display_name=str(user_row["display_name"]),
            secret=self._settings.jwt_secret,
            ttl_minutes=self._settings.access_token_minutes,
        )
        return TokenResponse(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_in=expires_in,
            user=UserOut(
                id=int(user_row["id"]),
                username=str(user_row["username"]),
                display_name=str(user_row["display_name"]),
                role=str(user_row["role"]),  # type: ignore[arg-type]
            ),
        )

    def authenticate(
        self,
        *,
        username: str,
        password: str,
        device_label: str | None,
    ) -> TokenResponse:
        cleaned_user = username.strip()
        with read_connection(self.db_path) as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE username = ?",
                (cleaned_user,),
            ).fetchone()

        if row is None or int(row["is_active"]) != 1:
            verify_password_dummy(password)
            raise UnauthorizedError("Invalid username or password.", code="invalid_credentials")

        if not verify_password(str(row["password_hash"]), password):
            raise UnauthorizedError("Invalid username or password.", code="invalid_credentials")

        now = utc_now_iso()
        with write_transaction(self.db_path) as conn:
            return self._issue_session_tokens(
                conn,
                user_row=row,
                device_label=device_label,
                now=now,
            )

    def refresh_session(self, raw_refresh_token: str) -> TokenResponse:
        token_hash = hash_refresh_token(raw_refresh_token)
        now = utc_now_iso()
        new_refresh_token = generate_refresh_token()
        new_expires_at = (
            datetime.now(UTC) + timedelta(days=self._settings.refresh_token_days)
        ).isoformat(timespec="seconds")

        with write_transaction(self.db_path) as conn:
            row = conn.execute(
                """
                SELECT s.id AS sid, s.expires_at, s.revoked_at,
                       u.id AS uid, u.username, u.display_name, u.role, u.is_active
                FROM user_sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.refresh_token_hash = ?
                """,
                (token_hash,),
            ).fetchone()

            if row is None or row["revoked_at"] is not None or int(row["is_active"]) != 1:
                raise UnauthorizedError("Invalid or revoked refresh token.", code="invalid_refresh")
            if str(row["expires_at"]) <= now:
                raise UnauthorizedError("Refresh token expired.", code="refresh_expired")

            updated = conn.execute(
                """
                UPDATE user_sessions
                SET refresh_token_hash = ?, expires_at = ?
                WHERE id = ? AND refresh_token_hash = ? AND revoked_at IS NULL
                """,
                (
                    hash_refresh_token(new_refresh_token),
                    new_expires_at,
                    str(row["sid"]),
                    token_hash,
                ),
            )
            if updated.rowcount != 1:
                raise UnauthorizedError("Refresh token already rotated.", code="invalid_refresh")

            access_token, expires_in = create_access_token(
                user_id=int(row["uid"]),
                session_id=str(row["sid"]),
                role=str(row["role"]),
                username=str(row["username"]),
                display_name=str(row["display_name"]),
                secret=self._settings.jwt_secret,
                ttl_minutes=self._settings.access_token_minutes,
            )
            return TokenResponse(
                access_token=access_token,
                refresh_token=new_refresh_token,
                expires_in=expires_in,
                user=UserOut(
                    id=int(row["uid"]),
                    username=str(row["username"]),
                    display_name=str(row["display_name"]),
                    role=str(row["role"]),  # type: ignore[arg-type]
                ),
            )

    def logout_session(self, session_id: str) -> None:
        now = utc_now_iso()
        with write_transaction(self.db_path) as conn:
            conn.execute(
                "UPDATE user_sessions SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                (now, session_id),
            )

    def update_profile(self, user_id: int, display_name: str) -> UserOut:
        cleaned = _clean_name(display_name, "Display name")
        if len(cleaned) > 100:
            raise InvalidInputError("Display name must be at most 100 characters.")

        with write_transaction(self.db_path) as conn:
            row = conn.execute(
                "SELECT id, username, display_name, role, is_active FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            if row is None or int(row["is_active"]) != 1:
                raise UnauthorizedError("Account is no longer active.", code="session_revoked")
            conn.execute(
                "UPDATE users SET display_name = ? WHERE id = ?",
                (cleaned, user_id),
            )

        return UserOut(
            id=int(row["id"]),
            username=str(row["username"]),
            display_name=cleaned,
            role=str(row["role"]),  # type: ignore[arg-type]
        )

    def change_password(
        self,
        user_id: int,
        session_id: str,
        current_password: str,
        new_password: str,
    ) -> list[str]:
        if len(new_password) < 10:
            raise InvalidInputError("New password must be at least 10 characters.")
        if len(new_password) > 256:
            raise InvalidInputError("New password must be at most 256 characters.")
        if new_password == current_password:
            raise InvalidInputError("New password must differ from current password.")

        now = utc_now_iso()
        with write_transaction(self.db_path) as conn:
            row = conn.execute(
                "SELECT id, password_hash, is_active FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            if row is None or int(row["is_active"]) != 1:
                raise UnauthorizedError("Account is no longer active.", code="session_revoked")

            if not verify_password(str(row["password_hash"]), current_password):
                raise DomainError(
                    "Current password is incorrect.",
                    status_code=400,
                    code="invalid_current_password",
                )

            new_hash = hash_password(new_password)
            conn.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (new_hash, user_id),
            )

            other_rows = conn.execute(
                """
                SELECT id FROM user_sessions
                WHERE user_id = ? AND id != ? AND revoked_at IS NULL
                """,
                (user_id, session_id),
            ).fetchall()
            revoked_ids = [str(r["id"]) for r in other_rows]
            if revoked_ids:
                conn.execute(
                    """
                    UPDATE user_sessions
                    SET revoked_at = ?
                    WHERE user_id = ? AND id != ? AND revoked_at IS NULL
                    """,
                    (now, user_id, session_id),
                )

        return revoked_ids

    def verify_access_token(self, token: str) -> AuthenticatedUser:
        try:
            payload = decode_access_token(token, self._settings.jwt_secret)
        except jwt.InvalidTokenError as exc:
            raise UnauthorizedError(
                "Invalid or expired access token.", code="invalid_token"
            ) from exc

        now = utc_now_iso()
        with read_connection(self.db_path) as conn:
            row = conn.execute(
                """
                SELECT s.id AS sid, s.expires_at, s.revoked_at,
                       u.id AS uid, u.username, u.display_name, u.role, u.is_active
                FROM user_sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.id = ? AND u.id = ?
                """,
                (payload.session_id, payload.user_id),
            ).fetchone()

        if (
            row is None
            or row["revoked_at"] is not None
            or int(row["is_active"]) != 1
            or str(row["expires_at"]) <= now
        ):
            raise UnauthorizedError("Session is no longer active.", code="session_revoked")

        return AuthenticatedUser(
            session_id=str(row["sid"]),
            user=UserOut(
                id=int(row["uid"]),
                username=str(row["username"]),
                display_name=str(row["display_name"]),
                role=str(row["role"]),  # type: ignore[arg-type]
            ),
        )

    def list_sessions(self) -> list[SessionOut]:
        with read_connection(self.db_path) as conn:
            rows = conn.execute(
                """
                SELECT s.id, s.user_id, s.device_label, s.created_at, s.expires_at, s.revoked_at,
                       u.username, u.display_name, u.role
                FROM user_sessions s
                JOIN users u ON u.id = s.user_id
                ORDER BY s.created_at DESC
                """
            ).fetchall()
        return [
            SessionOut(
                id=str(row["id"]),
                user_id=int(row["user_id"]),
                username=str(row["username"]),
                display_name=str(row["display_name"]),
                role=str(row["role"]),  # type: ignore[arg-type]
                device_label=row["device_label"],
                created_at=str(row["created_at"]),
                expires_at=str(row["expires_at"]),
                revoked_at=row["revoked_at"],
            )
            for row in rows
        ]

    def revoke_session(self, session_id: str) -> SessionOut:
        now = utc_now_iso()
        with write_transaction(self.db_path) as conn:
            existing = conn.execute(
                """
                SELECT s.id, s.user_id, s.device_label, s.created_at, s.expires_at, s.revoked_at,
                       u.username, u.display_name, u.role
                FROM user_sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.id = ?
                """,
                (session_id,),
            ).fetchone()
            if existing is None:
                raise NotFoundError("Session not found.")

            revoked_at = existing["revoked_at"] or now
            if existing["revoked_at"] is None:
                conn.execute(
                    "UPDATE user_sessions SET revoked_at = ? WHERE id = ?",
                    (revoked_at, session_id),
                )

        return SessionOut(
            id=str(existing["id"]),
            user_id=int(existing["user_id"]),
            username=str(existing["username"]),
            display_name=str(existing["display_name"]),
            role=str(existing["role"]),  # type: ignore[arg-type]
            device_label=existing["device_label"],
            created_at=str(existing["created_at"]),
            expires_at=str(existing["expires_at"]),
            revoked_at=str(revoked_at),
        )

    def get_catalog(self, role: str) -> CatalogSnapshotOut:
        include_prev = role == "admin"
        with read_connection(self.db_path) as conn:
            sync_row = conn.execute(
                "SELECT current_revision, last_price_update FROM sync_state WHERE id = 1"
            ).fetchone()
            cat_rows = conn.execute(
                """
                SELECT * FROM categories
                WHERE is_active = 1
                ORDER BY sort_order ASC, id ASC
                """
            ).fetchall()
            item_rows = conn.execute(
                """
                SELECT i.*
                FROM items i
                JOIN categories c ON c.id = i.category_id
                WHERE i.is_active = 1 AND c.is_active = 1
                ORDER BY i.category_id ASC, i.sort_order ASC, i.id ASC
                """
            ).fetchall()

        grouped: dict[int, list[ItemOut]] = {}
        for row in item_rows:
            cid = int(row["category_id"])
            grouped.setdefault(cid, []).append(_row_to_item(row, include_previous=include_prev))

        categories = [
            CategoryWithItemsOut(
                id=int(c["id"]),
                name=str(c["name"]),
                sort_order=int(c["sort_order"]),
                version=int(c["version"]),
                updated_at=str(c["updated_at"]),
                items=grouped.get(int(c["id"]), []),
            )
            for c in cat_rows
        ]
        return CatalogSnapshotOut(
            revision=int(sync_row["current_revision"]) if sync_row else 0,
            last_price_update=sync_row["last_price_update"] if sync_row else None,
            server_time=utc_now_iso(),
            categories=categories,
        )

    def get_changes(self, *, since: int, role: str) -> ChangesResponseOut:
        with read_connection(self.db_path) as conn:
            sync_row = conn.execute(
                "SELECT current_revision, last_price_update FROM sync_state WHERE id = 1"
            ).fetchone()
            rows = conn.execute(
                "SELECT * FROM change_events WHERE revision > ? ORDER BY revision ASC",
                (since,),
            ).fetchall()

        events = []
        for row in rows:
            ev = _row_to_event(row)
            ev.payload = sanitize_event_payload(ev.payload, role)
            events.append(ev)

        return ChangesResponseOut(
            current_revision=int(sync_row["current_revision"]) if sync_row else 0,
            last_price_update=sync_row["last_price_update"] if sync_row else None,
            server_time=utc_now_iso(),
            since=since,
            events=events,
        )

    def create_category(
        self,
        req: CategoryCreateRequest,
        actor: UserOut,
    ) -> CategoryMutationOut:
        del actor
        name = _clean_name(req.name, "Main heading name")
        mutation_id = req.mutation_id or str(uuid.uuid4())
        now = utc_now_iso()

        with write_transaction(self.db_path) as conn:
            replay = _find_replayed_event(
                conn,
                mutation_id,
                expected_event_type="category_created",
            )
            if replay is not None:
                return CategoryMutationOut(
                    revision=replay.revision,
                    replayed=True,
                    category=_category_from_payload(replay.payload),
                    event=replay,
                )

            try:
                cur = conn.execute(
                    "INSERT INTO categories (name, sort_order, updated_at) VALUES (?, ?, ?)",
                    (name, req.sort_order, now),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(
                    f"Main heading '{name}' already exists.",
                    code="duplicate_name",
                ) from exc

            cat_id = int(cur.lastrowid)
            category = CategoryOut(
                id=cat_id,
                name=name,
                sort_order=req.sort_order,
                version=1,
                updated_at=now,
            )
            rev = _next_revision(conn, now=now)
            event = _insert_event(
                conn,
                revision=rev,
                event_type="category_created",
                entity_type="category",
                entity_id=cat_id,
                payload=category.model_dump(),
                created_at=now,
                mutation_id=mutation_id,
            )

        return CategoryMutationOut(revision=rev, replayed=False, category=category, event=event)

    def update_category(
        self,
        category_id: int,
        req: CategoryUpdateRequest,
        actor: UserOut,
    ) -> CategoryMutationOut:
        del actor
        if req.name is None and req.sort_order is None:
            raise InvalidInputError("Provide at least one field to update.")
        mutation_id = req.mutation_id or str(uuid.uuid4())
        now = utc_now_iso()

        with write_transaction(self.db_path) as conn:
            replay = _find_replayed_event(
                conn,
                mutation_id,
                expected_event_type="category_updated",
                expected_entity_id=category_id,
            )
            if replay is not None:
                return CategoryMutationOut(
                    revision=replay.revision,
                    replayed=True,
                    category=_category_from_payload(replay.payload),
                    event=replay,
                )

            existing = conn.execute(
                "SELECT * FROM categories WHERE id = ? AND is_active = 1",
                (category_id,),
            ).fetchone()
            if existing is None:
                raise NotFoundError("Main heading not found.")

            current_out = _row_to_category(existing)
            if int(existing["version"]) != req.expected_version:
                raise ConflictError(
                    "Main heading was modified by another session.",
                    code="version_conflict",
                    current=current_out.model_dump(),
                )

            new_name = (
                _clean_name(req.name, "Main heading name")
                if req.name is not None
                else current_out.name
            )
            new_sort = req.sort_order if req.sort_order is not None else current_out.sort_order

            if new_name == current_out.name and new_sort == current_out.sort_order:
                rev_row = conn.execute(
                    "SELECT current_revision FROM sync_state WHERE id = 1"
                ).fetchone()
                return CategoryMutationOut(
                    revision=int(rev_row["current_revision"]),
                    replayed=False,
                    category=current_out,
                    event=None,
                )

            new_version = current_out.version + 1
            try:
                conn.execute(
                    """
                    UPDATE categories
                    SET name = ?, sort_order = ?, version = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (new_name, new_sort, new_version, now, category_id),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(
                    f"Main heading '{new_name}' already exists.",
                    code="duplicate_name",
                ) from exc

            updated_out = CategoryOut(
                id=category_id,
                name=new_name,
                sort_order=new_sort,
                version=new_version,
                updated_at=now,
            )
            rev = _next_revision(conn, now=now)
            event = _insert_event(
                conn,
                revision=rev,
                event_type="category_updated",
                entity_type="category",
                entity_id=category_id,
                payload=updated_out.model_dump(),
                created_at=now,
                mutation_id=mutation_id,
            )

        return CategoryMutationOut(revision=rev, replayed=False, category=updated_out, event=event)

    def delete_category(
        self,
        category_id: int,
        *,
        expected_version: int,
        mutation_id: str | None,
        actor: UserOut,
    ) -> CategoryDeleteOut:
        mut_id = mutation_id or str(uuid.uuid4())
        now = utc_now_iso()

        with write_transaction(self.db_path) as conn:
            replay = _find_replayed_event(
                conn,
                mut_id,
                expected_event_type="category_deleted",
                expected_entity_id=category_id,
            )
            if replay is not None:
                return CategoryDeleteOut(
                    revision=replay.revision,
                    replayed=True,
                    deleted_category_id=int(replay.payload["id"]),
                    deleted_item_ids=[int(x) for x in replay.payload.get("deleted_item_ids", [])],
                    event=replay,
                )

            existing = conn.execute(
                "SELECT * FROM categories WHERE id = ? AND is_active = 1",
                (category_id,),
            ).fetchone()
            if existing is None:
                raise NotFoundError("Main heading not found.")

            current_out = _row_to_category(existing)
            if int(existing["version"]) != expected_version:
                raise ConflictError(
                    "Main heading was modified by another session.",
                    code="version_conflict",
                    current=current_out.model_dump(),
                )

            child_rows = conn.execute(
                "SELECT id FROM items WHERE category_id = ? AND is_active = 1",
                (category_id,),
            ).fetchall()
            deleted_item_ids = [int(r["id"]) for r in child_rows]

            conn.execute(
                """
                UPDATE categories
                SET is_active = 0, version = version + 1, updated_at = ?, deleted_at = ?
                WHERE id = ?
                """,
                (now, now, category_id),
            )
            if deleted_item_ids:
                conn.execute(
                    """
                    UPDATE items
                    SET is_active = 0, version = version + 1,
                        updated_at = ?, updated_by = ?, deleted_at = ?
                    WHERE category_id = ? AND is_active = 1
                    """,
                    (now, actor.id, now, category_id),
                )

            rev = _next_revision(conn, now=now)
            event = _insert_event(
                conn,
                revision=rev,
                event_type="category_deleted",
                entity_type="category",
                entity_id=category_id,
                payload={
                    "id": category_id,
                    "name": current_out.name,
                    "deleted_item_ids": deleted_item_ids,
                },
                created_at=now,
                mutation_id=mut_id,
            )

        return CategoryDeleteOut(
            revision=rev,
            replayed=False,
            deleted_category_id=category_id,
            deleted_item_ids=deleted_item_ids,
            event=event,
        )

    def create_item(self, req: ItemCreateRequest, actor: UserOut) -> ItemMutationOut:
        name = _clean_name(req.name, "Subheading name")
        price_paise = _resolve_price_paise(
            price=req.price,
            price_paise=req.price_paise,
            max_price_paise=self._settings.max_price_paise,
        )
        mutation_id = req.mutation_id or str(uuid.uuid4())
        now = utc_now_iso()

        with write_transaction(self.db_path) as conn:
            replay = _find_replayed_event(
                conn,
                mutation_id,
                expected_event_type="item_created",
            )
            if replay is not None:
                return ItemMutationOut(
                    revision=replay.revision,
                    replayed=True,
                    item=_item_from_payload(replay.payload),
                    event=replay,
                )

            cat_row = conn.execute(
                "SELECT id, name FROM categories WHERE id = ? AND is_active = 1",
                (req.category_id,),
            ).fetchone()
            if cat_row is None:
                raise NotFoundError("Main heading not found.")

            try:
                cur = conn.execute(
                    """
                    INSERT INTO items
                        (category_id, name, current_price_paise, previous_price_paise,
                         sort_order, price_updated_at, updated_at, updated_by)
                    VALUES (?, ?, ?, NULL, ?, ?, ?, ?)
                    """,
                    (req.category_id, name, price_paise, req.sort_order, now, now, actor.id),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(
                    f"Subheading '{name}' already exists under '{cat_row['name']}'.",
                    code="duplicate_name",
                ) from exc

            item_id = int(cur.lastrowid)
            item_out = ItemOut(
                id=item_id,
                category_id=req.category_id,
                name=name,
                current_price_paise=price_paise,
                current_price_formatted=format_inr(price_paise),
                previous_price_paise=None,
                previous_price_formatted=None,
                sort_order=req.sort_order,
                version=1,
                price_updated_at=now,
                updated_at=now,
                updated_by=actor.id,
            )
            rev = _next_revision(conn, now=now, update_price_timestamp=True)
            conn.execute(
                """
                INSERT INTO price_history
                    (item_id, category_name_snapshot, item_name_snapshot,
                     previous_price_paise, new_price_paise,
                     changed_by_user_id, changed_by_name, changed_at, revision, mutation_id)
                VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item_id,
                    str(cat_row["name"]),
                    name,
                    price_paise,
                    actor.id,
                    actor.display_name,
                    now,
                    rev,
                    mutation_id,
                ),
            )
            event = _insert_event(
                conn,
                revision=rev,
                event_type="item_created",
                entity_type="item",
                entity_id=item_id,
                payload=item_out.model_dump(),
                created_at=now,
                mutation_id=mutation_id,
            )

        return ItemMutationOut(revision=rev, replayed=False, item=item_out, event=event)

    def update_item(
        self,
        item_id: int,
        req: ItemUpdateRequest,
        actor: UserOut,
    ) -> ItemMutationOut:
        if req.name is None and req.category_id is None and req.sort_order is None:
            raise InvalidInputError("Provide at least one field to update.")
        mutation_id = req.mutation_id or str(uuid.uuid4())
        now = utc_now_iso()

        with write_transaction(self.db_path) as conn:
            replay = _find_replayed_event(
                conn,
                mutation_id,
                expected_event_type="item_updated",
                expected_entity_id=item_id,
            )
            if replay is not None:
                return ItemMutationOut(
                    revision=replay.revision,
                    replayed=True,
                    item=_item_from_payload(replay.payload),
                    event=replay,
                )

            existing = conn.execute(
                """
                SELECT i.*
                FROM items i
                JOIN categories c ON c.id = i.category_id
                WHERE i.id = ? AND i.is_active = 1 AND c.is_active = 1
                """,
                (item_id,),
            ).fetchone()
            if existing is None:
                raise NotFoundError("Subheading not found.")

            current_out = _row_to_item(existing, include_previous=True)
            if int(existing["version"]) != req.expected_version:
                raise ConflictError(
                    "Subheading was modified by another session.",
                    code="version_conflict",
                    current=current_out.model_dump(),
                )

            new_name = (
                _clean_name(req.name, "Subheading name")
                if req.name is not None
                else current_out.name
            )
            new_cat_id = req.category_id if req.category_id is not None else current_out.category_id
            new_sort = req.sort_order if req.sort_order is not None else current_out.sort_order

            if (
                new_name == current_out.name
                and new_cat_id == current_out.category_id
                and new_sort == current_out.sort_order
            ):
                rev_row = conn.execute(
                    "SELECT current_revision FROM sync_state WHERE id = 1"
                ).fetchone()
                return ItemMutationOut(
                    revision=int(rev_row["current_revision"]),
                    replayed=False,
                    item=current_out,
                    event=None,
                )

            target_cat = conn.execute(
                "SELECT id, name FROM categories WHERE id = ? AND is_active = 1",
                (new_cat_id,),
            ).fetchone()
            if target_cat is None:
                raise NotFoundError("Target main heading not found.")

            new_version = current_out.version + 1
            try:
                conn.execute(
                    """
                    UPDATE items
                    SET category_id = ?, name = ?, sort_order = ?,
                        version = ?, updated_at = ?, updated_by = ?
                    WHERE id = ?
                    """,
                    (new_cat_id, new_name, new_sort, new_version, now, actor.id, item_id),
                )
            except sqlite3.IntegrityError as exc:
                raise ConflictError(
                    f"Subheading '{new_name}' already exists under '{target_cat['name']}'.",
                    code="duplicate_name",
                ) from exc

            updated_out = current_out.model_copy(
                update={
                    "category_id": new_cat_id,
                    "name": new_name,
                    "sort_order": new_sort,
                    "version": new_version,
                    "updated_at": now,
                    "updated_by": actor.id,
                }
            )
            rev = _next_revision(conn, now=now)
            event = _insert_event(
                conn,
                revision=rev,
                event_type="item_updated",
                entity_type="item",
                entity_id=item_id,
                payload=updated_out.model_dump(),
                created_at=now,
                mutation_id=mutation_id,
            )

        return ItemMutationOut(revision=rev, replayed=False, item=updated_out, event=event)

    def update_item_price(
        self,
        item_id: int,
        req: PriceUpdateRequest,
        actor: UserOut,
    ) -> ItemMutationOut:
        new_price_paise = _resolve_price_paise(
            price=req.price,
            price_paise=req.price_paise,
            max_price_paise=self._settings.max_price_paise,
        )
        mutation_id = req.mutation_id or str(uuid.uuid4())
        now = utc_now_iso()

        with write_transaction(self.db_path) as conn:
            replay = _find_replayed_event(
                conn,
                mutation_id,
                expected_event_type="price_updated",
                expected_entity_id=item_id,
            )
            if replay is not None:
                return ItemMutationOut(
                    revision=replay.revision,
                    replayed=True,
                    item=_item_from_payload(replay.payload),
                    event=replay,
                )

            existing = conn.execute(
                """
                SELECT i.*, c.name AS category_name
                FROM items i
                JOIN categories c ON c.id = i.category_id
                WHERE i.id = ? AND i.is_active = 1 AND c.is_active = 1
                """,
                (item_id,),
            ).fetchone()
            if existing is None:
                raise NotFoundError("Subheading not found.")

            current_out = _row_to_item(existing, include_previous=True)
            if int(existing["version"]) != req.expected_version:
                raise ConflictError(
                    "Price was updated by another session. Review the latest rate before retrying.",
                    code="version_conflict",
                    current=current_out.model_dump(),
                )

            if new_price_paise == current_out.current_price_paise:
                rev_row = conn.execute(
                    "SELECT current_revision FROM sync_state WHERE id = 1"
                ).fetchone()
                return ItemMutationOut(
                    revision=int(rev_row["current_revision"]),
                    replayed=False,
                    item=current_out,
                    event=None,
                )

            prev_price_paise = current_out.current_price_paise
            new_version = current_out.version + 1
            conn.execute(
                """
                UPDATE items
                SET current_price_paise = ?, previous_price_paise = ?,
                    version = ?, price_updated_at = ?, updated_at = ?, updated_by = ?
                WHERE id = ?
                """,
                (new_price_paise, prev_price_paise, new_version, now, now, actor.id, item_id),
            )
            updated_out = ItemOut(
                id=item_id,
                category_id=current_out.category_id,
                name=current_out.name,
                current_price_paise=new_price_paise,
                current_price_formatted=format_inr(new_price_paise),
                previous_price_paise=prev_price_paise,
                previous_price_formatted=format_inr(prev_price_paise),
                sort_order=current_out.sort_order,
                version=new_version,
                price_updated_at=now,
                updated_at=now,
                updated_by=actor.id,
            )
            rev = _next_revision(conn, now=now, update_price_timestamp=True)
            conn.execute(
                """
                INSERT INTO price_history
                    (item_id, category_name_snapshot, item_name_snapshot,
                     previous_price_paise, new_price_paise,
                     changed_by_user_id, changed_by_name, changed_at, revision, mutation_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item_id,
                    str(existing["category_name"]),
                    current_out.name,
                    prev_price_paise,
                    new_price_paise,
                    actor.id,
                    actor.display_name,
                    now,
                    rev,
                    mutation_id,
                ),
            )
            event = _insert_event(
                conn,
                revision=rev,
                event_type="price_updated",
                entity_type="item",
                entity_id=item_id,
                payload=updated_out.model_dump(),
                created_at=now,
                mutation_id=mutation_id,
            )

        return ItemMutationOut(revision=rev, replayed=False, item=updated_out, event=event)

    def delete_item(
        self,
        item_id: int,
        *,
        expected_version: int,
        mutation_id: str | None,
        actor: UserOut,
    ) -> ItemDeleteOut:
        mut_id = mutation_id or str(uuid.uuid4())
        now = utc_now_iso()

        with write_transaction(self.db_path) as conn:
            replay = _find_replayed_event(
                conn,
                mut_id,
                expected_event_type="item_deleted",
                expected_entity_id=item_id,
            )
            if replay is not None:
                return ItemDeleteOut(
                    revision=replay.revision,
                    replayed=True,
                    deleted_item_id=int(replay.payload["id"]),
                    event=replay,
                )

            existing = conn.execute(
                "SELECT * FROM items WHERE id = ? AND is_active = 1",
                (item_id,),
            ).fetchone()
            if existing is None:
                raise NotFoundError("Subheading not found.")

            current_out = _row_to_item(existing, include_previous=True)
            if int(existing["version"]) != expected_version:
                raise ConflictError(
                    "Subheading was modified by another session.",
                    code="version_conflict",
                    current=current_out.model_dump(),
                )

            conn.execute(
                """
                UPDATE items
                SET is_active = 0, version = version + 1,
                    updated_at = ?, updated_by = ?, deleted_at = ?
                WHERE id = ?
                """,
                (now, actor.id, now, item_id),
            )
            rev = _next_revision(conn, now=now)
            event = _insert_event(
                conn,
                revision=rev,
                event_type="item_deleted",
                entity_type="item",
                entity_id=item_id,
                payload={
                    "id": item_id,
                    "category_id": current_out.category_id,
                    "name": current_out.name,
                },
                created_at=now,
                mutation_id=mut_id,
            )

        return ItemDeleteOut(
            revision=rev,
            replayed=False,
            deleted_item_id=item_id,
            event=event,
        )

    def get_history(
        self,
        *,
        category_id: int | None = None,
        item_id: int | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> HistoryResponseOut:
        clauses: list[str] = []
        params: list[Any] = []
        if category_id is not None:
            clauses.append("i.category_id = ?")
            params.append(category_id)
        if item_id is not None:
            clauses.append("ph.item_id = ?")
            params.append(item_id)
        if since:
            clauses.append("ph.changed_at >= ?")
            params.append(since)
        if until:
            clauses.append("ph.changed_at <= ?")
            params.append(until)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with read_connection(self.db_path) as conn:
            total = int(
                conn.execute(
                    f"""
                    SELECT COUNT(*)
                    FROM price_history ph
                    JOIN items i ON i.id = ph.item_id
                    {where_sql}
                    """,
                    params,
                ).fetchone()[0]
            )
            rows = conn.execute(
                f"""
                SELECT ph.*
                FROM price_history ph
                JOIN items i ON i.id = ph.item_id
                {where_sql}
                ORDER BY ph.revision DESC
                LIMIT ? OFFSET ?
                """,
                [*params, limit, offset],
            ).fetchall()

        entries = []
        for row in rows:
            prev_raw = row["previous_price_paise"]
            prev_paise = int(prev_raw) if prev_raw is not None else None
            new_paise = int(row["new_price_paise"])
            entries.append(
                PriceHistoryOut(
                    id=int(row["id"]),
                    item_id=int(row["item_id"]),
                    category_name=str(row["category_name_snapshot"]),
                    item_name=str(row["item_name_snapshot"]),
                    previous_price_paise=prev_paise,
                    previous_price_formatted=(
                        format_inr(prev_paise) if prev_paise is not None else None
                    ),
                    new_price_paise=new_paise,
                    new_price_formatted=format_inr(new_paise),
                    diff_paise=(new_paise - prev_paise) if prev_paise is not None else None,
                    changed_by_user_id=int(row["changed_by_user_id"]),
                    changed_by_name=str(row["changed_by_name"]),
                    changed_at=str(row["changed_at"]),
                    revision=int(row["revision"]),
                )
            )
        return HistoryResponseOut(total=total, limit=limit, offset=offset, entries=entries)
