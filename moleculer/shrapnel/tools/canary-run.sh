#!/usr/bin/env bash
# Canary runner for the shrapnel twin: boots the standalone broker on :4119,
# waits for health, runs tools/canary-diff.py against the live incumbent
# on :3118, then tears the twin down.
#
# Usage: SERVICE_PORT=4119 bash tools/canary-run.sh
set -euo pipefail

PORT="${SERVICE_PORT:-4119}"
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNNER="${MOLECULER_RUNNER:-$DIR/node_modules/.bin/moleculer-runner}"

cd "$DIR"

if [ ! -f dist/services/api.service.js ] || [ ! -f dist/services/shrapnel.service.js ]; then
  echo "dist/services/{api,shrapnel}.service.js missing — run: npm run build" >&2
  exit 1
fi

LOG="${CANARY_LOG:-/tmp/moleculer-shrapnel-canary.log}"

echo "[canary] booting shrapnel twin on :$PORT (standalone broker)"
SERVICE_PORT="$PORT" \
SHRAPNEL_PG_DSN="${SHRAPNEL_PG_DSN:-postgresql://pguser:pgpass@localhost:5432/nexus}" \
  "$RUNNER" --config moleculer.config.standalone.js \
  dist/services/api.service.js dist/services/shrapnel.service.js > "$LOG" 2>&1 &
TWIN_PID=$!

cleanup() {
  echo "[canary] tearing down twin (pid $TWIN_PID)"
  kill "$TWIN_PID" 2>/dev/null || true
  wait "$TWIN_PID" 2>/dev/null || true
}
trap cleanup EXIT

for i in $(seq 1 40); do
  if curl -sf --max-time 2 "http://localhost:$PORT/health" >/dev/null 2>&1; then
    echo "[canary] twin healthy after ${i}s"
    break
  fi
  if ! kill -0 "$TWIN_PID" 2>/dev/null; then
    echo "[canary] twin process died during boot — log:" >&2
    tail -30 "$LOG" >&2
    exit 1
  fi
  sleep 1
done

if ! curl -sf --max-time 2 "http://localhost:$PORT/health" >/dev/null 2>&1; then
  echo "[canary] twin never became healthy on :$PORT — log:" >&2
  tail -30 "$LOG" >&2
  exit 1
fi

echo "[canary] running canary-diff vs incumbent on :${CANARY_BASE:-http://localhost:3118}"
CANARY_BASE="${CANARY_BASE:-http://localhost:3118}" \
TWIN_BASE="http://localhost:$PORT" \
  python3 "$DIR/tools/canary-diff.py"
