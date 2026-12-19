from __future__ import annotations

import hashlib
import math
import secrets
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

_hasher = PasswordHasher()
# Used when a username does not exist so failed login timing stays comparable.
_DUMMY_HASH = _hasher.hash("dummy-timing-equalizer-password")
_JWT_ALGORITHM = "HS256"


@dataclass(frozen=True)
class AccessTokenPayload:
    user_id: int
    session_id: str
    role: Literal["admin", "viewer"]
    username: str
    display_name: str


def hash_password(plain_password: str) -> str:
    return _hasher.hash(plain_password)


def verify_password(password_hash: str, plain_password: str) -> bool:
    try:
        return _hasher.verify(password_hash, plain_password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def verify_password_dummy(plain_password: str) -> None:
    verify_password(_DUMMY_HASH, plain_password)


def generate_refresh_token() -> str:
    return secrets.token_urlsafe(48)


def hash_refresh_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def create_access_token(
    *,
    user_id: int,
    session_id: str,
    role: str,
    username: str,
    display_name: str,
    secret: str,
    ttl_minutes: int,
) -> tuple[str, int]:
    now = datetime.now(UTC)
    expires_at = now + timedelta(minutes=ttl_minutes)
    payload = {
        "sub": str(user_id),
        "sid": session_id,
        "role": role,
        "username": username,
        "display_name": display_name,
        "type": "access",
        "iat": int(now.timestamp()),
        "exp": int(expires_at.timestamp()),
    }
    token = jwt.encode(payload, secret, algorithm=_JWT_ALGORITHM)
    return token, ttl_minutes * 60


def decode_access_token(token: str, secret: str) -> AccessTokenPayload:
    payload = jwt.decode(
        token,
        secret,
        algorithms=[_JWT_ALGORITHM],
        options={"require": ["sub", "sid", "role", "exp", "iat", "type"]},
    )
    if payload.get("type") != "access":
        raise jwt.InvalidTokenError("Unexpected token type.")

    role = payload.get("role")
    if role not in ("admin", "viewer"):
        raise jwt.InvalidTokenError("Invalid role claim.")

    try:
        user_id = int(payload["sub"])
    except (TypeError, ValueError) as exc:
        raise jwt.InvalidTokenError("Invalid subject claim.") from exc

    return AccessTokenPayload(
        user_id=user_id,
        session_id=str(payload["sid"]),
        role=role,
        username=str(payload.get("username", "")),
        display_name=str(payload.get("display_name", "")),
    )


class LoginRateLimiter:
    """In-memory sliding-window limiter for failed login attempts."""

    def __init__(
        self,
        *,
        max_user_attempts: int = 5,
        max_ip_attempts: int = 20,
        window_seconds: int = 300,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_user_attempts = max_user_attempts
        self._max_ip_attempts = max_ip_attempts
        self._window_seconds = window_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._user_failures: dict[tuple[str, str], deque[float]] = defaultdict(deque)
        self._ip_failures: dict[str, deque[float]] = defaultdict(deque)

    def _prune(self, bucket: deque[float], now: float) -> None:
        cutoff = now - self._window_seconds
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()

    def retry_after(self, client_ip: str, username: str) -> int | None:
        now = self._clock()
        user_key = (client_ip, username.strip().lower())
        with self._lock:
            user_bucket = self._user_failures[user_key]
            ip_bucket = self._ip_failures[client_ip]
            self._prune(user_bucket, now)
            self._prune(ip_bucket, now)

            wait_user = 0.0
            if len(user_bucket) >= self._max_user_attempts:
                wait_user = (user_bucket[0] + self._window_seconds) - now

            wait_ip = 0.0
            if len(ip_bucket) >= self._max_ip_attempts:
                wait_ip = (ip_bucket[0] + self._window_seconds) - now

            wait = max(wait_user, wait_ip)
            if wait > 0:
                return max(1, math.ceil(wait))
            return None

    def record_failure(self, client_ip: str, username: str) -> None:
        now = self._clock()
        user_key = (client_ip, username.strip().lower())
        with self._lock:
            user_bucket = self._user_failures[user_key]
            ip_bucket = self._ip_failures[client_ip]
            self._prune(user_bucket, now)
            self._prune(ip_bucket, now)
            user_bucket.append(now)
            ip_bucket.append(now)

    def record_success(self, client_ip: str, username: str) -> None:
        user_key = (client_ip, username.strip().lower())
        with self._lock:
            self._user_failures.pop(user_key, None)
