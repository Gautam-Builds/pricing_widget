from __future__ import annotations

from tests.conftest import ApiEnv


def test_category_and_item_crud_with_copper_decimals(api_env: ApiEnv) -> None:
    admin_hdr = api_env.auth_header("admin")

    # Create category
    c_resp = api_env.client.post(
        "/api/categories",
        headers=admin_hdr,
        json={"name": "Copper Wires", "sort_order": 5},
    )
    assert c_resp.status_code == 201
    cat = c_resp.json()["category"]
    assert cat["name"] == "Copper Wires"

    # Duplicate category name blocked (case/space insensitive)
    dup_c = api_env.client.post(
        "/api/categories",
        headers=admin_hdr,
        json={"name": "  copper wires  "},
    )
    assert dup_c.status_code == 409

    # Create same subheading name 'CTS' under new category (allowed across headings)
    i_resp = api_env.client.post(
        "/api/items",
        headers=admin_hdr,
        json={"category_id": cat["id"], "name": "CTS", "price": "₹1,250.75"},
    )
    assert i_resp.status_code == 201
    item = i_resp.json()["item"]
    assert item["current_price_paise"] == 125075
    assert item["current_price_formatted"] == "₹1,250.75"

    # Reject comma-decimal typo and 3-decimal precision
    bad_comma = api_env.client.patch(
        f"/api/items/{item['id']}/price",
        headers=admin_hdr,
        json={"price": "845,50", "expected_version": 1},
    )
    assert bad_comma.status_code == 422

    bad_prec = api_env.client.patch(
        f"/api/items/{item['id']}/price",
        headers=admin_hdr,
        json={"price": "845.125", "expected_version": 1},
    )
    assert bad_prec.status_code == 422

    # Valid decimal price update
    upd = api_env.client.patch(
        f"/api/items/{item['id']}/price",
        headers=admin_hdr,
        json={"price": "1255.5", "expected_version": 1},
    )
    assert upd.status_code == 200
    updated_item = upd.json()["item"]
    assert updated_item["current_price_paise"] == 125550
    assert updated_item["current_price_formatted"] == "₹1,255.50"
    assert updated_item["previous_price_paise"] == 125075
    assert updated_item["version"] == 2

    # Same price update is a no-op (does not add history or bump version)
    noop = api_env.client.patch(
        f"/api/items/{item['id']}/price",
        headers=admin_hdr,
        json={"price": "1255.50", "expected_version": 2},
    )
    assert noop.status_code == 200
    assert noop.json()["item"]["version"] == 2
    assert noop.json()["event"] is None

    # History contains create + actual update only
    hist = api_env.client.get(f"/api/history?item_id={item['id']}", headers=admin_hdr).json()
    assert hist["total"] == 2
    assert hist["entries"][0]["previous_price_paise"] == 125075
    assert hist["entries"][0]["new_price_paise"] == 125550
    assert hist["entries"][0]["diff_paise"] == 475
    assert hist["entries"][0]["changed_by_name"] == "Administrator"


def test_optimistic_locking_returns_409_with_latest_row(api_env: ApiEnv) -> None:
    admin_hdr = api_env.auth_header("admin")
    cat = api_env.client.get("/api/catalog", headers=admin_hdr).json()
    copper = next(i for i in cat["categories"][0]["items"] if i["name"] == "Copper Flat")

    first = api_env.client.patch(
        f"/api/items/{copper['id']}/price",
        headers=admin_hdr,
        json={"price": "860.00", "expected_version": copper["version"]},
    )
    assert first.status_code == 200

    stale = api_env.client.patch(
        f"/api/items/{copper['id']}/price",
        headers=admin_hdr,
        json={"price": "855.00", "expected_version": copper["version"]},
    )
    assert stale.status_code == 409
    detail = stale.json()["detail"]
    assert detail["code"] == "version_conflict"
    assert detail["current"]["current_price_paise"] == 86000
    assert detail["current"]["version"] == 2


