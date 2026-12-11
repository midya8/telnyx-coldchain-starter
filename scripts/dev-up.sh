#!/usr/bin/env bash
# Boot the whole backend locally: Edge Function + Device actors + Dapr + Postgres state,
# using the stack `telnyx-edge dev` generates, plus edge/dev/compose.override.yaml for the
# dev-only secrets and mock SIMs. Needs Docker (Compose >= 2.17). First run pulls ~1 GB.
#
#   scripts/dev-up.sh          build + (re)start; serves http://127.0.0.1:8787
#   scripts/dev-up.sh down     stop, keep actor state
#   scripts/dev-up.sh reset    stop and delete actor state
set -euo pipefail

EDGE="$(cd "$(dirname "$0")/../edge" && pwd)"
cd "$EDGE"
COMPOSE=(docker compose -f .telnyx/dev/compose.yaml -f dev/compose.override.yaml)

case "${1:-up}" in
  down)  "${COMPOSE[@]}" down; exit 0 ;;
  reset) "${COMPOSE[@]}" down -v; exit 0 ;;
  up)    ;;
  *)     echo "usage: $0 [up|down|reset]" >&2; exit 2 ;;
esac

command -v telnyx-edge >/dev/null || { echo "telnyx-edge CLI not found: see README, 'Install the tools'" >&2; exit 1; }
docker info >/dev/null 2>&1 || { echo "Docker is not running" >&2; exit 1; }

TELNYX_NO_UPDATE_CHECK=1 telnyx-edge dev --generate-only
# Docker Hub sometimes answers a manifest request with HTTP 500 (it failed CI twice in a row
# on daprio images): retry the pull a few times before giving up.
for attempt in 1 2 3 4; do
  "${COMPOSE[@]}" pull --quiet && break
  [ "$attempt" = 4 ] && { echo "image pull failed 4 times" >&2; exit 1; }
  echo "image pull failed (attempt $attempt), retrying in $((attempt * 15)) s" >&2
  sleep $((attempt * 15))
done
"${COMPOSE[@]}" up -d --force-recreate --remove-orphans --wait

for _ in $(seq 1 60); do
  if curl -fsS http://127.0.0.1:8787/health/readiness >/dev/null 2>&1; then
    echo "coldchain-ingest is up: http://127.0.0.1:8787  (dashboard read token: dev-read-token)"
    exit 0
  fi
  sleep 1
done
echo "stack started but the function did not answer /health/readiness; see: ${COMPOSE[*]} logs function-runtime" >&2
exit 1
