#!/usr/bin/env bash
# Publish the static front-end to S3 (bucket is private; CloudFront reads it
# through OAC). Four small objects, all short-cached so a redeploy is visible
# in under a minute without an invalidation.
#
#   ./deploy/s3-sync.sh <bucket-name> [api-base-url]
#
# Example:
#   ./deploy/s3-sync.sh spark-monitor-web https://api.spark.example.com
set -euo pipefail

BUCKET="${1:?usage: s3-sync.sh <bucket> [api-base-url]}"
API_BASE="${2:-}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$ROOT/web"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

cp "$SRC/index.html" "$SRC/app.js" "$SRC/app.css" "$TMP/"
printf 'window.SPARK_CONFIG = { apiBase: "%s" };\n' "$API_BASE" > "$TMP/config.js"

CACHE="public, max-age=60, must-revalidate"

put() { # put <file> <content-type>
  aws s3 cp "$TMP/$1" "s3://$BUCKET/$1" \
    --content-type "$2" \
    --cache-control "$CACHE" \
    --metadata-directive REPLACE
}

put index.html "text/html; charset=utf-8"
put app.js     "application/javascript; charset=utf-8"
put app.css    "text/css; charset=utf-8"
put config.js  "application/javascript; charset=utf-8"

cat <<EOF
Published to s3://$BUCKET/
  index.html  app.js  app.css   (cache 60s)
  config.js                     apiBase=$API_BASE

CloudFront: set "Default root object" to index.html for the root URL.
EOF
