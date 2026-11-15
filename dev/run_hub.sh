#!/usr/bin/env bash
# Run the hub locally against the dev Garage (dev/setup.sh first).
cd "$(dirname "$0")/.."
set -a; . dev/.env; set +a
exec uv run --with-requirements hub/requirements.txt uvicorn hub.app:app --host 127.0.0.1 --port 8000 "$@"
