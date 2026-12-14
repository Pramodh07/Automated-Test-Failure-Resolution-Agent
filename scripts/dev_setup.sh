#!/usr/bin/env bash
set -euo pipefail

# Prepare a local development checkout. This script never writes real secrets.

uv sync
uv run ruff --version >/dev/null

if [[ ! -f .env ]]; then
  cp .env.example .env
  echo "Created .env from .env.example. Set POSTGRES_PASSWORD locally; never commit .env."
fi

# Local development roots. Production uses an encrypted volume or approved
# object-storage adapter; these directories are only for a developer machine.
mkdir -p var/object-store var/artifacts

echo
echo "Next steps:"
echo "  1. docker compose up -d db"
echo "  2. uv run alembic upgrade head"
echo "  3. set CI_WEBHOOK_SECRET in .env (the endpoint fails closed without it)"
echo "  4. drop sample CI artifacts into var/artifacts (opaque file names)"
echo "  5. uv run uvicorn test_resolution.main:app --reload"
echo "  6. uv run python -m test_resolution.workers.execution_worker"
