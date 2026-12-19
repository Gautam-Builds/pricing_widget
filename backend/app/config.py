from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    db_path: Path
    jwt_secret: str
    access_token_minutes: int
    refresh_token_days: int
    max_price_paise: int
    app_env: str


def load_settings() -> Settings:
    db_path = Path(os.getenv("PRICING_DB_PATH", "data/pricing.db"))
    jwt_secret = os.getenv("PRICING_JWT_SECRET", "")
    app_env = os.getenv("PRICING_ENV", "production").lower()

    if len(jwt_secret) < 32:
        raise RuntimeError(
            "PRICING_JWT_SECRET must be set to a random string of at least 32 characters."
        )

    access_minutes = int(os.getenv("PRICING_ACCESS_TOKEN_MINUTES", "20"))
    refresh_days = int(os.getenv("PRICING_REFRESH_TOKEN_DAYS", "60"))
    max_price_paise = int(os.getenv("PRICING_MAX_PRICE_PAISE", "1000000000"))

    if access_minutes < 1 or refresh_days < 1 or max_price_paise < 1:
        raise RuntimeError("Token TTLs and PRICING_MAX_PRICE_PAISE must be positive integers.")

    return Settings(
        db_path=db_path,
        jwt_secret=jwt_secret,
        access_token_minutes=access_minutes,
        refresh_token_days=refresh_days,
        max_price_paise=max_price_paise,
        app_env=app_env,
    )
