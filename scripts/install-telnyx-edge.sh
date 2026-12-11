#!/usr/bin/env bash
# Install a pinned telnyx-edge CLI release, verified against its published SHA-256 sums.
#   scripts/install-telnyx-edge.sh [install dir, default ~/.local/bin]
# Pin: TELNYX_EDGE_VERSION (default below). Works on Linux and macOS, amd64 and arm64.
set -euo pipefail

VERSION="${TELNYX_EDGE_VERSION:-v0.7.3}"
DEST="${1:-$HOME/.local/bin}"

case "$(uname -s)" in
  Linux)  os=linux ;;
  Darwin) os=macos ;;
  *) echo "unsupported OS: $(uname -s)" >&2; exit 1 ;;
esac
case "$(uname -m)" in
  x86_64|amd64)  arch=amd64 ;;
  arm64|aarch64) arch=arm64 ;;
  *) echo "unsupported CPU: $(uname -m)" >&2; exit 1 ;;
esac

asset="telnyx-edge-${VERSION}-${os}-${arch}.tar.gz"
base="https://github.com/team-telnyx/edge-compute/releases/download/${VERSION}"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

curl -fsSL -o "$tmp/$asset" "$base/$asset"
curl -fsSL -o "$tmp/sums" "$base/telnyx-edge-${VERSION}-SHA256SUMS"
(cd "$tmp" && grep " ${asset}\$" sums | (shasum -a 256 -c - 2>/dev/null || sha256sum -c -))
tar -xzf "$tmp/$asset" -C "$tmp"
mkdir -p "$DEST"
install -m 0755 "$(find "$tmp" -type f -name telnyx-edge | head -1)" "$DEST/telnyx-edge"
"$DEST/telnyx-edge" --version
