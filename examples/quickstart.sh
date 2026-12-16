#!/usr/bin/env bash
# End-to-end local demo: controller + one worker on this machine, one Python job.
# Needs only Python 3.11+ and curl. Everything lives in a temporary directory
# that is deleted on exit. Nothing is exposed beyond 127.0.0.1.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${PORT:-18787}"
BASE="http://127.0.0.1:${PORT}"
WORK="$(mktemp -d)"
PIDS=()
cleanup() { for p in "${PIDS[@]:-}"; do kill "$p" 2>/dev/null || true; done; rm -rf "$WORK"; }
trap cleanup EXIT

cd "$ROOT"
KEY="$(python3 forge_link.py init --data "$WORK/data" --url "$BASE" | tail -n 1)"

python3 forge_link.py server --data "$WORK/data" --port "$PORT" >"$WORK/server.log" 2>&1 &
PIDS+=($!)
for _ in $(seq 1 30); do curl -fs "$BASE/" -o /dev/null && break; sleep 0.3; done

# Register this machine; the response carries the worker config (and its token) once.
curl -fs -X POST "$BASE/api/nodes" -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"name":"local","kind":"pc","grants":["system.info","python.run"]}' \
  | python3 -c 'import json,sys; json.dump(json.load(sys.stdin)["config"], open(sys.argv[1], "w"))' "$WORK/worker.json"

( cd "$WORK" && python3 "$ROOT/forge_link.py" worker --config worker.json >"$WORK/worker.log" 2>&1 ) &
PIDS+=($!)

JOB="$(curl -fs -X POST "$BASE/api/jobs" -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"title":"hello","type":"python.run","compute":"cpu","target":null,"timeout":60,"payload":{"code":"import platform; print(\"ran on\", platform.node())"}}' \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')"
echo "job: $JOB"

for _ in $(seq 1 60); do
  STATE="$(curl -fs "$BASE/api/jobs/$JOB" -H "Authorization: Bearer $KEY")"
  STATUS="$(printf '%s' "$STATE" | python3 -c 'import json,sys; print(json.load(sys.stdin)["status"])')"
  case "$STATUS" in succeeded|failed|cancelled) break;; esac
  sleep 0.5
done
printf '%s' "$STATE" | python3 -m json.tool
