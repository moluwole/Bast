#!/usr/bin/env bash
# Benchmark Bast against the hand-written FastAPI equivalent (bench/fastapi_shop.py) on the shop.
#
#   uv pip install fastapi --python .venv/bin/python     # or: pip install -e ".[postgres,bench]"
#   bench/run.sh                                         # needs docker; takes about 3 minutes
#
# Everything runs from containers or the repo's own virtualenv; nothing is installed on the host:
#   - Postgres 16 in a throwaway container, published on a free localhost port
#   - oha (https://github.com/hatoo/oha) in a throwaway container, reaching the apps through
#     host.docker.internal (Docker Desktop on macOS has no --network host)
#   - each app under Granian, 1 worker, on the host
# Every container and process this script starts is removed on exit.
#
# Variables: DURATION (default 30s), CONNECTIONS (64), PY (the virtualenv's python, .venv/bin/python)
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${PY:-$ROOT/.venv/bin/python}"
BIN="$(dirname "$PY")"
DURATION="${DURATION:-30s}"
CONNECTIONS="${CONNECTIONS:-64}"
PG_IMAGE="postgres:16"
OHA_IMAGE="ghcr.io/hatoo/oha:1.17.0"
WORK="$(mktemp -d)"
RAW="$WORK/raw"
mkdir -p "$RAW"
PG="bast-bench-pg-$$"
APP_PID=""

cleanup() {
  [ -n "$APP_PID" ] && kill "$APP_PID" 2>/dev/null || true
  docker rm -f "$PG" >/dev/null 2>&1 || true
  rm -rf "$WORK"
}
trap cleanup EXIT

free_port() { "$PY" -c "import socket; s = socket.socket(); s.bind(('127.0.0.1', 0)); print(s.getsockname()[1])"; }
psql() { docker exec -i "$PG" psql -q -U postgres -v ON_ERROR_STOP=1 "$@"; }

PGPORT="$(free_port)"
docker run -d --rm --name "$PG" -e POSTGRES_PASSWORD=bench -p "127.0.0.1:$PGPORT:5432" "$PG_IMAGE" >/dev/null
# The image starts a temporary server to initialise, then restarts: wait for the second "ready".
for _ in $(seq 60); do
  [ "$(docker logs "$PG" 2>&1 | grep -c 'ready to accept connections')" -ge 2 ] && break
  sleep 1
done

export DATABASE_URL="postgresql+asyncpg://postgres:bench@127.0.0.1:$PGPORT/postgres"
export APP_KEY="$("$PY" -c 'import secrets; print(secrets.token_urlsafe(48))')"
export PYTHONPATH="$ROOT"

echo "== schema (panther migration:create + migration:run) and seed"
(cd "$WORK" && APP_MODULE=examples.shop.app:app "$BIN/panther" migration:create -m bench && APP_MODULE=examples.shop.app:app "$BIN/panther" migration:run)
SEED="$("$PY" "$ROOT/bench/seed.py")"
TOKEN="$(echo "$SEED" | "$PY" -c 'import json,sys; print(json.load(sys.stdin)["manager_token"])')"

oha() { docker run --rm --add-host host.docker.internal:host-gateway "$OHA_IMAGE" --no-tui --output-format json "$@"; }

run_app() { # name, module:attr
  local name="$1" spec="$2" port
  port="$(free_port)"
  echo "== $name on :$port"
  (cd "$ROOT" && exec "$BIN/granian" --interface asgi --workers 1 --host 127.0.0.1 --port "$port" "$spec") >"$WORK/$name.log" 2>&1 &
  APP_PID=$!
  for _ in $(seq 40); do
    curl -s -o /dev/null "http://127.0.0.1:$port/api/orders" && break
    sleep 0.5
  done
  local base="http://host.docker.internal:$port"
  local auth=(-H "Authorization: Bearer $TOKEN")

  # a fresh state for every app: all approve-pool orders pending, no audit rows
  psql -c "UPDATE orders SET status = 'pending' WHERE organization_id = 2; TRUNCATE bast_audit_entries" >/dev/null
  echo "-- warm-up"
  oha -z 5s -c "$CONNECTIONS" "${auth[@]}" -H "X-Organization: 1" "$base/api/orders?first=25" >/dev/null
  echo "-- GET /api/orders?first=25 ($DURATION, c=$CONNECTIONS)"
  oha -z "$DURATION" -c "$CONNECTIONS" "${auth[@]}" -H "X-Organization: 1" "$base/api/orders?first=25" >"$RAW/$name-list.json"
  echo "-- POST /api/orders/{id}/approve ($DURATION, c=$CONNECTIONS)"
  oha -z "$DURATION" -c "$CONNECTIONS" -m POST "${auth[@]}" -H "X-Organization: 2" \
    --rand-regex-url "$base/api/orders/[12][0-9]{6}/approve" >"$RAW/$name-approve.json"
  psql -At -c "SELECT 'approved ' || count(*) FILTER (WHERE status = 'approved') FROM orders WHERE organization_id = 2" >"$RAW/$name-approved.txt"
  psql -At -c "SELECT outcome || ' ' || count(*) FROM bast_audit_entries GROUP BY outcome ORDER BY outcome" >>"$RAW/$name-approved.txt"
  kill "$APP_PID" 2>/dev/null || true
  wait "$APP_PID" 2>/dev/null || true
  APP_PID=""
}

run_app bast examples.shop.app:app
run_app fastapi bench.fastapi_shop:app

psql -At -c "SHOW server_version" >"$RAW/pg-version.txt"
"$PY" "$ROOT/bench/report.py" "$RAW" "$ROOT/bench/RESULTS.md" "$DURATION" "$CONNECTIONS" "$PG_IMAGE" "$OHA_IMAGE"
echo "== wrote $ROOT/bench/RESULTS.md"
