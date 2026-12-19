from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class HealthOut(BaseModel):
    status: Literal["ok"] = "ok"
    revision: int
    server_time: str


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)
    device_label: str | None = Field(default=None, max_length=100)


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=16, max_length=256)


class UserOut(BaseModel):
    id: int
    username: str
    display_name: str
    role: Literal["admin", "viewer"]


class UpdateProfileRequest(BaseModel):
    display_name: str = Field(min_length=1, max_length=100)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=10, max_length=256)


class ChangePasswordResponse(BaseModel):
    status: Literal["ok"] = "ok"
    revoked_other_sessions: int


class AuthenticatedUser(BaseModel):
    user: UserOut
    session_id: str


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int
    user: UserOut


class SessionOut(BaseModel):
    id: str
    user_id: int
    username: str
    display_name: str
    role: Literal["admin", "viewer"]
    device_label: str | None
    created_at: str
    expires_at: str
    revoked_at: str | None


class CategoryCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    sort_order: int = 0
    mutation_id: str | None = Field(default=None, min_length=1, max_length=128)


class CategoryUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    sort_order: int | None = None
    expected_version: int = Field(ge=1)
    mutation_id: str | None = Field(default=None, min_length=1, max_length=128)


class CategoryOut(BaseModel):
    id: int
    name: str
    sort_order: int
    version: int
    updated_at: str


class ItemCreateRequest(BaseModel):
    category_id: int = Field(ge=1)
    name: str = Field(min_length=1, max_length=120)
    price: str | None = Field(default=None, max_length=32)
    price_paise: int | None = None
    sort_order: int = 0
    mutation_id: str | None = Field(default=None, min_length=1, max_length=128)


class ItemUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    category_id: int | None = Field(default=None, ge=1)
    sort_order: int | None = None
    expected_version: int = Field(ge=1)
    mutation_id: str | None = Field(default=None, min_length=1, max_length=128)


class PriceUpdateRequest(BaseModel):
    price: str | None = Field(default=None, max_length=32)
    price_paise: int | None = None
    expected_version: int = Field(ge=1)
    mutation_id: str | None = Field(default=None, min_length=1, max_length=128)


class ItemOut(BaseModel):
    id: int
    category_id: int
    name: str
    current_price_paise: int
    current_price_formatted: str
    previous_price_paise: int | None = None
    previous_price_formatted: str | None = None
    sort_order: int
    version: int
    price_updated_at: str
    updated_at: str
    updated_by: int


class CategoryWithItemsOut(CategoryOut):
    items: list[ItemOut]


class CatalogSnapshotOut(BaseModel):
    revision: int
    last_price_update: str | None
    server_time: str
    categories: list[CategoryWithItemsOut]


class ChangeEventOut(BaseModel):
    revision: int
    event_type: str
    entity_type: Literal["category", "item"]
    entity_id: int
    payload: dict[str, Any]
    created_at: str


class ChangesResponseOut(BaseModel):
    current_revision: int
    last_price_update: str | None
    server_time: str
    since: int
    events: list[ChangeEventOut]


class CategoryMutationOut(BaseModel):
    revision: int
    replayed: bool
    category: CategoryOut
    event: ChangeEventOut | None = None


class CategoryDeleteOut(BaseModel):
    revision: int
    replayed: bool
    deleted_category_id: int
    deleted_item_ids: list[int]
    event: ChangeEventOut


class ItemMutationOut(BaseModel):
    revision: int
    replayed: bool
    item: ItemOut
    event: ChangeEventOut | None = None


class ItemDeleteOut(BaseModel):
    revision: int
    replayed: bool
    deleted_item_id: int
    event: ChangeEventOut


class PriceHistoryOut(BaseModel):
    id: int
    item_id: int
    category_name: str
    item_name: str
    previous_price_paise: int | None
    previous_price_formatted: str | None
    new_price_paise: int
    new_price_formatted: str
    diff_paise: int | None
    changed_by_user_id: int
    changed_by_name: str
    changed_at: str
    revision: int


class HistoryResponseOut(BaseModel):
    total: int
    limit: int
    offset: int
    entries: list[PriceHistoryOut]
