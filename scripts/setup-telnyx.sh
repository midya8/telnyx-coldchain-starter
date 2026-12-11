#!/usr/bin/env bash
# One-time Telnyx setup for the backend, then deploy it. Safe to re-run: every step
# checks first and skips what already exists (it never rotates a secret silently).
#
# Prerequisites:
#   - telnyx-edge installed (scripts/install-telnyx-edge.sh) and authenticated:
#       telnyx-edge auth api-key set "$TELNYX_API_KEY"
#   - openssl
#
# Usage:
#   scripts/setup-telnyx.sh                         generated secrets also go to ./.secrets.local (0600)
#   scripts/setup-telnyx.sh --bws-project <id>      ...or to Bitwarden Secrets Manager instead
set -euo pipefail

BWS_PROJECT=""
if [[ "${1:-}" == "--bws-project" ]]; then BWS_PROJECT="${2:?project id}"; fi
export TELNYX_NO_UPDATE_CHECK=1
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT/edge"
TOML=telnyx.toml
UUID_RE='[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
step() { printf '\n== %s\n' "$*"; }

command -v telnyx-edge >/dev/null || { echo "telnyx-edge not found: run scripts/install-telnyx-edge.sh" >&2; exit 1; }
telnyx-edge status >/dev/null 2>&1 || { echo "telnyx-edge is not authenticated: telnyx-edge auth api-key set <key>" >&2; exit 1; }

step "1/6 Register the function (func_id)"
if grep -q '^\[edge_compute\]' "$TOML"; then
  echo "already registered: $(grep -E '^func_id' "$TOML")"
else
  tmp="$(mktemp -d)"
  (cd "$tmp" && telnyx-edge new-func --actor --name coldchain-ingest >/dev/null)
  block="$(awk '/^\[edge_compute\]/{f=1;print;next} f&&/^\[/{f=0} f' "$tmp/coldchain-ingest/telnyx.toml")"
  [[ -n "$block" ]] || { echo "new-func did not write an [edge_compute] block" >&2; exit 1; }
  printf '\n%s\n' "$block" >> "$TOML"
  rm -rf "$tmp"
  echo "registered: $(grep -E '^func_id' "$TOML")"
fi

step "2/6 KV namespace for registry, config and SIM cache"
if grep -q '00000000-0000-0000-0000-000000000000' "$TOML"; then
  out="$(telnyx-edge storage kv create --name coldchain-registry 2>&1)"
  id="$(grep -Eo "$UUID_RE" <<<"$out" | head -1 || true)"
  [[ -n "$id" ]] || { echo "could not read the namespace id from: $out" >&2; exit 1; }
  sed -i.bak "s/00000000-0000-0000-0000-000000000000/$id/" "$TOML" && rm -f "$TOML.bak"
  echo "created KV namespace $id (written to telnyx.toml)"
else
  echo "already set: $(grep -A1 'storage.kv.REGISTRY' "$TOML" | tail -1)"
fi

step "3/6 Secrets (generated here, stored as Telnyx secrets; values never printed)"
existing="$(telnyx-edge secrets list 2>/dev/null || true)"
for name in COLDCHAIN_DEVICE_MASTER_KEY_V1 COLDCHAIN_ADMIN_TOKEN COLDCHAIN_READ_TOKEN; do
  if grep -qw "$name" <<<"$existing"; then echo "$name exists, keeping it"; continue; fi
  value="$(openssl rand -hex 32)"
  telnyx-edge secrets add "$name" "$value" >/dev/null
  if [[ -n "$BWS_PROJECT" ]]; then
    bws secret create "$name" "$value" "$BWS_PROJECT" >/dev/null
    echo "$name created (copy in Bitwarden project $BWS_PROJECT)"
  else
    (umask 077; printf '%s=%s\n' "$name" "$value" >> "$ROOT/.secrets.local")
    echo "$name created (copy in .secrets.local: move it to your secret manager, then delete the file)"
  fi
done
unset value

step "4/6 Telnyx API binding (env.TELNYX, for SIM status)"
if telnyx-edge bindings get >/dev/null 2>&1; then echo "binding exists"; else telnyx-edge bindings create; fi

step "5/6 Install dependencies and regenerate binding types"
npm ci --no-fund --no-audit >/dev/null
telnyx-edge types

step "6/6 Ship"
telnyx-edge ship
echo
echo "Next: health check, then register your first device:"
echo "  curl -fsS https://<your function host>/health/readiness"
echo "  COLDCHAIN_ADMIN_TOKEN=... uv run --project device coldchain-provision --url https://<host> --device-id cc-fridge-01 --sim-card-id <id>"