def test_mutation_id_idempotency_prevents_duplicate_commits(api_env: ApiEnv) -> None:
    admin_hdr = api_env.auth_header("admin")
    cat = api_env.client.get("/api/catalog", headers=admin_hdr).json()
    copper = next(i for i in cat["categories"][0]["items"] if i["name"] == "Copper Flat")

    payload = {
        "price": "870.25",
        "expected_version": copper["version"],
        "mutation_id": "outbox-uuid-123",
    }
    r1 = api_env.client.patch(f"/api/items/{copper['id']}/price", headers=admin_hdr, json=payload)
    r2 = api_env.client.patch(f"/api/items/{copper['id']}/price", headers=admin_hdr, json=payload)

    assert r1.status_code == 200 and r1.json()["replayed"] is False
    assert r2.status_code == 200 and r2.json()["replayed"] is True
    assert r2.json()["revision"] == r1.json()["revision"]

    hist = api_env.client.get(f"/api/history?item_id={copper['id']}", headers=admin_hdr).json()
    assert hist["total"] == 2  # initial seed + single update

    # Reusing the same mutation_id for a different endpoint fails cleanly
    reused = api_env.client.post(
        "/api/categories",
        headers=admin_hdr,
        json={"name": "Bad Reuse", "mutation_id": "outbox-uuid-123"},
    )
    assert reused.status_code == 409
    assert reused.json()["detail"]["code"] == "mutation_id_reused"


def test_delete_category_soft_deletes_children_and_preserves_history(api_env: ApiEnv) -> None:
    admin_hdr = api_env.auth_header("admin")
    before = api_env.client.get("/api/catalog", headers=admin_hdr).json()
    type2 = next(c for c in before["categories"] if c["name"] == "Type 2")
    child_ids = {i["id"] for i in type2["items"]}

    deleted = api_env.client.delete(
        f"/api/categories/{type2['id']}?expected_version={type2['version']}&mutation_id=del-t2",
        headers=admin_hdr,
    )
    assert deleted.status_code == 200
    assert set(deleted.json()["deleted_item_ids"]) == child_ids

    after = api_env.client.get("/api/catalog", headers=admin_hdr).json()
    assert all(c["id"] != type2["id"] for c in after["categories"])

    # Price history rows remain intact for auditing
    hist = api_env.client.get("/api/history", headers=admin_hdr).json()
    assert hist["total"] == 6

    # Re-creating 'Type 2' succeeds after soft delete
    recreated = api_env.client.post(
        "/api/categories",
        headers=admin_hdr,
        json={"name": "Type 2"},
    )
    assert recreated.status_code == 201


def test_rename_item_and_move_category_respects_uniqueness(api_env: ApiEnv) -> None:
    admin_hdr = api_env.auth_header("admin")
    catalog = api_env.client.get("/api/catalog", headers=admin_hdr).json()
    type2 = next(c for c in catalog["categories"] if c["name"] == "Type 2")
    type3 = next(c for c in catalog["categories"] if c["name"] == "Type 3")
    t2_cts = next(i for i in type2["items"] if i["name"] == "CTS")
    t2_item_b = next(i for i in type2["items"] if i["name"] == "Item B")

    # Moving Type 2's CTS into Type 3 (which already has CTS) must return 409
    clash = api_env.client.patch(
        f"/api/items/{t2_cts['id']}",
        headers=admin_hdr,
        json={"category_id": type3["id"], "expected_version": t2_cts["version"]},
    )
    assert clash.status_code == 409

    # Moving Item B into Type 3 succeeds
    moved = api_env.client.patch(
        f"/api/items/{t2_item_b['id']}",
        headers=admin_hdr,
        json={"category_id": type3["id"], "name": "Item B Moved", "expected_version": 1},
    )
    assert moved.status_code == 200
    assert moved.json()["item"]["category_id"] == type3["id"]
