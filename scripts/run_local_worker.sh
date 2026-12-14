#!/usr/bin/env bash
set -euo pipefail

# Run the durable workflow worker as a separate process from the API.
# It shares PostgreSQL with the API and survives restarts without losing jobs.

exec uv run python -m test_resolution.workers.execution_worker
