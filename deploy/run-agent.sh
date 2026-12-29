#!/usr/bin/env bash
# ExecStart wrapper for the node-side agent systemd unit.
set -euo pipefail

: "${SPARK_COLLECTOR_URL:?SPARK_COLLECTOR_URL must be set in /etc/spark-monitor/agent.env}"
: "${SPARK_APP:=/opt/spark-monitor/agent/spark_push.py}"

args=(--url "$SPARK_COLLECTOR_URL")

if [[ -n "${SPARK_INTERVAL:-}" ]]; then
  args+=(--interval "$SPARK_INTERVAL")
fi

if [[ -n "${SPARK_NO_GPU_LOOP:-}" ]]; then
  args+=(--no-gpu-loop)
fi

exec /usr/bin/python3 "$SPARK_APP" "${args[@]}"
