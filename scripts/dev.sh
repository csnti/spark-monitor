#!/usr/bin/env bash
# Local development: collector with static files + this machine's real agent.
# Ctrl-C stops both.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOST="${HOST:-127.0.0.1}"
PORT="${PORT:-8787}"
TOKEN="${SPARK_INGEST_TOKEN:-dev-token}"

cleanup() { jobs -p | xargs -r kill 2>/dev/null || true; }
trap cleanup EXIT INT TERM

python3 "$ROOT/collector/app.py" \
  --host "$HOST" --port "$PORT" \
  --ingest-token "$TOKEN" \
  --static-dir "$ROOT/web" &
sleep 0.6

SPARK_INGEST_TOKEN="$TOKEN" python3 "$ROOT/agent/spark_push.py" \
  --url "http://127.0.0.1:$PORT/api/ingest" \
  --node "$(hostname -s)" &
sleep 0.6

echo
echo "  dashboard : http://$HOST:$PORT/"
echo "  stream    : http://$HOST:$PORT/api/stream"
echo
wait
