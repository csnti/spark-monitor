#!/usr/bin/env bash
# ExecStart wrapper for the collector systemd unit.
#
# Env comes from /etc/spark-monitor/collector.env (0600) so the ingest token
# never appears in `ps` or in the unit file. Optional variables are skipped
# entirely when unset, which keeps this portable across hosts.
set -euo pipefail

: "${SPARK_BIND:=0.0.0.0}"
: "${SPARK_PORT:=8787}"
: "${SPARK_INGEST_TOKEN:?SPARK_INGEST_TOKEN must be set in /etc/spark-monitor/collector.env}"
: "${SPARK_APP:=/opt/spark-monitor/collector/app.py}"

args=(--host "$SPARK_BIND" --port "$SPARK_PORT")

if [[ -n "${SPARK_CORS_ORIGIN:-}" ]]; then
  args+=(--cors-origin "$SPARK_CORS_ORIGIN")
fi

if [[ -n "${SPARK_NODES:-}" ]]; then
  for node in $SPARK_NODES; do
    args+=(--node "$node")
  done
fi

# Publish nodes under pseudonyms: "real-name=shown-name", space separated.
if [[ -n "${SPARK_ALIASES:-}" ]]; then
  for pair in $SPARK_ALIASES; do
    args+=(--alias "$pair")
  done
elif [[ -n "${SPARK_ALIAS_FILE:-}" ]]; then
  args+=(--alias-file "$SPARK_ALIAS_FILE")
fi

if [[ -n "${SPARK_STALE_AFTER:-}" ]]; then
  args+=(--stale-after "$SPARK_STALE_AFTER")
fi

if [[ -n "${SPARK_VERBOSE:-}" ]]; then
  args+=(--verbose)
fi

exec /usr/bin/python3 "$SPARK_APP" "${args[@]}"
