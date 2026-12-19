from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app.config import Settings
from backend.app.main import create_app
from backend.app.security import LoginRateLimiter
from backend.app.seed import seed_database


@dataclass
class FakeClock:
    now: float = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@dataclass
class ApiEnv:
    client: TestClient
    credentials: dict[str, str]
    clock: FakeClock

    def login_tokens(self, username: str, device_label: str = "pytest-pc") -> dict[str, object]:
        resp = self.client.post(
            "/api/auth/login",
            json={
                "username": username,
                "password": self.credentials[username],
                "device_label": device_label,
            },
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    def auth_header(self, username: str, device_label: str = "pytest-pc") -> dict[str, str]:
        tokens = self.login_tokens(username, device_label=device_label)
        return {"Authorization": f"Bearer {tokens['access_token']}"}


@pytest.fixture()
def temp_db(tmp_path: Path) -> Path:
    """Provide an isolated SQLite database path per test."""
    return tmp_path / "pricing_test.db"


@pytest.fixture()
def api_env(temp_db: Path) -> Iterator[ApiEnv]:
    """Spin up a seeded FastAPI app (1 admin + 6 viewers + sample copper/CTS rates)."""
    created = seed_database(temp_db, with_sample=True)
    creds = {username: password for username, _role, password in created}
    settings = Settings(
        db_path=temp_db,
        jwt_secret="t" * 48,
        access_token_minutes=20,
        refresh_token_days=60,
        max_price_paise=1_000_000_000,
        app_env="test",
    )
    clock = FakeClock()
    limiter = LoginRateLimiter(
        max_user_attempts=5,
        max_ip_attempts=20,
        window_seconds=300,
        clock=clock,
    )
    app = create_app(settings, rate_limiter=limiter)
    with TestClient(app) as client:
        yield ApiEnv(client=client, credentials=creds, clock=clock)
