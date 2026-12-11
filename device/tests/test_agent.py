import json
import random
import time
from pathlib import Path

import jsonschema

from coldchain.agent import Agent, AgentConfig, Clock
from coldchain.httpclient import Response, TransportError
from coldchain.modem import ModemInfo
from coldchain.outbox import Outbox
from coldchain.protocol import body_sha256, canonical_string, sign


class Radio:
    def read(self):
        return ModemInfo(rat="LTE-M", rsrp_dbm=-101.0, rsrq_db=-12.0)


class Probe:
    def __init__(self, value=4.5):
        self.value = value

    def read(self):
        return self.value


class FakeTransport:
    """Scripted server: each call pops the next (status, body, headers) or raises."""

    def __init__(self, script):
        self.script = list(script)
        self.requests = []

    def post(self, path, body, headers):
        self.requests.append((path, json.loads(body), headers, body))
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        status, data, hdrs = item
        raw = json.dumps(data).encode()
        return Response(
            status,
            {"x-server-time": str(int(time.time() * 1000)), **hdrs},
            raw,
            len(body) + 200,
            len(raw) + 150,
            0,
            0,
            False,
            None,
            None,
            80.0,
            80.0,
        )


def make_agent(tmp_path, script, clock=None, value=4.5):
    cfg = AgentConfig(
        device_id="cc-fridge-01",
        kid="1.1",
        device_key=b"k" * 32,
        url="https://x",
        batch_max=10,
        outbox_path=str(tmp_path / "o.sqlite3"),
    )
    t = FakeTransport(script)
    a = Agent(
        cfg,
        sensor=Probe(value),
        modem=Radio(),
        outbox=Outbox(cfg.outbox_path),
        transport=t,
        clock=clock or Clock(0),
        rng=random.Random(1),
    )
    return a, t


OK = (200, {"ok": True, "n": {"accepted": 1}}, {})
SCHEMA = json.loads((Path(__file__).resolve().parents[2] / "schema" / "telemetry.v1.schema.json").read_text())


class Signal:
    def __init__(self, fields=None, error=None):
        self.fields = fields or {}
        self.error = error

    def read(self):
        if self.error:
            raise self.error
        return self.fields


def test_capture_builds_a_schema_shaped_reading_with_radio_metrics(tmp_path):
    a, _ = make_agent(tmp_path, [])
    r = a.capture()
    assert r["seq"] == 0 and r["temp_c"] == 4.5 and r["rsrp_dbm"] == -101.0
    assert r["rat"] == "LTE-M" and r["rsrq_db"] == -12.0
    assert "sinr_db" not in r  # unknown metrics are left out, not sent as null


def test_a_signed_batch_is_sent_and_acked(tmp_path):
    a, t = make_agent(tmp_path, [OK])
    a.capture()
    a.capture()
    assert a.flush() == 2
    _, env, headers, raw = t.requests[0]
    assert [r["seq"] for r in env["readings"]] == [0, 1]
    assert env["seq_epoch"] == a.outbox.seq_epoch and env["queue_depth"] == 0
    expected = sign(b"k" * 32, canonical_string("cc-fridge-01", "1.1", headers["x-timestamp"], body_sha256(raw)))
    assert headers["x-signature"] == expected
    assert a.outbox.depth() == 0


def test_network_failure_keeps_the_data_and_backs_off(tmp_path):
    a, t = make_agent(tmp_path, [TransportError("timeout")])
    a.capture()
    assert a.flush() == 0
    assert a.outbox.depth() == 1 and a.backoff_until > time.monotonic()
    assert a.flush() == 0 and len(t.requests) == 1  # still backing off: no second attempt


def test_lost_ack_resends_the_same_seq(tmp_path):
    a, t = make_agent(tmp_path, [TransportError("response lost"), OK])
    a.capture()
    a.flush()
    a.backoff_until = 0
    a.flush()
    assert [r["seq"] for r in t.requests[0][1]["readings"]] == [r["seq"] for r in t.requests[1][1]["readings"]] == [0]


def test_clock_skew_is_corrected_from_the_server_and_retried(tmp_path):
    slow = Clock(-600_000)
    a, t = make_agent(tmp_path, [(401, {"ok": False, "error": "timestamp_out_of_window"}, {}), OK], clock=slow)
    a.capture()
    assert a.flush() == 1
    assert abs(slow.offset_ms) < 5_000  # learned from x-server-time
    first_ts, second_ts = (int(r[2]["x-timestamp"]) for r in t.requests)
    assert second_ts - first_ts > 500_000
    assert a.outbox.get_meta("clock_offset_ms") is not None


def test_a_malformed_batch_is_dead_lettered_so_the_queue_moves(tmp_path):
    a, _ = make_agent(tmp_path, [(400, {"ok": False, "error": "invalid_envelope"}, {}), OK])
    a.capture()
    a.flush()
    assert a.outbox.depth() == 0 and a.outbox.dead_letter_count() == 1
    a.capture()
    assert a.flush() == 1


def test_bad_credentials_back_off_for_minutes_and_keep_data(tmp_path):
    a, _ = make_agent(tmp_path, [(401, {"ok": False, "error": "bad_signature"}, {})])
    a.capture()
    a.flush()
    assert a.outbox.depth() == 1 and a.backoff_until - time.monotonic() > 200


def test_payload_too_large_halves_the_batch(tmp_path):
    a, t = make_agent(tmp_path, [(413, {"ok": False, "error": "payload_too_large"}, {}), OK, OK])
    for _ in range(8):
        a.capture()
    a.flush()
    sizes = [len(r[1]["readings"]) for r in t.requests]
    assert sizes == [8, 4, 4]


def test_rate_limit_respects_retry_after(tmp_path):
    a, _ = make_agent(tmp_path, [(429, {"ok": False, "error": "rate_limited"}, {"retry-after": "30"})])
    a.capture()
    a.flush()
    assert 20 < a.backoff_until - time.monotonic() < 40


def test_downlink_command_is_applied_persisted_and_acked(tmp_path):
    cmd = {"id": "cmd-1", "type": "set_interval", "interval_s": 10}
    a, t = make_agent(tmp_path, [(200, {"ok": True, "cmd": [cmd]}, {}), OK])
    a.capture()
    a.flush()
    assert a.interval_s == 10 and a.outbox.get_meta("interval_s") == "10.0"
    a.capture()
    a.flush()
    assert t.requests[1][1]["cmd_acks"] == ["cmd-1"]
    assert a.pending_acks == []


def test_a_failed_probe_still_produces_a_reading(tmp_path):
    a, _ = make_agent(tmp_path, [OK], value=None)
    r = a.capture()
    assert r["temp_c"] is None


def test_a_device_without_a_probe_sends_its_other_signals_and_no_temp(tmp_path):
    a, t = make_agent(tmp_path, [OK])
    a.sensor = None
    a.signals = [
        Signal({"lat": 21.1612, "lon": -86.8515, "pos_acc_m": 8.0}),
        Signal(error=RuntimeError("gps glitch")),  # one broken signal must not cost the reading
        Signal({"accel_peak_g": 3.2, "lat": None}),  # None means "nothing to report": left out
    ]
    r = a.capture()
    assert "temp_c" not in r and r["rsrp_dbm"] == -101.0 and r["rat"] == "LTE-M"
    assert (r["lat"], r["lon"], r["pos_acc_m"], r["accel_peak_g"]) == (21.1612, -86.8515, 8.0, 3.2)
    assert a.flush() == 1
    jsonschema.validate(t.requests[0][1], SCHEMA)
