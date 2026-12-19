from __future__ import annotations

from pathlib import Path

import pytest

from backend.app.config import load_settings


def test_load_settings_valid(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    db_file = tmp_path / "custom.db"
    secret = "a" * 40
    monkeypatch.setenv("PRICING_DB_PATH", str(db_file))
    monkeypatch.setenv("PRICING_JWT_SECRET", secret)
    monkeypatch.setenv("PRICING_ACCESS_TOKEN_MINUTES", "15")
    monkeypatch.setenv("PRICING_REFRESH_TOKEN_DAYS", "45")
    monkeypatch.setenv("PRICING_MAX_PRICE_PAISE", "50000000")
    monkeypatch.setenv("PRICING_ENV", "PRODUCTION")

    settings = load_settings()

    assert settings.db_path == db_file
    assert settings.jwt_secret == secret
    assert settings.access_token_minutes == 15
    assert settings.refresh_token_days == 45
    assert settings.max_price_paise == 50000000
    assert settings.app_env == "production"


@pytest.mark.parametrize("bad_secret", ["", "too-short-secret", "x" * 31])
def test_load_settings_rejects_missing_or_short_secret(
    monkeypatch: pytest.MonkeyPatch,
    bad_secret: str,
) -> None:
    if bad_secret:
        monkeypatch.setenv("PRICING_JWT_SECRET", bad_secret)
    else:
        monkeypatch.delenv("PRICING_JWT_SECRET", raising=False)

    with pytest.raises(RuntimeError, match="PRICING_JWT_SECRET"):
        load_settings()


@pytest.mark.parametrize(
    "env_key",
    [
        "PRICING_ACCESS_TOKEN_MINUTES",
        "PRICING_REFRESH_TOKEN_DAYS",
        "PRICING_MAX_PRICE_PAISE",
    ],
)
def test_load_settings_rejects_non_positive_limits(
    monkeypatch: pytest.MonkeyPatch,
    env_key: str,
) -> None:
    monkeypatch.setenv("PRICING_JWT_SECRET", "s" * 32)
    monkeypatch.setenv(env_key, "0")

    with pytest.raises(RuntimeError, match="positive integers"):
        load_settings()
