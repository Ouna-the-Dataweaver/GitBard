#!/bin/bash

# GitLab AI Code Reviewer - Startup Script

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo "=========================================="
echo "GitLab AI Code Reviewer"
echo "=========================================="

# Check for .env file
if [ ! -f ".env" ]; then
    echo "Warning: .env file not found!"
    echo "Creating from template..."
    cp .env.example .env
    echo "Please edit .env with your GitLab credentials!"
    exit 1
fi

# Export variables from .env
set -a
source .env
set +a
export HOST="${HOST:-0.0.0.0}"
export PORT="${PORT:-8585}"

# Check for required environment variables
if [ -z "${GITBARD_GITLAB_TOKEN:-}${GITLAB_PAT:-}" ]; then
    echo "Set GITBARD_GITLAB_TOKEN for /review (or GITLAB_PAT for the legacy reviewer)."
    exit 1
fi

echo "Starting server on ${HOST}:${PORT}..."
echo "Press Ctrl+C to stop"
echo "=========================================="

uv sync --frozen
export PYTHONUNBUFFERED=1
echo "Persistent diagnostics: ${GITBARD_STATE_DIR:-$SCRIPT_DIR/.gitbard-data}/{service,launcher,console,crash}.log"
exec .venv/bin/python -u -m src.server
