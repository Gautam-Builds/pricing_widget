from __future__ import annotations

from pathlib import Path

import pytest

from tests.conftest import ApiEnv
from widget.config import WidgetConfig
from widget.platform import LinuxFileTokenStore, StoredSession
from widget.ui.account_dialog import AccountDialog


def test_patch_me_updates_display_name_and_validates(api_env: ApiEnv) -> None:
    hdr = api_env.auth_header("admin")

    ok = api_env.client.patch(
        "/api/auth/me",
        headers=hdr,
        json={"display_name": "  Rohan Mehta  "},
    )
    assert ok.status_code == 200
    assert ok.json()["display_name"] == "Rohan Mehta"

    me = api_env.client.get("/api/auth/me", headers=hdr)
    assert me.status_code == 200
    assert me.json()["display_name"] == "Rohan Mehta"

    blank = api_env.client.patch(
        "/api/auth/me",
        headers=hdr,
        json={"display_name": "   "},
    )
    assert blank.status_code == 422


def test_change_password_returns_400_on_wrong_current_and_revokes_other_sessions(
    api_env: ApiEnv,
) -> None:
    cur_tokens = api_env.login_tokens("admin", device_label="Current PC")
    other_tokens = api_env.login_tokens("admin", device_label="Other PC")
    cur_hdr = {"Authorization": f"Bearer {cur_tokens['access_token']}"}
    other_hdr = {"Authorization": f"Bearer {other_tokens['access_token']}"}
    old_pw = api_env.credentials["admin"]

    wrong = api_env.client.post(
        "/api/auth/change-password",
        headers=cur_hdr,
        json={"current_password": "wrong-password", "new_password": "NewEditorPass#2026"},
    )
    assert wrong.status_code == 400
    assert wrong.json()["detail"]["code"] == "invalid_current_password"
    # Current session remains valid after a typo
    assert api_env.client.get("/api/auth/me", headers=cur_hdr).status_code == 200

    ok = api_env.client.post(
        "/api/auth/change-password",
        headers=cur_hdr,
        json={"current_password": old_pw, "new_password": "NewEditorPass#2026"},
    )
    assert ok.status_code == 200
    assert ok.json() == {"status": "ok", "revoked_other_sessions": 1}

    # Current session stays active; other device session is revoked
    assert api_env.client.get("/api/auth/me", headers=cur_hdr).status_code == 200
    assert api_env.client.get("/api/auth/me", headers=other_hdr).status_code == 401

    # Old password fails, new password logs in
    assert (
        api_env.client.post(
            "/api/auth/login",
            json={"username": "admin", "password": old_pw},
        ).status_code
        == 401
    )
    assert (
        api_env.client.post(
            "/api/auth/login",
            json={"username": "admin", "password": "NewEditorPass#2026"},
        ).status_code
        == 200
    )


@pytest.mark.gui
def test_account_dialog_validate_changes(qtbot, tmp_path: Path) -> None:
    store = LinuxFileTokenStore(tmp_path / "session.dat")
    session = StoredSession(
        access_token="acc",
        refresh_token="ref",
        user_id=1,
        username="rohan",
        display_name="Rohan",
        role="admin",
        server_url="http://test.local",
    )
    store.save(session)
    dlg = AccountDialog(WidgetConfig(server_url="http://test.local", data_dir=tmp_path), store, session)
    qtbot.addWidget(dlg)
    dlg.show()

    # No-op save rejected
    assert dlg.validate_changes() is None
    assert dlg.error_label.isVisible() is True

    # Blank name rejected
    dlg.name_input.setText("   ")
    assert dlg.validate_changes() is None

    # Partial password inputs rejected
    dlg.name_input.setText("Rohan")
    dlg.current_pw_input.setText("old-password")
    assert dlg.validate_changes() is None

    # Short new password rejected
    dlg.new_pw_input.setText("short")
    dlg.confirm_pw_input.setText("short")
    assert dlg.validate_changes() is None

    # Mismatch rejected
    dlg.new_pw_input.setText("LongEnough#2026")
    dlg.confirm_pw_input.setText("Different#2026")
    assert dlg.validate_changes() is None

    # Valid name-only change
    dlg.current_pw_input.clear()
    dlg.new_pw_input.clear()
    dlg.confirm_pw_input.clear()
    dlg.name_input.setText("Rohan Mehta")
    assert dlg.validate_changes() == ("Rohan Mehta", None)

    # Valid password-only change
    dlg.name_input.setText("Rohan")
    dlg.current_pw_input.setText("old-password")
    dlg.new_pw_input.setText("LongEnough#2026")
    dlg.confirm_pw_input.setText("LongEnough#2026")
    assert dlg.validate_changes() == (None, ("old-password", "LongEnough#2026"))
