from __future__ import annotations

import pytest
from starlette.websockets import WebSocketDisconnect

from tests.conftest import ApiEnv


def test_websocket_allows_anonymous_subscribe_and_blocks_writes(api_env: ApiEnv) -> None:
    admin_hdr = api_env.auth_header("admin")
    catalog = api_env.client.get("/api/catalog", headers=admin_hdr).json()
    copper = next(i for i in catalog["categories"][0]["items"] if i["name"] == "Copper Flat")

    with api_env.client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "subscribe"})
        welcome = ws.receive_json()
        assert welcome["type"] == "connected"
        assert welcome["mode"] == "viewer"
        assert welcome["revision"] == catalog["revision"]

        ws.send_json({"type": "update_price", "item_id": copper["id"], "price": "1.00"})
        reply = ws.receive_json()
        assert reply["type"] == "error"
        assert reply["code"] == "read_only_channel"

        upd = api_env.client.patch(
            f"/api/items/{copper['id']}/price",
            headers=admin_hdr,
            json={"price": "872.00", "expected_version": copper["version"]},
        )
        assert upd.status_code == 200
        event_msg = ws.receive_json()
        assert event_msg["type"] == "event"
        assert event_msg["event"]["payload"]["current_price_formatted"] == "₹872.00"
        assert "previous_price_paise" not in event_msg["event"]["payload"]


def test_websocket_rejects_invalid_auth_token_with_4401(api_env: ApiEnv) -> None:
    with api_env.client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "auth", "token": "invalid-jwt-token"})
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_json()
        assert exc_info.value.code == 4401


def test_websocket_broadcasts_price_update_with_role_filtering(api_env: ApiEnv) -> None:
    admin_tokens = api_env.login_tokens("admin")
    viewer_tokens = api_env.login_tokens("viewer1")
    admin_hdr = {"Authorization": f"Bearer {admin_tokens['access_token']}"}
    viewer_hdr = {"Authorization": f"Bearer {viewer_tokens['access_token']}"}

    catalog = api_env.client.get("/api/catalog", headers=admin_hdr).json()
    copper = next(i for i in catalog["categories"][0]["items"] if i["name"] == "Copper Flat")

    with (
        api_env.client.websocket_connect("/ws", headers=admin_hdr) as admin_ws,
        api_env.client.websocket_connect("/ws", headers=viewer_hdr) as viewer_ws,
    ):
        admin_welcome = admin_ws.receive_json()
        viewer_welcome = viewer_ws.receive_json()
        assert admin_welcome["type"] == "connected"
        assert viewer_welcome["revision"] == catalog["revision"]

        # Ping/pong heartbeat
        viewer_ws.send_json({"type": "ping"})
        pong = viewer_ws.receive_json()
        assert pong["type"] == "pong"
        assert pong["revision"] == catalog["revision"]

        # Admin updates price over REST -> both WS clients receive live event
        upd = api_env.client.patch(
            f"/api/items/{copper['id']}/price",
            headers=admin_hdr,
            json={"price": "880.50", "expected_version": copper["version"]},
        )
        assert upd.status_code == 200
        new_rev = upd.json()["revision"]

        admin_msg = admin_ws.receive_json()
        viewer_msg = viewer_ws.receive_json()
        assert admin_msg["type"] == "event"
        assert admin_msg["event"]["revision"] == new_rev
        assert admin_msg["event"]["payload"]["current_price_formatted"] == "₹880.50"
        assert admin_msg["event"]["payload"]["previous_price_paise"] == 84550

        assert viewer_msg["event"]["revision"] == new_rev
        assert viewer_msg["event"]["payload"]["current_price_formatted"] == "₹880.50"
        assert "previous_price_paise" not in viewer_msg["event"]["payload"]


def test_websocket_blocks_mutation_messages(api_env: ApiEnv) -> None:
    viewer_hdr = api_env.auth_header("viewer1")
    with api_env.client.websocket_connect("/ws", headers=viewer_hdr) as ws:
        ws.receive_json()  # connected
        ws.send_json({"type": "update_price", "item_id": 1, "price": "1.00"})
        reply = ws.receive_json()
        assert reply["type"] == "error"
        assert reply["code"] == "read_only_channel"


def test_delta_sync_returns_only_events_after_since_revision(api_env: ApiEnv) -> None:
    admin_hdr = api_env.auth_header("admin")
    viewer_hdr = api_env.auth_header("viewer3")

    start_rev = api_env.client.get("/api/catalog", headers=admin_hdr).json()["revision"]
    cat_resp = api_env.client.post(
        "/api/categories",
        headers=admin_hdr,
        json={"name": "Type 4"},
    )
    cat_id = cat_resp.json()["category"]["id"]
    item_resp = api_env.client.post(
        "/api/items",
        headers=admin_hdr,
        json={"category_id": cat_id, "name": "Copper Rod", "price": "910.40"},
    )
    item = item_resp.json()["item"]
    api_env.client.patch(
        f"/api/items/{item['id']}/price",
        headers=admin_hdr,
        json={"price": "915.00", "expected_version": 1},
    )

    delta = api_env.client.get(f"/api/changes?since={start_rev}", headers=viewer_hdr).json()
    assert len(delta["events"]) == 3
    assert [e["event_type"] for e in delta["events"]] == [
        "category_created",
        "item_created",
        "price_updated",
    ]
    assert "previous_price_paise" not in delta["events"][2]["payload"]


def test_revoking_session_disconnects_active_websocket(api_env: ApiEnv) -> None:
    admin_hdr = api_env.auth_header("admin")
    v1_tokens = api_env.login_tokens("viewer1")
    v1_hdr = {"Authorization": f"Bearer {v1_tokens['access_token']}"}

    sessions = api_env.client.get("/api/admin/sessions", headers=admin_hdr).json()
    sid = next(s["id"] for s in sessions if s["username"] == "viewer1")

    with api_env.client.websocket_connect("/ws", headers=v1_hdr) as ws:
        ws.receive_json()  # connected
        rev = api_env.client.post(f"/api/admin/sessions/{sid}/revoke", headers=admin_hdr)
        assert rev.status_code == 200
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_json()
        assert exc_info.value.code == 4401
