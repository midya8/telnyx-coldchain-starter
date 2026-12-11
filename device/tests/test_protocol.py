import json
from pathlib import Path

import jsonschema
import pytest

from coldchain.protocol import (
    body_sha256,
    build_envelope,
    canonical_string,
    derive_device_key,
    encode,
    sign,
    signed_headers,
)

ROOT = Path(__file__).resolve().parents[2]
VECTORS = json.loads((ROOT / "schema" / "auth-test-vectors.json").read_text())["cases"]
SCHEMA = json.loads((ROOT / "schema" / "telemetry.v1.schema.json").read_text())


@pytest.mark.parametrize("v", VECTORS, ids=[v["name"] for v in VECTORS])
def test_signing_matches_the_shared_vectors(v):
    """The same vectors are checked by edge/test/auth.test.ts: device and server agree byte for byte."""
    key = derive_device_key(v["master_key_hex"], v["device_id"], v["kid"])
    assert key.hex() == v["device_key_hex"]
    assert body_sha256(v["body"].encode()) == v["body_sha256"]
    canonical = canonical_string(v["device_id"], v["kid"], v["timestamp"], v["body_sha256"])
    assert canonical == v["canonical"]
    assert sign(key, canonical) == v["signature"]


def test_signed_headers_shape():
    v = VECTORS[0]
    h = signed_headers(
        v["device_id"], v["kid"], bytes.fromhex(v["device_key_hex"]), v["body"].encode(), int(v["timestamp"])
    )
    assert h == {
        "x-device-id": v["device_id"],
        "x-key-id": v["kid"],
        "x-timestamp": v["timestamp"],
        "x-signature": v["signature"],
    }


def test_envelope_validates_against_the_published_schema():
    env = build_envelope(
        device_id="cc-fridge-01",
        seq_epoch=123,
        readings=[
            {"seq": 1, "ts": 1764700000000, "temp_c": 4.2, "rsrp_dbm": -97, "rat": "LTE"},
            {"seq": 2, "ts": 1764700030000, "temp_c": None, "rsrp_dbm": None},
        ],
        sent_at=1764700030100,
        boot_id="deadbeefcafe0001",
        fw="0.1.0",
        queue_depth=0,
        cmd_acks=["cmd-1"],
    )
    jsonschema.validate(env, SCHEMA)


def test_optional_fields_are_left_out_not_sent_as_null():
    env = build_envelope(device_id="cc-fridge-01", seq_epoch=1, readings=[], sent_at=1764700000000)
    assert set(env) == {"v", "device_id", "seq_epoch", "sent_at", "readings"}


def test_encoding_is_compact():
    assert encode({"a": 1, "b": [1, 2]}) == b'{"a":1,"b":[1,2]}'
