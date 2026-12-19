FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PRICING_DB_PATH=/data/pricing.db \
    PRICING_ENV=production

# Install backend runtime dependencies only (cached across source edits).
# pyproject.toml sets [tool.uv] package = false, so source code is not needed yet.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --extra backend

# Copy only runtime shared and backend packages (includes seed.py & manage_users.py).
COPY shared ./shared
COPY backend/__init__.py ./backend/__init__.py
COPY backend/app ./backend/app

# Exists for local Docker runs; Railway mounts its persistent volume over /data.
RUN mkdir -p /data

EXPOSE 8000

# - `exec` makes uvicorn PID 1 so SIGTERM triggers a clean FastAPI/SQLite shutdown.
# - `--workers 1` keeps the in-memory WebSocket hub and SQLite WAL writes in one process.
# - `--proxy-headers` reads forwarded client IPs behind Railway's proxy for rate limiting.
# - Runs as default root because Railway typically mounts volumes owned by root:root.
CMD ["sh", "-c", "exec uvicorn backend.app.main:create_app --factory --host 0.0.0.0 --port ${PORT:-8000} --workers 1 --proxy-headers --forwarded-allow-ips='*'"]