set shell := ["bash", "-euo", "pipefail", "-c"]
set positional-arguments

# List available recipes
default:
    @just --list

# Install backend + dev dependencies (fast on Linux)
sync:
    uv sync --extra backend

# Install backend, PySide6 widget, and GUI test dependencies
sync-all:
    uv sync --extra backend --extra widget --group widget-dev

# Run pytest (forward flags, e.g. just test -- -m gui)
test *args:
    @if [ "${1:-}" = "--" ]; then shift; fi; QT_QPA_PLATFORM="${QT_QPA_PLATFORM:-offscreen}" uv run pytest "$@"

# Run offscreen PySide6 GUI tests
test-gui:
    QT_QPA_PLATFORM=offscreen uv run pytest -m gui

# Run Ruff linter (forward `-- --fix` to auto-fix)
lint *args:
    @if [ "${1:-}" = "--" ]; then shift; fi; uv run ruff check . "$@"

# Format code with Ruff
fmt:
    uv run ruff format .

# Run lint followed by the test suite
check: lint test

# Seed 1 admin + 6 viewers (idempotent)
seed *args:
    @if [ "${1:-}" = "--" ]; then shift; fi; uv run python -m backend.app.seed "$@"

# Seed default accounts + sample copper/CTS rates
seed-sample:
    uv run python -m backend.app.seed --with-sample

# Run manage_users CLI (use `--` before dashed flags)
users +args:
    @if [ "${1:-}" = "--" ]; then shift; fi; uv run python -m backend.app.manage_users "$@"

# Prompt-based password reset shortcut (revokes active sessions)
reset-password username:
    uv run python -m backend.app.manage_users reset-password "$1" --prompt

# Run FastAPI dev server (single worker keeps the in-memory WebSocket hub intact)
dev host="127.0.0.1" port="8000":
    uv run uvicorn backend.app.main:create_app --factory --reload --workers 1 --host "$1" --port "$2"

# Run FastAPI without reload (for LAN or smoke testing)
serve host="0.0.0.0" port="8000":
    uv run uvicorn backend.app.main:create_app --factory --workers 1 --host "$1" --port "$2"

# Generate build-time packaging inputs locally (default smoke-test URL)
prepare-build server_url="https://rates.example.com" version="0.1.0":
    QT_QPA_PLATFORM=offscreen uv run python packaging/windows/prepare_build.py --server-url "$1" --version "$2"