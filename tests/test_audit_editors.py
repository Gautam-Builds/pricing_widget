from __future__ import annotations

import io
from pathlib import Path

import pytest

from backend.app.manage_users import UserManagementError, add_editor, main
from tests.conftest import ApiEnv


def test_named_editors_are_individually_audited_in_price_history(
    api_env: ApiEnv,
    temp_db: Path,
) -> None:
    rohan = add_editor(
        temp_db,
        "rohan",
        display_name="Rohan Mehta",
        password="RohanPass#2026",
    )
    priya = add_editor(
        temp_db,
        "priya",
        display_name="Priya Nair",
        password="PriyaPass#2026",
    )
    assert rohan.user.role == "admin"
    assert priya.user.role == "admin"

    rohan_tok = api_env.client.post(
        "/api/auth/login",
        json={"username": "rohan", "password": "RohanPass#2026"},
    ).json()["access_token"]
    priya_tok = api_env.client.post(
        "/api/auth/login",
        json={"username": "priya", "password": "PriyaPass#2026"},
    ).json()["access_token"]

    rohan_hdr = {"Authorization": f"Bearer {rohan_tok}"}
    priya_hdr = {"Authorization": f"Bearer {priya_tok}"}

    cat = api_env.client.get("/api/catalog", headers=rohan_hdr).json()
    copper = next(i for i in cat["categories"][0]["items"] if i["name"] == "Copper Flat")

    r1 = api_env.client.patch(
        f"/api/items/{copper['id']}/price",
        headers=rohan_hdr,
        json={"price": "861.00", "expected_version": copper["version"]},
    )
    assert r1.status_code == 200
    v2 = r1.json()["item"]["version"]

    r2 = api_env.client.patch(
        f"/api/items/{copper['id']}/price",
        headers=priya_hdr,
        json={"price": "864.50", "expected_version": v2},
    )
    assert r2.status_code == 200

    history = api_env.client.get(
        f"/api/history?item_id={copper['id']}",
        headers=rohan_hdr,
    ).json()
    entries = history["entries"]
    assert len(entries) >= 2
    assert entries[0]["changed_by_user_id"] == priya.user.id
    assert entries[0]["changed_by_name"] == "Priya Nair"
    assert entries[1]["changed_by_user_id"] == rohan.user.id
    assert entries[1]["changed_by_name"] == "Rohan Mehta"


def test_add_editor_rejects_case_insensitive_duplicate(temp_db: Path) -> None:
    add_editor(temp_db, "rohan", display_name="Rohan Mehta", password="RohanPass#2026")
    with pytest.raises(UserManagementError, match="already exists"):
        add_editor(temp_db, "ROHAN", display_name="Other Rohan", password="OtherPass#2026")


def test_add_editor_cli_password_stdin_does_not_echo(
    temp_db: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("EditorSecret#2026\n"))
    rc = main(
        [
            "--db",
            str(temp_db),
            "add-editor",
            "karan",
            "--display-name",
            "Karan Shah",
            "--password-stdin",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "Added editor 'karan' (Karan Shah)." in out
    assert "EditorSecret#2026" not in out
