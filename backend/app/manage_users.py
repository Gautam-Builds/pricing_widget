from __future__ import annotations

import argparse
import getpass
import os
import secrets
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from backend.app.database import init_db, read_connection, utc_now_iso, write_transaction
from backend.app.security import hash_password

MIN_PASSWORD_LENGTH = 10
MAX_PASSWORD_LENGTH = 256
MAX_USERNAME_LENGTH = 64
MAX_DISPLAY_NAME_LENGTH = 100


class UserManagementError(Exception):
    """Raised when a user-management operation fails validation or lookup."""


@dataclass(frozen=True)
class UserSummary:
    id: int
    username: str
    display_name: str
    role: str
    is_active: bool
    active_sessions: int
    last_login_at: str | None


@dataclass(frozen=True)
class AddViewerResult:
    user: UserSummary
    password: str
    password_generated: bool


@dataclass(frozen=True)
class ResetPasswordResult:
    username: str
    role: str
    password: str
    password_generated: bool
    revoked_sessions: int


@dataclass(frozen=True)
class StatusChangeResult:
    username: str
    role: str
    is_active: bool
    changed: bool
    revoked_sessions: int


@dataclass(frozen=True)
class RevokeSessionsResult:
    target: str
    revoked_count: int


def _clean_username(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        raise UserManagementError("Username cannot be empty.")
    if len(cleaned) > MAX_USERNAME_LENGTH:
        raise UserManagementError(f"Username must be at most {MAX_USERNAME_LENGTH} characters.")
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise UserManagementError("Username cannot contain whitespace or control characters.")
    return cleaned


def _clean_display_name(raw: str | None, fallback: str) -> str:
    if raw is None:
        return fallback
    cleaned = raw.strip()
    if not cleaned:
        raise UserManagementError("Display name cannot be empty.")
    if len(cleaned) > MAX_DISPLAY_NAME_LENGTH:
        raise UserManagementError(
            f"Display name must be at most {MAX_DISPLAY_NAME_LENGTH} characters."
        )
    return cleaned


def _validate_password(raw: str) -> str:
    if not raw:
        raise UserManagementError("Password cannot be empty.")
    if len(raw) < MIN_PASSWORD_LENGTH:
        raise UserManagementError(
            f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
        )
    if len(raw) > MAX_PASSWORD_LENGTH:
        raise UserManagementError(
            f"Password must be at most {MAX_PASSWORD_LENGTH} characters."
        )
    return raw


def _find_user(conn: sqlite3.Connection, username: str) -> sqlite3.Row:
    cleaned = _clean_username(username)
    row = conn.execute(
        "SELECT * FROM users WHERE username = ?",
        (cleaned,),
    ).fetchone()
    if row is None:
        raise UserManagementError(f"User '{cleaned}' not found.")
    return row


def _revoke_all_user_sessions(conn: sqlite3.Connection, user_id: int, now: str) -> int:
    cur = conn.execute(
        """
        UPDATE user_sessions
        SET revoked_at = ?
        WHERE user_id = ? AND revoked_at IS NULL
        """,
        (now, user_id),
    )
    return int(cur.rowcount)


def list_users(db_path: Path) -> list[UserSummary]:
    init_db(db_path)
    now = utc_now_iso()
    with read_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT
                u.id,
                u.username,
                u.display_name,
                u.role,
                u.is_active,
                u.last_login_at,
                COUNT(s.id) AS active_sessions
            FROM users u
            LEFT JOIN user_sessions s
                ON s.user_id = u.id
                AND s.revoked_at IS NULL
                AND s.expires_at > ?
            GROUP BY u.id
            ORDER BY
                CASE u.role WHEN 'admin' THEN 0 ELSE 1 END,
                u.username COLLATE NOCASE ASC
            """,
            (now,),
        ).fetchall()

    return [
        UserSummary(
            id=int(row["id"]),
            username=str(row["username"]),
            display_name=str(row["display_name"]),
            role=str(row["role"]),
            is_active=bool(row["is_active"]),
            active_sessions=int(row["active_sessions"]),
            last_login_at=row["last_login_at"],
        )
        for row in rows
    ]


def _add_user(
    db_path: Path,
    username: str,
    *,
    role: str,
    display_name: str | None = None,
    password: str | None = None,
) -> AddViewerResult:
    init_db(db_path)
    cleaned_user = _clean_username(username)
    cleaned_display = _clean_display_name(display_name, fallback=cleaned_user)
    generated = password is None
    plain_pw = secrets.token_urlsafe(12) if generated else _validate_password(password)
    pw_hash = hash_password(plain_pw)
    now = utc_now_iso()

    with write_transaction(db_path) as conn:
        try:
            cur = conn.execute(
                """
                INSERT INTO users (username, display_name, password_hash, role, is_active, created_at)
                VALUES (?, ?, ?, ?, 1, ?)
                """,
                (cleaned_user, cleaned_display, pw_hash, role, now),
            )
        except sqlite3.IntegrityError as exc:
            raise UserManagementError(f"User '{cleaned_user}' already exists.") from exc
        user_id = int(cur.lastrowid)

    return AddViewerResult(
        user=UserSummary(
            id=user_id,
            username=cleaned_user,
            display_name=cleaned_display,
            role=role,
            is_active=True,
            active_sessions=0,
            last_login_at=None,
        ),
        password=plain_pw,
        password_generated=generated,
    )


def add_viewer(
    db_path: Path,
    username: str,
    *,
    display_name: str | None = None,
    password: str | None = None,
) -> AddViewerResult:
    return _add_user(
        db_path,
        username,
        role="viewer",
        display_name=display_name,
        password=password,
    )


def add_editor(
    db_path: Path,
    username: str,
    *,
    display_name: str | None = None,
    password: str | None = None,
) -> AddViewerResult:
    """Create a named editor (role='admin') so every price change is individually audited."""
    return _add_user(
        db_path,
        username,
        role="admin",
        display_name=display_name,
        password=password,
    )

def reset_password(
    db_path: Path,
    username: str,
    *,
    password: str | None = None,
    revoke_sessions: bool = True,
) -> ResetPasswordResult:
    init_db(db_path)
    generated = password is None
    plain_pw = secrets.token_urlsafe(12) if generated else _validate_password(password)
    pw_hash = hash_password(plain_pw)
    now = utc_now_iso()

    with write_transaction(db_path) as conn:
        row = _find_user(conn, username)
        conn.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (pw_hash, int(row["id"])),
        )
        revoked = _revoke_all_user_sessions(conn, int(row["id"]), now) if revoke_sessions else 0

    return ResetPasswordResult(
        username=str(row["username"]),
        role=str(row["role"]),
        password=plain_pw,
        password_generated=generated,
        revoked_sessions=revoked,
    )


def deactivate_viewer(db_path: Path, username: str) -> StatusChangeResult:
    init_db(db_path)
    now = utc_now_iso()

    with write_transaction(db_path) as conn:
        row = _find_user(conn, username)
        if str(row["role"]) != "viewer":
            raise UserManagementError(
                f"Refusing to deactivate administrator account '{row['username']}'."
            )
        cur = conn.execute(
            "UPDATE users SET is_active = 0 WHERE id = ? AND is_active = 1",
            (int(row["id"]),),
        )
        changed = cur.rowcount == 1
        revoked = _revoke_all_user_sessions(conn, int(row["id"]), now)

    return StatusChangeResult(
        username=str(row["username"]),
        role="viewer",
        is_active=False,
        changed=changed,
        revoked_sessions=revoked,
    )


def reactivate_viewer(db_path: Path, username: str) -> StatusChangeResult:
    init_db(db_path)

    with write_transaction(db_path) as conn:
        row = _find_user(conn, username)
        if str(row["role"]) != "viewer":
            raise UserManagementError(
                f"Only viewer accounts can be reactivated ('{row['username']}' is admin)."
            )
        cur = conn.execute(
            "UPDATE users SET is_active = 1 WHERE id = ? AND is_active = 0",
            (int(row["id"]),),
        )
        changed = cur.rowcount == 1

    return StatusChangeResult(
        username=str(row["username"]),
        role="viewer",
        is_active=True,
        changed=changed,
        revoked_sessions=0,
    )


def revoke_user_sessions(db_path: Path, username: str) -> RevokeSessionsResult:
    init_db(db_path)
    now = utc_now_iso()

    with write_transaction(db_path) as conn:
        row = _find_user(conn, username)
        revoked = _revoke_all_user_sessions(conn, int(row["id"]), now)

    return RevokeSessionsResult(target=str(row["username"]), revoked_count=revoked)


def revoke_session_by_id(db_path: Path, session_id: str) -> RevokeSessionsResult:
    init_db(db_path)
    cleaned_id = session_id.strip()
    if not cleaned_id:
        raise UserManagementError("Session ID cannot be empty.")
    now = utc_now_iso()

    with write_transaction(db_path) as conn:
        row = conn.execute(
            "SELECT id, revoked_at FROM user_sessions WHERE id = ?",
            (cleaned_id,),
        ).fetchone()
        if row is None:
            raise UserManagementError(f"Session '{cleaned_id}' not found.")

        if row["revoked_at"] is not None:
            return RevokeSessionsResult(target=cleaned_id, revoked_count=0)

        cur = conn.execute(
            "UPDATE user_sessions SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
            (now, cleaned_id),
        )

    return RevokeSessionsResult(target=cleaned_id, revoked_count=int(cur.rowcount))


def _read_password_input(*, prompt: bool, password_stdin: bool) -> str | None:
    if prompt:
        first = getpass.getpass("New password: ")
        second = getpass.getpass("Confirm password: ")
        if first != second:
            raise UserManagementError("Passwords do not match.")
        return first
    if password_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    return None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage viewer/admin passwords, account status, and sessions.",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=Path(os.getenv("PRICING_DB_PATH", "data/pricing.db")),
        help="Path to SQLite database file (defaults to PRICING_DB_PATH or data/pricing.db).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="List all accounts and active session counts.")

    add_p = sub.add_parser("add-viewer", help="Create a new viewer account.")
    add_p.add_argument("username", help="Unique login name for the viewer.")
    add_p.add_argument("--display-name", default=None, help="Friendly name shown in logs.")
    add_pw = add_p.add_mutually_exclusive_group()
    add_pw.add_argument("--prompt", action="store_true", help="Prompt interactively for password.")
    add_pw.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read password from first line of stdin.",
    )

    ed_p = sub.add_parser("add-editor", help="Create a named editor account (role=admin).")
    ed_p.add_argument("username", help="Unique login name for the editor.")
    ed_p.add_argument("--display-name", default=None, help="Full name recorded in price history.")
    ed_pw = ed_p.add_mutually_exclusive_group()
    ed_pw.add_argument("--prompt", action="store_true", help="Prompt interactively for password.")
    ed_pw.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read password from first line of stdin.",
    )

    reset_p = sub.add_parser("reset-password", help="Reset password for any user account.")
    reset_p.add_argument("username", help="Username whose password will be reset.")
    reset_pw = reset_p.add_mutually_exclusive_group()
    reset_pw.add_argument(
        "--prompt",
        action="store_true",
        help="Prompt interactively for password.",
    )
    reset_pw.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read password from first line of stdin.",
    )
    reset_p.add_argument(
        "--keep-sessions",
        action="store_true",
        help="Do not revoke existing active sessions for this user.",
    )

    deact_p = sub.add_parser("deactivate", help="Deactivate a viewer account and revoke sessions.")
    deact_p.add_argument("username", help="Viewer username to deactivate.")

    react_p = sub.add_parser("reactivate", help="Reactivate a deactivated viewer account.")
    react_p.add_argument("username", help="Viewer username to reactivate.")

    rev_p = sub.add_parser("revoke-sessions", help="Revoke sessions for a user or session ID.")
    rev_target = rev_p.add_mutually_exclusive_group(required=True)
    rev_target.add_argument("--username", help="Revoke all sessions for this username.")
    rev_target.add_argument("--session-id", help="Revoke a single session by UUID.")

    return parser


def _print_ws_note(revoked_count: int) -> None:
    if revoked_count > 0:
        print(
            "Note: REST calls, token refreshes, and new WebSockets are blocked immediately; "
            "already-open WebSockets disconnect on reconnect/restart or via the admin revoke API."
        )


def main(argv: Sequence[str] | None = None) -> int:
    load_dotenv()
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "list":
            users = list_users(args.db)
            if not users:
                print("No users found.")
                return 0
            print(f"{'USERNAME':<16} {'ROLE':<7} {'STATUS':<9} {'SESSIONS':<8} DISPLAY NAME")
            for user in users:
                status = "active" if user.is_active else "inactive"
                print(
                    f"{user.username:<16} {user.role:<7} {status:<9} "
                    f"{user.active_sessions:<8} {user.display_name}"
                )
            return 0

        if args.command == "add-viewer":
            raw_pw = _read_password_input(
                prompt=args.prompt,
                password_stdin=args.password_stdin,
            )
            res = add_viewer(
                args.db,
                args.username,
                display_name=args.display_name,
                password=raw_pw,
            )
            print(f"Added viewer '{res.user.username}' ({res.user.display_name}).")
            if res.password_generated:
                print(f"Generated password (save now; shown only once): {res.password}")
            return 0

        if args.command == "add-editor":
            raw_pw = _read_password_input(
                prompt=args.prompt,
                password_stdin=args.password_stdin,
            )
            res = add_editor(
                args.db,
                args.username,
                display_name=args.display_name,
                password=raw_pw,
            )
            print(f"Added editor '{res.user.username}' ({res.user.display_name}).")
            if res.password_generated:
                print(f"Generated password (save now; shown only once): {res.password}")
            return 0

        if args.command == "reset-password":
            raw_pw = _read_password_input(
                prompt=args.prompt,
                password_stdin=args.password_stdin,
            )
            res = reset_password(
                args.db,
                args.username,
                password=raw_pw,
                revoke_sessions=not args.keep_sessions,
            )
            print(
                f"Password reset for '{res.username}' [{res.role}]. "
                f"Revoked sessions: {res.revoked_sessions}."
            )
            if res.password_generated:
                print(f"Generated password (save now; shown only once): {res.password}")
            _print_ws_note(res.revoked_sessions)
            return 0

        if args.command == "deactivate":
            res = deactivate_viewer(args.db, args.username)
            state_msg = "Deactivated" if res.changed else "Already inactive:"
            print(
                f"{state_msg} '{res.username}'. Revoked sessions: {res.revoked_sessions}."
            )
            _print_ws_note(res.revoked_sessions)
            return 0

        if args.command == "reactivate":
            res = reactivate_viewer(args.db, args.username)
            state_msg = "Reactivated" if res.changed else "Already active:"
            print(f"{state_msg} '{res.username}'. Previous sessions remain revoked.")
            return 0

        if args.command == "revoke-sessions":
            if args.username is not None:
                res = revoke_user_sessions(args.db, args.username)
                print(f"Revoked {res.revoked_count} session(s) for '{res.target}'.")
            else:
                res = revoke_session_by_id(args.db, args.session_id)
                print(f"Revoked {res.revoked_count} session(s) for session '{res.target}'.")
            _print_ws_note(res.revoked_count)
            return 0

    except UserManagementError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())