from __future__ import annotations

import pytest

from tests.conftest import ApiEnv

PROTECTED_ROUTES: list[tuple[str, str, dict[str, object] | None]] = [
    ("GET", "/api/auth/me", None),
    ("PATCH", "/api/auth/me", {"display_name": "X"}),
    (
        "POST",
        "/api/auth/change-password",
        {"current_password": "a", "new_password": "newpassword123"},
    ),
    ("POST", "/api/auth/logout", None),
    ("GET", "/api/history", None),
    ("GET", "/api/admin/sessions", None),
    ("POST", "/api/admin/sessions/fake-id/revoke", None),
    ("POST", "/api/categories", {"name": "Type 9"}),
    ("PATCH", "/api/categories/1", {"name": "Renamed", "expected_version": 1}),
    ("DELETE", "/api/categories/1?expected_version=1", None),
    ("POST", "/api/items", {"category_id": 1, "name": "New", "price": "100.00"}),
    ("PATCH", "/api/items/1", {"name": "Renamed", "expected_version": 1}),
    ("PATCH", "/api/items/1/price", {"price": "999.00", "expected_version": 1}),
    ("DELETE", "/api/items/1?expected_version=1", None),
]

ADMIN_ONLY_ROUTES: list[tuple[str, str, dict[str, object] | None]] = [
    ("GET", "/api/history", None),
    ("GET", "/api/admin/sessions", None),
    ("POST", "/api/admin/sessions/fake-id/revoke", None),
    ("POST", "/api/categories", {"name": "Type 9"}),
    ("PATCH", "/api/categories/1", {"name": "Renamed", "expected_version": 1}),
    ("DELETE", "/api/categories/1?expected_version=1", None),
    ("POST", "/api/items", {"category_id": 1, "name": "New", "price": "100.00"}),
    ("PATCH", "/api/items/1", {"name": "Renamed", "expected_version": 1}),
    ("PATCH", "/api/items/1/price", {"price": "999.00", "expected_version": 1}),
    ("DELETE", "/api/items/1?expected_version=1", None),
]


@pytest.mark.parametrize(("method", "path", "payload"), PROTECTED_ROUTES)
def test_unauthenticated_requests_return_401(
    api_env: ApiEnv,
    method: str,
    path: str,
    payload: dict[str, object] | None,
) -> None:
    resp = api_env.client.request(method, path, json=payload)
    assert resp.status_code == 401


@pytest.mark.parametrize(("method", "path", "payload"), ADMIN_ONLY_ROUTES)
def test_viewer_cannot_access_admin_endpoints(
    api_env: ApiEnv,
    method: str,
    path: str,
    payload: dict[str, object] | None,
) -> None:
    viewer_hdr = api_env.auth_header("viewer1")
    resp = api_env.client.request(method, path, json=payload, headers=viewer_hdr)
    assert resp.status_code == 403


def test_viewer_catalog_hides_previous_price_history(api_env: ApiEnv) -> None:
    admin_hdr = api_env.auth_header("admin")
    viewer_hdr = api_env.auth_header("viewer2")

    cat = api_env.client.get("/api/catalog", headers=admin_hdr).json()
    copper = next(i for i in cat["categories"][0]["items"] if i["name"] == "Copper Flat")
    upd = api_env.client.patch(
        f"/api/items/{copper['id']}/price",
        headers=admin_hdr,
        json={"price": "850.25", "expected_version": copper["version"]},
    )
    assert upd.status_code == 200

    admin_view = api_env.client.get("/api/catalog", headers=admin_hdr).json()
    admin_copper = next(
        i for i in admin_view["categories"][0]["items"] if i["name"] == "Copper Flat"
    )
    assert admin_copper["previous_price_paise"] == 84550
    assert admin_copper["previous_price_formatted"] == "₹845.50"

    viewer_view = api_env.client.get("/api/catalog", headers=viewer_hdr).json()
    viewer_copper = next(
        i for i in viewer_view["categories"][0]["items"] if i["name"] == "Copper Flat"
    )
    assert viewer_copper["current_price_formatted"] == "₹850.25"
    assert viewer_copper["previous_price_paise"] is None
    assert viewer_copper["previous_price_formatted"] is None


def test_public_read_routes_allow_anonymous_viewer_access(api_env: ApiEnv) -> None:
    admin_hdr = api_env.auth_header("admin")

    cat_before = api_env.client.get("/api/catalog").json()
    start_rev = cat_before["revision"]
    copper = next(i for i in cat_before["categories"][0]["items"] if i["name"] == "Copper Flat")
    assert copper["previous_price_paise"] is None
    assert copper["previous_price_formatted"] is None

    upd = api_env.client.patch(
        f"/api/items/{copper['id']}/price",
        headers=admin_hdr,
        json={"price": "865.00", "expected_version": copper["version"]},
    )
    assert upd.status_code == 200

    anon_cat_resp = api_env.client.get("/api/catalog")
    assert anon_cat_resp.status_code == 200
    anon_copper = next(
        i for i in anon_cat_resp.json()["categories"][0]["items"] if i["name"] == "Copper Flat"
    )
    assert anon_copper["current_price_formatted"] == "₹865.00"
    assert anon_copper["previous_price_paise"] is None
    assert anon_copper["previous_price_formatted"] is None

    anon_changes_resp = api_env.client.get(f"/api/changes?since={start_rev}")
    assert anon_changes_resp.status_code == 200
    events = anon_changes_resp.json()["events"]
    assert len(events) == 1
    assert events[0]["event_type"] == "price_updated"
    assert "previous_price_paise" not in events[0]["payload"]
    assert "previous_price_formatted" not in events[0]["payload"]

    bad_hdr = {"Authorization": "Bearer not-a-valid-jwt"}
    assert api_env.client.get("/api/catalog", headers=bad_hdr).status_code == 401
    assert api_env.client.get(f"/api/changes?since={start_rev}", headers=bad_hdr).status_code == 401
