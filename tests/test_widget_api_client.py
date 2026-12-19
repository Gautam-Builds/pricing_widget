from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from widget.api_client import AuthRequiredError, NetworkError, PricingApiClient
from widget.config import WidgetConfig
from widget.platform import LinuxFileTokenStore, StoredSession


def _initial_session() -> StoredSession:
    return StoredSession(
        access_token="old-acc",
        refresh_token="old-ref",
        user_id=2,
        username="viewer1",
        display_name="Sales 1",
        role="viewer",
        server_url="http://test.local",
    )


async def test_single_flight_refresh_rotates_token_only_once(tmp_path: Path) -> None:
    store = LinuxFileTokenStore(tmp_path / "session.dat")
    store.save(_initial_session())
    refresh_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal refresh_calls
        if request.url.path == "/api/auth/refresh":
            refresh_calls += 1
            await asyncio.sleep(0.02)
            body = json.loads(request.content)
            assert body["refresh_token"] == "old-ref"
            return httpx.Response(
                200,
                json={
                    "access_token": "new-acc",
                    "refresh_token": "new-ref",
                    "token_type": "bearer",
                    "expires_in": 1200,
                    "user": {
                        "id": 2,
                        "username": "viewer1",
                        "display_name": "Sales 1",
                        "role": "viewer",
                    },
                },
            )

        auth = request.headers.get("Authorization")
        if auth != "Bearer new-acc":
            return httpx.Response(401, json={"detail": {"message": "Expired"}})
        return httpx.Response(
            200,
            json={"revision": 1, "last_price_update": None, "categories": []},
        )

    config = WidgetConfig(server_url="http://test.local", data_dir=tmp_path)
    api = PricingApiClient(config, store, transport=httpx.MockTransport(handler))
    try:
        r1, r2 = await asyncio.gather(api.fetch_catalog(), api.fetch_catalog())
    finally:
        await api.aclose()

    assert r1["revision"] == 1
    assert r2["revision"] == 1
    assert refresh_calls == 1
    saved = store.load()
    assert saved is not None and saved.refresh_token == "new-ref"


async def test_revoked_refresh_clears_tokens_and_raises_auth_required(tmp_path: Path) -> None:
    store = LinuxFileTokenStore(tmp_path / "session.dat")
    store.save(_initial_session())

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": {"message": "Revoked"}})

    config = WidgetConfig(server_url="http://test.local", data_dir=tmp_path)
    api = PricingApiClient(config, store, transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(AuthRequiredError):
            await api.fetch_catalog()
    finally:
        await api.aclose()

    assert store.load() is None


async def test_network_timeout_raises_network_error_and_keeps_session(tmp_path: Path) -> None:
    store = LinuxFileTokenStore(tmp_path / "session.dat")
    store.save(_initial_session())

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timed out", request=request)

    config = WidgetConfig(server_url="http://test.local", data_dir=tmp_path)
    api = PricingApiClient(config, store, transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(NetworkError):
            await api.fetch_catalog()
    finally:
        await api.aclose()

    assert store.load() is not None


async def test_logout_clears_local_tokens_even_when_server_unreachable(tmp_path: Path) -> None:
    store = LinuxFileTokenStore(tmp_path / "session.dat")
    store.save(_initial_session())

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    config = WidgetConfig(server_url="http://test.local", data_dir=tmp_path)
    api = PricingApiClient(config, store, transport=httpx.MockTransport(handler))
    try:
        await api.logout()
    finally:
        await api.aclose()

    assert store.load() is None


async def test_anonymous_read_works_while_writes_require_editor_login(tmp_path: Path) -> None:
    store = LinuxFileTokenStore(tmp_path / "session.dat")
    seen_auth_headers: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth_headers.append(request.headers.get("Authorization"))
        if request.url.path == "/api/catalog":
            return httpx.Response(
                200,
                json={"revision": 3, "last_price_update": None, "categories": []},
            )
        if request.url.path == "/api/changes":
            return httpx.Response(
                200,
                json={
                    "current_revision": 3,
                    "last_price_update": None,
                    "since": 0,
                    "events": [],
                },
            )
        return httpx.Response(500)

    config = WidgetConfig(server_url="http://test.local", data_dir=tmp_path)
    api = PricingApiClient(config, store, transport=httpx.MockTransport(handler))
    try:
        cat = await api.fetch_catalog()
        changes = await api.fetch_changes(0)
        assert cat["revision"] == 3
        assert changes["current_revision"] == 3
        assert seen_auth_headers == [None, None]

        with pytest.raises(AuthRequiredError, match="sign in to edit"):
            await api.update_item_price(1, price_paise=90000, expected_version=1)
    finally:
        await api.aclose()