from __future__ import annotations

import asyncio
import dataclasses
import logging
from typing import Any

import httpx

from widget.config import WidgetConfig
from widget.platform import StoredSession, TokenStore

logger = logging.getLogger(__name__)


class ApiError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code


class AuthRequiredError(ApiError):
    """Raised when credentials are invalid or the session has been revoked/expired."""


class NetworkError(ApiError):
    """Raised when the central server cannot be reached or times out."""


class ConflictError(ApiError):
    """Raised on HTTP 409 (version conflict, duplicate name, or reused mutation_id)."""

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        current: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, status_code=409, code=code)
        self.current = current


def _extract_error_detail(
    response: httpx.Response,
) -> tuple[str | None, str, dict[str, Any] | None]:
    try:
        body = response.json()
        detail = body.get("detail")
        if isinstance(detail, dict):
            code = str(detail["code"]) if detail.get("code") is not None else None
            message = str(detail.get("message") or f"Server returned HTTP {response.status_code}.")
            current = detail.get("current")
            return code, message, current if isinstance(current, dict) else None
        if isinstance(detail, str):
            return None, detail, None
    except ValueError:
        pass
    return None, f"Server returned HTTP {response.status_code}.", None


def _extract_error_message(response: httpx.Response) -> str:
    _code, message, _current = _extract_error_detail(response)
    return message


