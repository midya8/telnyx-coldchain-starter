"""Wire protocol: telemetry envelope (schema/telemetry.v1.schema.json) and HMAC request signing.

Must match edge/src/core/auth.ts byte for byte; schema/auth-test-vectors.json is checked by
both test suites.

    K_dev     = HMAC-SHA256(master_key, "coldchain/device-key/v1|<device_id>|<kid>")   (server side)
    signature = HMAC-SHA256(K_dev, "CC1\\n<device_id>\\n<kid>\\n<timestamp ms>\\n<sha256(body) hex>")

The device only ever holds K_dev, never the master key.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

SIG_VERSION = "CC1"
SCHEMA_VERSION = 1


def derive_device_key(master_key_hex: str, device_id: str, kid: str) -> bytes:
    """Server-side derivation; used by tests and offline provisioning tools, never on a device."""
    master = bytes.fromhex(master_key_hex)
    if len(master) < 32:
        raise ValueError("master key must be at least 32 bytes")
    return hmac.new(master, f"coldchain/device-key/v1|{device_id}|{kid}".encode(), hashlib.sha256).digest()


def body_sha256(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def canonical_string(device_id: str, kid: str, timestamp: str, body_hash: str) -> str:
    return f"{SIG_VERSION}\n{device_id}\n{kid}\n{timestamp}\n{body_hash}"


def sign(device_key: bytes, canonical: str) -> str:
    return hmac.new(device_key, canonical.encode(), hashlib.sha256).hexdigest()


def signed_headers(device_id: str, kid: str, device_key: bytes, body: bytes, now_ms: int) -> dict[str, str]:
    ts = str(now_ms)
    return {
        "x-device-id": device_id,
        "x-key-id": kid,
        "x-timestamp": ts,
        "x-signature": sign(device_key, canonical_string(device_id, kid, ts, body_sha256(body))),
    }


def build_envelope(
    *,
    device_id: str,
    seq_epoch: int,
    readings: list[dict[str, Any]],
    sent_at: int,
    boot_id: str | None = None,
    fw: str | None = None,
    queue_depth: int | None = None,
    cmd_acks: list[str] | None = None,
) -> dict[str, Any]:
    env: dict[str, Any] = {
        "v": SCHEMA_VERSION,
        "device_id": device_id,
        "seq_epoch": seq_epoch,
        "sent_at": sent_at,
    }
    if boot_id:
        env["boot_id"] = boot_id
    if fw:
        env["fw"] = fw
    if queue_depth is not None:
        env["queue_depth"] = queue_depth
    if cmd_acks:
        env["cmd_acks"] = cmd_acks[:20]
    env["readings"] = readings
    return env


def encode(obj: Any) -> bytes:
    """Compact JSON: every byte here is paid for on the cellular link."""
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode()
