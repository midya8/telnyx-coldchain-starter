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

# Docker Hub has outages (HTTP 500 on manifest requests failed CI on 2026-12-11), so each
# image the stack needs is pulled only if missing, retried, and then copied from another
# registry under its Docker Hub name: Dapr publishes the same images on GHCR, and Google
# mirrors Docker Hub at mirror.gcr.io.
mirrors() {
  case "$1" in
    ghcr.io/* | *.*/*) ;;                                  # not on Docker Hub: no mirror
    daprio/*) echo "ghcr.io/dapr/${1#daprio/} mirror.gcr.io/$1" ;;
    */*) echo "mirror.gcr.io/$1" ;;
    *) echo "mirror.gcr.io/library/$1" ;;                  # official images, e.g. postgres
  esac
}
pull_image() {
  local img=$1 src attempt
  docker image inspect "$img" >/dev/null 2>&1 && return 0
  for attempt in 1 2 3; do
    docker pull -q "$img" >/dev/null && return 0
    echo "pull $img failed (attempt $attempt)" >&2
    sleep $((attempt * 10))
  done
  for src in $(mirrors "$img"); do
    if docker pull -q "$src" >/dev/null && docker tag "$src" "$img"; then
      echo "pulled $img from $src" >&2
      return 0
    fi
  done
  echo "could not pull $img from Docker Hub or a mirror" >&2
  return 1
}
for img in $("${COMPOSE[@]}" config --images | sort -u); do
  pull_image "$img"
done
"${COMPOSE[@]}" up -d --force-recreate --remove-orphans --wait --pull missing

for _ in $(seq 1 60); do
  if curl -fsS http://127.0.0.1:8787/health/readiness >/dev/null 2>&1; then
    echo "coldchain-ingest is up: http://127.0.0.1:8787  (dashboard read token: dev-read-token)"
    exit 0
  fi
  sleep 1
done
echo "stack started but the function did not answer /health/readiness; see: ${COMPOSE[*]} logs function-runtime" >&2
exit 1
