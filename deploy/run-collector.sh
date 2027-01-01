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

# Pin nodes to chosen pseudonyms: "real-name=shown-name", space separated.
# Optional: any node without a pin is assigned spark-a, spark-b, ... itself.
if [[ -n "${SPARK_ALIASES:-}" ]]; then
  for pair in $SPARK_ALIASES; do
    args+=(--alias "$pair")
  done
elif [[ -n "${SPARK_ALIAS_FILE:-}" ]]; then
  args+=(--alias-file "$SPARK_ALIAS_FILE")
fi

# Remember auto-assigned labels so a restart does not renumber the cluster.
if [[ -n "${SPARK_ALIAS_STATE:-}" ]]; then
  args+=(--alias-state "$SPARK_ALIAS_STATE")
fi

if [[ -n "${SPARK_PSEUDONYM_PREFIX:-}" ]]; then
  args+=(--pseudonym-prefix "$SPARK_PSEUDONYM_PREFIX")
fi

# Only for a private dashboard: publish real hostnames instead of pseudonyms.
if [[ -n "${SPARK_NO_OBFUSCATE:-}" ]]; then
  args+=(--no-obfuscate)
fi

if [[ -n "${SPARK_STALE_AFTER:-}" ]]; then
  args+=(--stale-after "$SPARK_STALE_AFTER")
fi

if [[ -n "${SPARK_VERBOSE:-}" ]]; then
  args+=(--verbose)
fi

exec /usr/bin/python3 "$SPARK_APP" "${args[@]}"