class PricingApiClient:
    """Async REST client with single-flight rotating refresh-token handling."""

    def __init__(
        self,
        config: WidgetConfig,
        token_store: TokenStore,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._config = config
        self._token_store = token_store
        self._transport = transport
        self._client = httpx.AsyncClient(
            base_url=config.normalized_server_url,
            timeout=config.request_timeout_seconds,
            transport=transport,
        )
        self._refresh_lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._client.aclose()

    def current_session(self) -> StoredSession | None:
        return self._token_store.load()

    def _to_stored_session(self, data: dict[str, Any]) -> StoredSession:
        user = data["user"]
        return StoredSession(
            access_token=str(data["access_token"]),
            refresh_token=str(data["refresh_token"]),
            user_id=int(user["id"]),
            username=str(user["username"]),
            display_name=str(user["display_name"]),
            role=user["role"],
            server_url=self._config.normalized_server_url,
        )

    async def login(self, username: str, password: str, device_label: str) -> StoredSession:
        try:
            resp = await self._client.post(
                "/api/auth/login",
                json={
                    "username": username.strip(),
                    "password": password,
                    "device_label": device_label[:100],
                },
            )
        except httpx.RequestError as exc:
            raise NetworkError("Could not reach the pricing server.") from exc

        if resp.status_code in (401, 403):
            raise AuthRequiredError(
                _extract_error_message(resp),
                status_code=resp.status_code,
            )
        if resp.status_code == 429:
            raise ApiError(_extract_error_message(resp), status_code=429, code="rate_limited")
        if resp.status_code >= 400:
            code, msg, _ = _extract_error_detail(resp)
            raise ApiError(msg, status_code=resp.status_code, code=code)

        session = self._to_stored_session(resp.json())
        self._token_store.save(session)
        return session

    async def refresh(self, *, failed_access_token: str | None = None) -> StoredSession:
        async with self._refresh_lock:
            current = self._token_store.load()
            if current is None:
                raise AuthRequiredError("Please sign in again.")

            if failed_access_token and current.access_token != failed_access_token:
                return current

            try:
                resp = await self._client.post(
                    "/api/auth/refresh",
                    json={"refresh_token": current.refresh_token},
                )
            except httpx.RequestError as exc:
                raise NetworkError("Could not reach server to renew session.") from exc

            if resp.status_code in (401, 403):
                self._token_store.clear()
                raise AuthRequiredError(
                    "Session expired or revoked. Please sign in again.",
                    status_code=resp.status_code,
                )
            if resp.status_code >= 400:
                code, msg, _ = _extract_error_detail(resp)
                raise ApiError(msg, status_code=resp.status_code, code=code)

            rotated = self._to_stored_session(resp.json())
            self._token_store.save(rotated)
            return rotated

    async def _request_authorized_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        forbidden_clears_session: bool = False,
        allow_anonymous: bool = False,
    ) -> dict[str, Any]:
        session = self._token_store.load()
        if session is None and not allow_anonymous:
            raise AuthRequiredError("Please sign in to edit prices.")

        for attempt in range(2):
            headers = (
                {"Authorization": f"Bearer {session.access_token}"}
                if session is not None
                else None
            )
            try:
                resp = await self._client.request(
                    method,
                    path,
                    params=params,
                    json=json_body,
                    headers=headers,
                )
            except httpx.RequestError as exc:
                raise NetworkError("Pricing server is temporarily unreachable.") from exc

            if resp.status_code == 401 and session is not None and attempt == 0:
                session = await self.refresh(failed_access_token=session.access_token)
                continue
            if resp.status_code == 401:
                if session is not None:
                    self._token_store.clear()
                raise AuthRequiredError(
                    "Session expired or revoked. Editing has been locked.",
                    status_code=401,
                )
            if resp.status_code == 403:
                code, msg, _ = _extract_error_detail(resp)
                if forbidden_clears_session and session is not None:
                    self._token_store.clear()
                    raise AuthRequiredError(
                        "Session expired or revoked. Editing has been locked.",
                        status_code=403,
                    )
                raise ApiError(msg, status_code=403, code=code)
            if resp.status_code == 409:
                code, msg, current = _extract_error_detail(resp)
                raise ConflictError(msg, code=code, current=current)
            if resp.status_code >= 400:
                code, msg, _ = _extract_error_detail(resp)
                raise ApiError(msg, status_code=resp.status_code, code=code)
            return resp.json()

        raise AuthRequiredError("Session expired. Editing has been locked.")

    async def fetch_catalog(self) -> dict[str, Any]:
        return await self._request_authorized_json(
            "GET",
            "/api/catalog",
            forbidden_clears_session=True,
            allow_anonymous=True,
        )

    async def fetch_changes(self, since: int) -> dict[str, Any]:
        return await self._request_authorized_json(
            "GET",
            "/api/changes",
            params={"since": max(0, since)},
            forbidden_clears_session=True,
            allow_anonymous=True,
        )

    async def create_category(
        self,
        *,
        name: str,
        sort_order: int = 0,
        mutation_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"name": name, "sort_order": sort_order}
        if mutation_id:
            body["mutation_id"] = mutation_id
        return await self._request_authorized_json("POST", "/api/categories", json_body=body)

    async def update_category(
        self,
        category_id: int,
        *,
        expected_version: int,
        name: str | None = None,
        sort_order: int | None = None,
        mutation_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"expected_version": expected_version}
        if name is not None:
            body["name"] = name
        if sort_order is not None:
            body["sort_order"] = sort_order
        if mutation_id:
            body["mutation_id"] = mutation_id
        return await self._request_authorized_json(
            "PATCH",
            f"/api/categories/{category_id}",
            json_body=body,
        )

    async def delete_category(
        self,
        category_id: int,
        *,
        expected_version: int,
        mutation_id: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"expected_version": expected_version}
        if mutation_id:
            params["mutation_id"] = mutation_id
        return await self._request_authorized_json(
            "DELETE",
            f"/api/categories/{category_id}",
            params=params,
        )

    async def create_item(
        self,
        *,
        category_id: int,
        name: str,
        price_paise: int,
        sort_order: int = 0,
        mutation_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "category_id": category_id,
            "name": name,
            "price_paise": price_paise,
            "sort_order": sort_order,
        }
        if mutation_id:
            body["mutation_id"] = mutation_id
        return await self._request_authorized_json("POST", "/api/items", json_body=body)

    async def update_item(
        self,
        item_id: int,
        *,
        expected_version: int,
        name: str | None = None,
        category_id: int | None = None,
        sort_order: int | None = None,
        mutation_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"expected_version": expected_version}
        if name is not None:
            body["name"] = name
        if category_id is not None:
            body["category_id"] = category_id
        if sort_order is not None:
            body["sort_order"] = sort_order
        if mutation_id:
            body["mutation_id"] = mutation_id
        return await self._request_authorized_json(
            "PATCH",
            f"/api/items/{item_id}",
            json_body=body,
        )

    async def update_item_price(
        self,
        item_id: int,
        *,
        price_paise: int,
        expected_version: int,
        mutation_id: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "price_paise": price_paise,
            "expected_version": expected_version,
        }
        if mutation_id:
            body["mutation_id"] = mutation_id
        return await self._request_authorized_json(
            "PATCH",
            f"/api/items/{item_id}/price",
            json_body=body,
        )

    async def delete_item(
        self,
        item_id: int,
        *,
        expected_version: int,
        mutation_id: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"expected_version": expected_version}
        if mutation_id:
            params["mutation_id"] = mutation_id
        return await self._request_authorized_json(
            "DELETE",
            f"/api/items/{item_id}",
            params=params,
        )

    async def fetch_history(
        self,
        *,
        category_id: int | None = None,
        item_id: int | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if category_id is not None:
            params["category_id"] = category_id
        if item_id is not None:
            params["item_id"] = item_id
        if since:
            params["since"] = since
        if until:
            params["until"] = until
        return await self._request_authorized_json("GET", "/api/history", params=params)

    async def update_display_name(self, display_name: str) -> StoredSession:
        data = await self._request_authorized_json(
            "PATCH",
            "/api/auth/me",
            json_body={"display_name": display_name},
        )
        latest = self._token_store.load()
        if latest is None:
            raise AuthRequiredError("Please sign in again.")
        updated = dataclasses.replace(latest, display_name=str(data["display_name"]))
        self._token_store.save(updated)
        return updated

    async def change_password(
        self,
        current_password: str,
        new_password: str,
    ) -> dict[str, Any]:
        return await self._request_authorized_json(
            "POST",
            "/api/auth/change-password",
            json_body={
                "current_password": current_password,
                "new_password": new_password,
            },
        )

    async def logout(self) -> None:
        session = self._token_store.load()
        try:
            if session is not None:
                await self._client.post(
                    "/api/auth/logout",
                    headers={"Authorization": f"Bearer {session.access_token}"},
                )
        except httpx.RequestError as exc:
            logger.debug("Ignoring network error during logout: %s", exc)
        finally:
            self._token_store.clear()