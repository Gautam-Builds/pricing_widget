from __future__ import annotations

import getpass
import io
from pathlib import Path

import pytest

from backend.app.database import read_connection
from backend.app.manage_users import (
    UserManagementError,
    add_viewer,
    deactivate_viewer,
    list_users,
    main,
    reactivate_viewer,
    reset_password,
    revoke_session_by_id,
    revoke_user_sessions,
)
from backend.app.security import verify_password
from tests.conftest import ApiEnv


def test_add_viewer_creates_account_with_viewer_role_and_rbac(
    api_env: ApiEnv,
    temp_db: Path,
) -> None:
    res = add_viewer(temp_db, "  viewer7  ", display_name="  Sales Desk 7  ")
    assert res.user.username == "viewer7"
    assert res.user.display_name == "Sales Desk 7"
    assert res.user.role == "viewer"
    assert res.user.is_active is True
    assert res.password_generated is True
    assert len(res.password) >= 12

    # Can log in and read catalog, cannot mutate prices
    login = api_env.client.post(
        "/api/auth/login",
        json={"username": "viewer7", "password": res.password},
    )
    assert login.status_code == 200
    assert login.json()["user"]["role"] == "viewer"
    hdr = {"Authorization": f"Bearer {login.json()['access_token']}"}
    assert api_env.client.get("/api/catalog", headers=hdr).status_code == 200
    assert api_env.client.post("/api/categories", headers=hdr, json={"name": "Nope"}).status_code == 403


def test_add_viewer_rejects_duplicate_and_invalid_inputs(temp_db: Path) -> None:
    add_viewer(temp_db, "sales_a")

    with pytest.raises(UserManagementError, match="already exists"):
        add_viewer(temp_db, "SALES_A")

    with pytest.raises(UserManagementError, match="empty"):
        add_viewer(temp_db, "   ")

    with pytest.raises(UserManagementError, match="whitespace"):
        add_viewer(temp_db, "bad name")

    with pytest.raises(UserManagementError, match="at least 10"):
        add_viewer(temp_db, "sales_b", password="short")

    with pytest.raises(UserManagementError, match="empty"):
        add_viewer(temp_db, "sales_c", display_name="  ")


def test_reset_password_updates_hash_and_revokes_existing_sessions(
    api_env: ApiEnv,
    temp_db: Path,
) -> None:
    old_tokens = api_env.login_tokens("viewer1", device_label="PC 1")
    api_env.login_tokens("viewer1", device_label="PC 2")
    old_hdr = {"Authorization": f"Bearer {old_tokens['access_token']}"}

    res = reset_password(temp_db, "VIEWER1")
    assert res.username == "viewer1"
    assert res.role == "viewer"
    assert res.password_generated is True
    assert res.revoked_sessions == 2

    # Old access, refresh, and password stop working
    assert api_env.client.get("/api/catalog", headers=old_hdr).status_code == 401
    assert (
        api_env.client.post(
            "/api/auth/refresh",
            json={"refresh_token": old_tokens["refresh_token"]},
        ).status_code
        == 401
    )
    assert (
        api_env.client.post(
            "/api/auth/login",
            json={"username": "viewer1", "password": api_env.credentials["viewer1"]},
        ).status_code
        == 401
    )

    # New password works
    new_login = api_env.client.post(
        "/api/auth/login",
        json={"username": "viewer1", "password": res.password},
    )
    assert new_login.status_code == 200


def test_reset_password_for_admin_with_keep_sessions(
    api_env: ApiEnv,
    temp_db: Path,
) -> None:
    admin_tokens = api_env.login_tokens("admin")
    admin_hdr = {"Authorization": f"Bearer {admin_tokens['access_token']}"}

    res = reset_password(
        temp_db,
        "admin",
        password="NewAdminPass#2026",
        revoke_sessions=False,
    )
    assert res.role == "admin"
    assert res.password_generated is False
    assert res.revoked_sessions == 0

    assert api_env.client.get("/api/auth/me", headers=admin_hdr).status_code == 200
    with read_connection(temp_db) as conn:
        pw_hash = conn.execute(
            "SELECT password_hash FROM users WHERE username = 'admin'"
        ).fetchone()[0]
    assert verify_password(str(pw_hash), "NewAdminPass#2026")


def test_deactivate_and_reactivate_viewer_lifecycle(
    api_env: ApiEnv,
    temp_db: Path,
) -> None:
    v2_tokens = api_env.login_tokens("viewer2", device_label="Sales PC 2")
    v2_hdr = {"Authorization": f"Bearer {v2_tokens['access_token']}"}

    deact = deactivate_viewer(temp_db, "viewer2")
    assert deact.changed is True
    assert deact.is_active is False
    assert deact.revoked_sessions == 1

    # Running deactivate twice is idempotent
    deact_again = deactivate_viewer(temp_db, "viewer2")
    assert deact_again.changed is False
    assert deact_again.revoked_sessions == 0

    # Blocked from API, refresh, and fresh login while inactive
    assert api_env.client.get("/api/catalog", headers=v2_hdr).status_code == 401
    assert (
        api_env.client.post(
            "/api/auth/refresh",
            json={"refresh_token": v2_tokens["refresh_token"]},
        ).status_code
        == 401
    )
    assert (
        api_env.client.post(
            "/api/auth/login",
            json={"username": "viewer2", "password": api_env.credentials["viewer2"]},
        ).status_code
        == 401
    )

    # Reactivating restores login, but prior revoked session stays dead
    react = reactivate_viewer(temp_db, "viewer2")
    assert react.changed is True
    assert react.is_active is True
    assert reactivate_viewer(temp_db, "viewer2").changed is False

    assert api_env.client.get("/api/catalog", headers=v2_hdr).status_code == 401
    fresh = api_env.client.post(
        "/api/auth/login",
        json={"username": "viewer2", "password": api_env.credentials["viewer2"]},
    )
    assert fresh.status_code == 200


