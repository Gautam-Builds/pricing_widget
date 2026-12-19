from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.websockets import WebSocketDisconnect

from backend.app.config import Settings, load_settings
from backend.app.database import init_db, utc_now_iso
from backend.app.schemas import (
    AuthenticatedUser,
    CatalogSnapshotOut,
    CategoryCreateRequest,
    CategoryDeleteOut,
    CategoryMutationOut,
    CategoryUpdateRequest,
    ChangePasswordRequest,
    ChangePasswordResponse,
    ChangesResponseOut,
    HealthOut,
    HistoryResponseOut,
    ItemCreateRequest,
    ItemDeleteOut,
    ItemMutationOut,
    ItemUpdateRequest,
    LoginRequest,
    PriceUpdateRequest,
    RefreshRequest,
    SessionOut,
    TokenResponse,
    UpdateProfileRequest,
    UserOut,
)
from backend.app.security import LoginRateLimiter
from backend.app.service import DomainError, ForbiddenError, PricingService, UnauthorizedError
from backend.app.ws_hub import ConnectionManager, WebSocketClient

logger = logging.getLogger(__name__)

_bearer_scheme = HTTPBearer(auto_error=False)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def create_app(
    settings: Settings | None = None,
    *,
    rate_limiter: LoginRateLimiter | None = None,
) -> FastAPI:
    resolved_settings = settings or load_settings()
    service = PricingService(resolved_settings)
    ws_hub = ConnectionManager()
    limiter = rate_limiter or LoginRateLimiter()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        init_db(resolved_settings.db_path)
        yield

    app = FastAPI(title="Daily Pricing Widget API", version="0.1.0", lifespan=lifespan)
    app.state.settings = resolved_settings
    app.state.service = service
    app.state.ws_hub = ws_hub
    app.state.rate_limiter = limiter

    @app.exception_handler(DomainError)
    async def domain_error_handler(_request: Request, exc: DomainError) -> JSONResponse:
        detail: dict[str, object] = {"code": exc.code, "message": exc.message}
        if exc.current is not None:
            detail["current"] = exc.current
        return JSONResponse(status_code=exc.status_code, content={"detail": detail})

    def get_current_auth(
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    ) -> AuthenticatedUser:
        if credentials is None or credentials.scheme.lower() != "bearer":
            raise UnauthorizedError("Missing bearer token.")
        return service.verify_access_token(credentials.credentials)

    def get_optional_auth(
        credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    ) -> AuthenticatedUser | None:
        if credentials is None:
            return None
        if credentials.scheme.lower() != "bearer":
            raise UnauthorizedError("Invalid authorization scheme.")
        # Invalid/expired bearer tokens still return 401 so editor clients refresh
        # or drop back to anonymous viewing instead of degrading silently.
        return service.verify_access_token(credentials.credentials)

    def require_admin(auth: AuthenticatedUser = Depends(get_current_auth)) -> AuthenticatedUser:
        if auth.user.role != "admin":
            raise ForbiddenError("Administrator access required.")
        return auth

    @app.get("/api/health", response_model=HealthOut)
    def health() -> HealthOut:
        return service.health()

    @app.post("/api/auth/login", response_model=TokenResponse)
    def login(req: LoginRequest, request: Request) -> TokenResponse:
        ip = _client_ip(request)
        wait_seconds = limiter.retry_after(ip, req.username)
        if wait_seconds is not None:
            raise HTTPException(
                status_code=429,
                detail={
                    "code": "rate_limited",
                    "message": "Too many failed login attempts. Try again later.",
                    "retry_after_seconds": wait_seconds,
                },
                headers={"Retry-After": str(wait_seconds)},
            )
        try:
            tokens = service.authenticate(
                username=req.username,
                password=req.password,
                device_label=req.device_label,
            )
        except UnauthorizedError:
            limiter.record_failure(ip, req.username)
            raise
        limiter.record_success(ip, req.username)
        return tokens

    @app.post("/api/auth/refresh", response_model=TokenResponse)
    def refresh(req: RefreshRequest) -> TokenResponse:
        return service.refresh_session(req.refresh_token)

    @app.post("/api/auth/logout", status_code=204)
    async def logout(auth: AuthenticatedUser = Depends(get_current_auth)) -> Response:
        await run_in_threadpool(service.logout_session, auth.session_id)
        await ws_hub.disconnect_session(auth.session_id)
        return Response(status_code=204)

    @app.get("/api/auth/me", response_model=UserOut)
    def me(auth: AuthenticatedUser = Depends(get_current_auth)) -> UserOut:
        return auth.user

    @app.patch("/api/auth/me", response_model=UserOut)
    def update_me(
        req: UpdateProfileRequest,
        auth: AuthenticatedUser = Depends(get_current_auth),
    ) -> UserOut:
        return service.update_profile(auth.user.id, req.display_name)

    @app.post("/api/auth/change-password", response_model=ChangePasswordResponse)
    async def change_password(
        req: ChangePasswordRequest,
        auth: AuthenticatedUser = Depends(get_current_auth),
    ) -> ChangePasswordResponse:
        revoked_ids = await run_in_threadpool(
            service.change_password,
            auth.user.id,
            auth.session_id,
            req.current_password,
            req.new_password,
        )
        for sid in revoked_ids:
            await ws_hub.disconnect_session(sid)
        return ChangePasswordResponse(revoked_other_sessions=len(revoked_ids))

    @app.get("/api/admin/sessions", response_model=list[SessionOut])
    def list_sessions(_admin: AuthenticatedUser = Depends(require_admin)) -> list[SessionOut]:
        return service.list_sessions()

    @app.post("/api/admin/sessions/{session_id}/revoke", response_model=SessionOut)
    async def revoke_session(
        session_id: str,
        _admin: AuthenticatedUser = Depends(require_admin),
    ) -> SessionOut:
        revoked = await run_in_threadpool(service.revoke_session, session_id)
        await ws_hub.disconnect_session(session_id)
        return revoked

    @app.get("/api/catalog", response_model=CatalogSnapshotOut)
    def get_catalog(
        auth: AuthenticatedUser | None = Depends(get_optional_auth),
    ) -> CatalogSnapshotOut:
        role = auth.user.role if auth is not None else "viewer"
        return service.get_catalog(role)

    @app.get("/api/changes", response_model=ChangesResponseOut)
    def get_changes(
        since: int = Query(default=0, ge=0),
        auth: AuthenticatedUser | None = Depends(get_optional_auth),
    ) -> ChangesResponseOut:
        role = auth.user.role if auth is not None else "viewer"
        return service.get_changes(since=since, role=role)

    @app.post("/api/categories", response_model=CategoryMutationOut, status_code=201)
    async def create_category(
        req: CategoryCreateRequest,
        admin: AuthenticatedUser = Depends(require_admin),
    ) -> CategoryMutationOut:
        result = await run_in_threadpool(service.create_category, req, admin.user)
        if not result.replayed and result.event is not None:
            await ws_hub.broadcast_event(result.event)
        return result

    @app.patch("/api/categories/{category_id}", response_model=CategoryMutationOut)
    async def update_category(
        category_id: int,
        req: CategoryUpdateRequest,
        admin: AuthenticatedUser = Depends(require_admin),
    ) -> CategoryMutationOut:
        result = await run_in_threadpool(service.update_category, category_id, req, admin.user)
        if not result.replayed and result.event is not None:
            await ws_hub.broadcast_event(result.event)
        return result

    @app.delete("/api/categories/{category_id}", response_model=CategoryDeleteOut)
    async def delete_category(
        category_id: int,
        expected_version: int = Query(..., ge=1),
        mutation_id: str | None = Query(default=None, min_length=1, max_length=128),
        admin: AuthenticatedUser = Depends(require_admin),
    ) -> CategoryDeleteOut:
        result = await run_in_threadpool(
            service.delete_category,
            category_id,
            expected_version=expected_version,
            mutation_id=mutation_id,
            actor=admin.user,
        )
        if not result.replayed:
            await ws_hub.broadcast_event(result.event)
        return result

    @app.post("/api/items", response_model=ItemMutationOut, status_code=201)
    async def create_item(
        req: ItemCreateRequest,
        admin: AuthenticatedUser = Depends(require_admin),
    ) -> ItemMutationOut:
        result = await run_in_threadpool(service.create_item, req, admin.user)
        if not result.replayed and result.event is not None:
            await ws_hub.broadcast_event(result.event)
        return result

    @app.patch("/api/items/{item_id}", response_model=ItemMutationOut)
    async def update_item(
        item_id: int,
        req: ItemUpdateRequest,
        admin: AuthenticatedUser = Depends(require_admin),
    ) -> ItemMutationOut:
        result = await run_in_threadpool(service.update_item, item_id, req, admin.user)
        if not result.replayed and result.event is not None:
            await ws_hub.broadcast_event(result.event)
        return result

    @app.patch("/api/items/{item_id}/price", response_model=ItemMutationOut)
    async def update_item_price(
        item_id: int,
        req: PriceUpdateRequest,
        admin: AuthenticatedUser = Depends(require_admin),
    ) -> ItemMutationOut:
        result = await run_in_threadpool(service.update_item_price, item_id, req, admin.user)
        if not result.replayed and result.event is not None:
            await ws_hub.broadcast_event(result.event)
        return result

    @app.delete("/api/items/{item_id}", response_model=ItemDeleteOut)
    async def delete_item(
        item_id: int,
        expected_version: int = Query(..., ge=1),
        mutation_id: str | None = Query(default=None, min_length=1, max_length=128),
        admin: AuthenticatedUser = Depends(require_admin),
    ) -> ItemDeleteOut:
        result = await run_in_threadpool(
            service.delete_item,
            item_id,
            expected_version=expected_version,
            mutation_id=mutation_id,
            actor=admin.user,
        )
        if not result.replayed:
            await ws_hub.broadcast_event(result.event)
        return result

    @app.get("/api/history", response_model=HistoryResponseOut)
    def get_history(
        category_id: int | None = Query(default=None, ge=1),
        item_id: int | None = Query(default=None, ge=1),
        since: str | None = Query(default=None),
        until: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
        _admin: AuthenticatedUser = Depends(require_admin),
    ) -> HistoryResponseOut:
        return service.get_history(
            category_id=category_id,
            item_id=item_id,
            since=since,
            until=until,
            limit=limit,
            offset=offset,
        )

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket) -> None:
        auth_header = websocket.headers.get("authorization", "")
        token: str | None = None
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:].strip()

        await websocket.accept()
        session_id: str | None = None
        user_id: int | None = None
        role = "viewer"

        if token is None:
            try:
                first_msg = await asyncio.wait_for(websocket.receive_json(), timeout=5.0)
            except (TimeoutError, ValueError, WebSocketDisconnect, RuntimeError):
                await websocket.close(code=4401, reason="Authentication or subscribe required")
                return
            if not isinstance(first_msg, dict):
                await websocket.close(code=1003, reason="Invalid handshake message")
                return

            msg_type = first_msg.get("type")
            if msg_type == "subscribe":
                pass  # Anonymous read-only viewer
            elif msg_type == "auth":
                raw_tok = first_msg.get("token")
                token = raw_tok.strip() if isinstance(raw_tok, str) else ""
            else:
                await websocket.close(code=1003, reason="Expected 'subscribe' or 'auth' message")
                return

        if token is not None:
            if not token:
                await websocket.close(code=4401, reason="Invalid or revoked session")
                return
            try:
                auth = await run_in_threadpool(service.verify_access_token, token)
            except UnauthorizedError:
                await websocket.close(code=4401, reason="Invalid or revoked session")
                return
            session_id = auth.session_id
            user_id = auth.user.id
            role = auth.user.role

        client = WebSocketClient(
            websocket=websocket,
            session_id=session_id,
            user_id=user_id,
            role=role,
        )
        await ws_hub.register(client)
        try:
            snapshot = await run_in_threadpool(service.get_changes, since=0, role=role)
            await websocket.send_json(
                {
                    "type": "connected",
                    "mode": "admin" if role == "admin" else "viewer",
                    "revision": snapshot.current_revision,
                    "last_price_update": snapshot.last_price_update,
                    "server_time": snapshot.server_time,
                }
            )
            while True:
                msg = await websocket.receive_json()
                if isinstance(msg, dict) and msg.get("type") == "ping":
                    state = await run_in_threadpool(service.health)
                    await websocket.send_json(
                        {
                            "type": "pong",
                            "revision": state.revision,
                            "server_time": utc_now_iso(),
                        }
                    )
                else:
                    await websocket.send_json(
                        {
                            "type": "error",
                            "code": "read_only_channel",
                            "message": "WebSocket is broadcast-only. Use the REST API for writes.",
                        }
                    )
        except (WebSocketDisconnect, RuntimeError):
            pass
        except ValueError:
            try:
                await websocket.close(code=1003, reason="Invalid JSON message")
            except (WebSocketDisconnect, RuntimeError, OSError) as exc:
                logger.debug(
                    "WebSocket close after invalid JSON failed (session=%s): %s",
                    client.session_id or "anonymous",
                    exc,
                )
        finally:
            await ws_hub.unregister(client)
    return app
