FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app

# Install backend dependencies only (cached layer)
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --extra backend

# Copy only runtime backend and shared code
COPY shared ./shared
COPY backend/app ./backend/app

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PRICING_DB_PATH=/data/pricing.db \
    PRICING_ENV=production

# Run single worker so in-memory WebSocket broadcasts reach all 7 PCs.
# --proxy-headers preserves client IPs behind Railway's edge proxy for login rate limiting.
CMD ["sh", "-c", "uvicorn backend.app.main:create_app --factory --host 0.0.0.0 --port ${PORT:-8000} --workers 1 --proxy-headers --forwarded-allow-ips='*'"]