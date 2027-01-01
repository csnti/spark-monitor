#!/usr/bin/env bash
# Install spark-monitor on a Linux host as a persistent systemd service.
#
#   sudo ./deploy/install.sh collector      # on the always-on LAN machine
#   sudo ./deploy/install.sh agent          # on each DGX Spark node
#
# Idempotent: re-running upgrades the code and restarts the unit. Existing
# /etc/spark-monitor/*.env files are never overwritten, so tokens survive.
set -euo pipefail

ROLE="${1:-}"
case "$ROLE" in
  collector|agent) ;;
  *) echo "usage: $0 {collector|agent}" >&2; exit 2 ;;
esac

if [[ $EUID -ne 0 ]]; then
  echo "run with sudo" >&2
  exit 1
fi

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DEST=/opt/spark-monitor
CONF=/etc/spark-monitor
[ -x /usr/bin/python3 ] || { echo "python3 is required" >&2; exit 1; }
PYV=$(/usr/bin/python3 -c 'import sys; print("%d.%d" % sys.version_info[:2])')
case "$PYV" in
  3.[0-7]) echo "python $PYV is too old (3.8+ required)" >&2; exit 1 ;;
esac

getent group spark >/dev/null || groupadd --system spark
getent passwd spark >/dev/null || \
  useradd --system --gid spark --no-create-home --shell /usr/sbin/nologin spark

install -d -m 0755 "$DEST" "$CONF"
chmod 0750 "$CONF"
for part in collector agent deploy web tools README.md; do
  [[ -e "$HERE/$part" ]] || continue
  rm -rf "${DEST:?}/$part"
  cp -a "$HERE/$part" "$DEST/$part"
done
chown -R root:root "$DEST"
chmod 0755 "$DEST/deploy/run-collector.sh" "$DEST/deploy/run-agent.sh" \
           "$DEST/deploy/s3-sync.sh" 2>/dev/null || true

new_token() {
  /usr/bin/python3 -c 'import secrets; print(secrets.token_urlsafe(32))'
}

# ---- role-specific config ------------------------------------------------
if [[ "$ROLE" == collector ]]; then
  ENVF="$CONF/collector.env"
  UNIONIT=spark-collector.service
  if [[ ! -f "$ENVF" ]]; then
    umask 077
    cat >"$ENVF" <<EOF
# source this by hand when you want to run the collector in the foreground
SPARK_BIND=0.0.0.0
SPARK_PORT=8787
SPARK_INGEST_TOKEN=$(new_token)
# Browser origin of the static front-end (CloudFront / CloudFront custom domain).
SPARK_CORS_ORIGIN=https://app.spark.example.com
# Only these node names may ingest. Space separated, real hostnames.
SPARK_NODES="node-1 node-2 node-3"
# Published labels are pseudonyms: every node is renamed spark-a, spark-b, ...
# in the order it first reports, so no real hostname ever reaches the browser,
# the JSON API or a screenshot. The mapping is kept in this file so a restart
# does not renumber the cluster. Pin a specific label with SPARK_ALIASES if you
# want the letters tied to physical machines, e.g.
#   SPARK_ALIASES="node-1=spark-a node-2=spark-b node-3=spark-c"
SPARK_ALIAS_STATE=/var/lib/spark-monitor/aliases.json
#SPARK_PSEUDONYM_PREFIX=spark-
# Uncomment only for a dashboard nobody outside the LAN can see.
#SPARK_NO_OBFUSCATE=1
EOF
    echo "wrote $ENVF (token generated)"
  else
    echo "kept existing $ENVF"
  fi
  chown root:spark "$ENVF"
  chmod 0640 "$ENVF"
else
  ENVF="$CONF/agent.env"
  UNIONIT=spark-agent.service
  if [[ ! -f "$ENVF" ]]; then
    umask 077
    cat >"$ENVF" <<'EOF'
# LAN address of the collector host, not the Cloudflare hostname.
SPARK_COLLECTOR_URL=http://192.168.1.50:8787/api/ingest
# Must match SPARK_INGEST_TOKEN on the collector.
SPARK_INGEST_TOKEN=replace-me
# Leave unset to use the continuously looping nvidia-smi sampler.
#SPARK_NO_GPU_LOOP=1
EOF
    echo "wrote $ENVF - set SPARK_COLLECTOR_URL and the token, then re-run"
  else
    echo "kept existing $ENVF"
  fi
  chown root:spark "$ENVF"
  chmod 0640 "$ENVF"
fi

install -m 0644 "$DEST/deploy/systemd/$UNIONIT" "/etc/systemd/system/$UNIONIT"
systemctl daemon-reload
systemctl enable "$UNIONIT" >/dev/null
systemctl restart "$UNIONIT"
sleep 1

if systemctl is-active --quiet "$UNIONIT"; then
  echo "OK  $UNIONIT is active"
else
  echo "FAILED  $UNIONIT -- journalctl -u $UNIONIT -n 40" >&2
  exit 1
fi

if [[ "$ROLE" == collector ]]; then
  PORT=$(sed -n 's/^SPARK_PORT=//p' "$ENVF")
  echo "health: $(curl -fsS "http://127.0.0.1:${PORT:-8787}/api/health" || echo 'no response')"
  cat <<EOF

Now restrict the LAN port to your subnet and loopback:

  sudo ufw allow from 192.168.1.0/24 to any port ${PORT:-8787} proto tcp
  sudo ufw deny ${PORT:-8787}/tcp
  (or the nftables equivalent: accept only 192.168.1.0/24 on 127.0.0.1/LAN)

The token agents must send:

  grep SPARK_INGEST_TOKEN $ENVF
EOF
else
  echo "collector: $(sed -n 's/^SPARK_COLLECTOR_URL=//p' "$ENVF")"
fi