def test_refuses_to_deactivate_or_reactivate_admin(api_env: ApiEnv, temp_db: Path) -> None:
    del api_env
    with pytest.raises(UserManagementError, match="administrator"):
        deactivate_viewer(temp_db, "admin")

    with pytest.raises(UserManagementError, match="viewer accounts"):
        reactivate_viewer(temp_db, "admin")


def test_revoke_sessions_by_user_and_by_session_id(
    api_env: ApiEnv,
    temp_db: Path,
) -> None:
    admin_hdr = api_env.auth_header("admin")
    v3_a = api_env.login_tokens("viewer3", device_label="Laptop A")
    v3_b = api_env.login_tokens("viewer3", device_label="Laptop B")
    v4 = api_env.login_tokens("viewer4", device_label="Laptop C")

    sessions = api_env.client.get("/api/admin/sessions", headers=admin_hdr).json()
    v3_sessions = [s for s in sessions if s["username"] == "viewer3"]
    assert len(v3_sessions) == 2

    # Revoke just one session by ID
    single_sid = v3_sessions[0]["id"]
    r_single = revoke_session_by_id(temp_db, single_sid)
    assert r_single.revoked_count == 1
    assert revoke_session_by_id(temp_db, single_sid).revoked_count == 0

    # Revoke remaining session(s) for viewer3 only
    r_user = revoke_user_sessions(temp_db, "viewer3")
    assert r_user.revoked_count == 1

    for tok in (v3_a, v3_b):
        hdr = {"Authorization": f"Bearer {tok['access_token']}"}
        assert api_env.client.get("/api/catalog", headers=hdr).status_code == 401

    # viewer4 remains completely unaffected
    v4_hdr = {"Authorization": f"Bearer {v4['access_token']}"}
    assert api_env.client.get("/api/catalog", headers=v4_hdr).status_code == 200

    with pytest.raises(UserManagementError, match="not found"):
        revoke_session_by_id(temp_db, "missing-session-id")

    with pytest.raises(UserManagementError, match="not found"):
        revoke_user_sessions(temp_db, "ghost_user")


def test_list_users_counts_only_active_sessions(api_env: ApiEnv, temp_db: Path) -> None:
    api_env.login_tokens("viewer5")
    api_env.login_tokens("viewer5")
    users = {u.username: u for u in list_users(temp_db)}
    assert users["admin"].role == "admin"
    assert users["viewer5"].active_sessions == 2
    assert users["viewer6"].active_sessions == 0

    revoke_user_sessions(temp_db, "viewer5")
    users_after = {u.username: u for u in list_users(temp_db)}
    assert users_after["viewer5"].active_sessions == 0


def test_cli_workflows_and_secret_non_echo(
    api_env: ApiEnv,
    temp_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # add-viewer via --password-stdin does not echo supplied password
    monkeypatch.setattr("sys.stdin", io.StringIO("ViewerSeven#2026\n"))
    rc = main(
        [
            "--db",
            str(temp_db),
            "add-viewer",
            "viewer7",
            "--display-name",
            "Sales 7",
            "--password-stdin",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "Added viewer 'viewer7'" in out
    assert "ViewerSeven#2026" not in out

    # reset-password via --prompt checks mismatch first, then succeeds silently
    answers = iter(["FirstPass#2026", "Mismatch#2026"])
    monkeypatch.setattr(getpass, "getpass", lambda _prompt: next(answers))
    rc_bad = main(["--db", str(temp_db), "reset-password", "viewer7", "--prompt"])
    err = capsys.readouterr().err
    assert rc_bad == 1
    assert "do not match" in err

    answers_ok = iter(["PromptPass#2026", "PromptPass#2026"])
    monkeypatch.setattr(getpass, "getpass", lambda _prompt: next(answers_ok))
    rc_ok = main(["--db", str(temp_db), "reset-password", "viewer7", "--prompt"])
    out_ok = capsys.readouterr().out
    assert rc_ok == 0
    assert "PromptPass#2026" not in out_ok

    # deactivate, reactivate, list, and revoke-sessions via CLI
    assert main(["--db", str(temp_db), "deactivate", "viewer7"]) == 0
    assert main(["--db", str(temp_db), "reactivate", "viewer7"]) == 0
    assert main(["--db", str(temp_db), "list"]) == 0
    list_out = capsys.readouterr().out
    assert "viewer7" in list_out

    api_env.login_tokens("viewer1")
    assert main(["--db", str(temp_db), "revoke-sessions", "--username", "viewer1"]) == 0
    rev_out = capsys.readouterr().out
    assert "Revoked 1 session(s)" in rev_out
    assert "already-open WebSockets" in rev_out

    # Admin deactivation fails cleanly with exit code 1
    assert main(["--db", str(temp_db), "deactivate", "admin"]) == 1
    assert "administrator" in capsys.readouterr().err