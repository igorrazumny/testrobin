#!/bin/bash
set -e

echo "Starting TestRobin..."

# Start nginx in background
nginx -g "daemon on;"

# Single worker required — WebSocket state is in-process
exec uvicorn backend.main:app \
    --host 0.0.0.0 \
    --port "${PORT:-8100}" \
    --workers 1 \
    --log-level info
