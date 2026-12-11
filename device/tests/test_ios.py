"""iPhone fallback, tested on the laptop with stand-ins for Pythonista's `cb`, `objc_util`,
`location`, `motion` and `console` modules. Also run under Python 3.10 (Pythonista's version):
see docs/iphone.md."""

import http.server
import json
import os
import stat
import subprocess
import sys
import threading
import time
import types
import zipfile
from pathlib import Path

import jsonschema
import pytest

from coldchain import ios, provision
from coldchain.agent import load_config
from coldchain.bench import analyze, harness
from coldchain.ios import (
    LYWSD03MMC_SERVICE,
    LYWSD03MMC_TEMP_HUM,
    IosLocation,
    IosMotion,
    IosRadio,
    Lywsd03mmc,
    parse_lywsd03mmc,
    rat_from_ios,
    run,
)
from coldchain.modem import make_modem
from coldchain.protocol import body_sha256, canonical_string, sign
from coldchain.sensors import make_sensor, make_signal

SCHEMA = json.loads((Path(__file__).resolve().parents[2] / "schema" / "telemetry.v1.schema.json").read_text())


def payload(temp_c, humidity=55, mv=2987):
    return int(round(temp_c * 100)).to_bytes(2, "little", signed=True) + bytes([humidity]) + mv.to_bytes(2, "little")


# -- stand-ins for Pythonista ----------------------------------------------------------------


class Char:
    def __init__(self, uuid):
        self.uuid, self.value = uuid, None


class Service:
    def __init__(self, uuid):
        self.uuid, self.characteristics = uuid, []


class Peripheral:
    """Answers like a LYWSD03MMC: services, then the characteristic, then notifications."""

    def __init__(self, cb, name, uuid, values=(), stream=None):
        self.cb, self.name, self.uuid, self.services = cb, name, uuid, []
        self.values, self.stream = list(values), stream

    def discover_services(self):
        self.services = [Service("180F"), Service(LYWSD03MMC_SERVICE.lower())]
        self.cb.delegate.did_discover_services(self, None)

    def discover_characteristics(self, service):
        service.characteristics = [Char("EBE0CCB7-7A0A-4B0C-8A1A-6FF2997DA3A6"), Char(LYWSD03MMC_TEMP_HUM)]
        self.cb.delegate.did_discover_characteristics(service, None)

    def set_notify_value(self, c, flag=True):
        self.cb.calls.append("notify")
        for v in self.values:
            c.value = v
            self.cb.delegate.did_update_value(c, None)
        if self.stream is not None:
            threading.Thread(target=self._stream, args=(c,), daemon=True).start()

    def _stream(self, c):
        while self.cb.delegate is not None:
            c.value = self.stream
            self.cb.delegate.did_update_value(c, None)
            time.sleep(0.05)


class FakeCB(types.ModuleType):
    CM_STATE_POWERED_ON = 5

    def __init__(self):
        super().__init__("cb")
        self.delegate, self.calls, self.nearby, self.auto_connect = None, [], [], True

    def set_central_delegate(self, d):
        self.delegate = d

    def scan_for_peripherals(self):
        self.calls.append("scan")
        for p in list(self.nearby):
            if self.delegate is not None:
                self.delegate.did_discover_peripheral(p)

    def stop_scan(self):
        self.calls.append("stop_scan")

    def connect_peripheral(self, p):
        self.calls.append(("connect", p.uuid))
        if self.auto_connect:
            self.delegate.did_connect_peripheral(p)

    def get_state(self):
        return 5

    def reset(self):
        self.calls.append("reset")
        self.delegate = None


class NSDict:
    def __init__(self, d):
        self.d = d

    def objectForKey_(self, k):  # noqa: N802
        return self.d.get(k)

    def count(self):
        return len(self.d)

    def allValues(self):  # noqa: N802
        return types.SimpleNamespace(objectAtIndex_=lambda i: list(self.d.values())[i])


class FakeObjC(types.ModuleType):
    def __init__(self, techs, data_ident):
        super().__init__("objc_util")
        self.frameworks = []
        self.info = types.SimpleNamespace(
            serviceCurrentRadioAccessTechnology=lambda: None if techs is None else NSDict(techs),
            dataServiceIdentifier=lambda: data_ident,
        )

    def load_framework(self, name):
        self.frameworks.append(name)

    def ObjCClass(self, name):  # noqa: N802
        assert name == "CTTelephonyNetworkInfo"
        return types.SimpleNamespace(alloc=lambda: types.SimpleNamespace(init=lambda: self.info))


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


# -- thermometer -----------------------------------------------------------------------------


def test_parses_the_thermometer_notification():
    assert parse_lywsd03mmc(payload(4.53, 61, 2987)) == (4.53, 61, 2.987)
    assert parse_lywsd03mmc(payload(-18.25)) == (-18.25, 55, 2.987)  # freezer: signed
    assert parse_lywsd03mmc(b"\x00\x00\x00") is None  # the characteristic's initial value, not 0.00 C
    assert parse_lywsd03mmc(None) is None
    assert parse_lywsd03mmc(payload(4.5, humidity=180)) is None


def test_finds_connects_subscribes_and_reads_the_thermometer():
    cb, clock = FakeCB(), Clock()
    other = Peripheral(cb, "Apple Watch", "AAAA")
    thermo = Peripheral(cb, "LYWSD03MMC", "BBBB", values=[payload(4.53)])
    cb.nearby = [other, thermo]
    s = Lywsd03mmc(cb_module=cb, clock=clock)
    assert s.peripheral is thermo
    assert cb.calls == ["scan", "stop_scan", ("connect", "BBBB"), "notify"]
    assert s.read() == 4.53 and s.humidity == 55 and s.battery_v == 2.987


def test_a_quiet_thermometer_reads_as_null_then_starts_over():
    cb, clock = FakeCB(), Clock()
    cb.nearby = [Peripheral(cb, "LYWSD03MMC", "BBBB", values=[payload(4.5)])]
    s = Lywsd03mmc(cb_module=cb, clock=clock, max_age_s=60, restart_after_s=180)
    clock.t += 59
    assert s.read() == 4.5
    clock.t += 2
    assert s.read() is None  # stale: null, so the server raises sensor_fault, never a frozen value
    cb.calls.clear()
    clock.t += 180
    assert s.read() is None
    assert cb.calls[:2] == ["reset", "scan"]  # rescanned and reconnected


def test_reconnects_after_a_disconnect_and_ignores_other_thermometers_when_pinned():
    cb, clock = FakeCB(), Clock()
    first = Peripheral(cb, "LYWSD03MMC", "1111")
    pinned = Peripheral(cb, "LYWSD03MMC", "2222-ab", values=[payload(5.0)])
    cb.nearby = [first, pinned]
    s = Lywsd03mmc(cb_module=cb, clock=clock, peripheral_uuid="2222-AB")
    assert s.peripheral is pinned and s.read() == 5.0
    cb.calls.clear()
    s._delegate.did_disconnect_peripheral(pinned, (7, "peer disconnected"))
    assert cb.calls[0] == ("connect", "2222-ab")


def test_make_sensor_builds_the_ble_thermometer(monkeypatch):
    cb = FakeCB()
    monkeypatch.setitem(sys.modules, "cb", cb)
    s = make_sensor("lywsd03mmc", name="LYWSD03MMC", peripheral_uuid=None)
    assert isinstance(s, Lywsd03mmc) and cb.calls == ["scan"]


# -- radio -----------------------------------------------------------------------------------


def test_maps_ios_radio_technologies_to_the_schema():
    assert rat_from_ios("CTRadioAccessTechnologyLTE") == "LTE"
    assert rat_from_ios("CTRadioAccessTechnologyNRNSA") == "NR"
    assert rat_from_ios("CTRadioAccessTechnologyEdge") == "GSM"
    assert rat_from_ios("CTRadioAccessTechnologyCDMA1x") == "unknown"
    assert rat_from_ios(None) is None


def test_reports_the_rat_of_the_line_that_carries_data(monkeypatch):
    techs = {"0000000100000001": "CTRadioAccessTechnologyNR", "0000000100000002": "CTRadioAccessTechnologyLTE"}
    objc = FakeObjC(techs, "0000000100000002")  # data on the second line (the Telnyx eSIM)
    monkeypatch.setitem(sys.modules, "objc_util", objc)
    radio = make_modem("ios")
    info = radio.read()
    assert objc.frameworks == ["CoreTelephony"]
    assert info.rat == "LTE" and info.rsrp_dbm is None


def test_no_cellular_service_or_no_coretelephony_gives_an_empty_reading():
    assert IosRadio(objc_module=FakeObjC(None, None)).read().rat is None
    assert IosRadio(objc_module=FakeObjC({"a": "CTRadioAccessTechnologyLTE"}, None)).read().rat == "LTE"
    broken = types.ModuleType("objc_util")  # no ObjCClass at all
    assert IosRadio(objc_module=broken).read().rat is None


# -- GPS and motion ----------------------------------------------------------------------------


class FakeLocation(types.ModuleType):
    def __init__(self, fix=None):
        super().__init__("location")
        self.fix = fix
        self.calls = []

    def start_updates(self):
        self.calls.append("start")

    def stop_updates(self):
        self.calls.append("stop")

    def is_authorized(self):
        return True

    def get_location(self):
        return self.fix


class FakeMotion(types.ModuleType):
    """Returns the scripted user accelerations (x, y, z in g), then stillness."""

    def __init__(self, samples=()):
        super().__init__("motion")
        self.samples = list(samples)
        self.calls = []

    def start_updates(self):
        self.calls.append("start")

    def stop_updates(self):
        self.calls.append("stop")

    def get_user_acceleration(self):
        return self.samples.pop(0) if self.samples else (0.0, 0.0, 0.0)


def test_gps_sends_a_fresh_fix_rounded_and_never_a_stale_or_invalid_one():
    now = 1_796_400_000.0
    loc = FakeLocation(
        {"latitude": 21.161234567, "longitude": -86.851512345, "horizontal_accuracy": 8.26, "timestamp": now - 5}
    )
    gps = IosLocation(location_module=loc, clock=lambda: now)
    assert gps.read() == {"lat": 21.1612, "lon": -86.8515, "pos_acc_m": 8.3}
    loc.fix["timestamp"] = now - 600  # older than max_age_s: not "where it is now"
    assert gps.read() == {}
    loc.fix.update(timestamp=now, horizontal_accuracy=-1)  # Core Location's invalid fix
    assert gps.read() == {}
    loc.fix = None  # no fix yet (indoors, or location permission not granted)
    assert gps.read() == {}
    loc.fix = {"latitude": 1.0, "longitude": 2.0}  # no timestamp or accuracy: still sent
    assert gps.read() == {"lat": 1.0, "lon": 2.0}
    gps.close()
    assert loc.calls == ["start", "stop"]


def test_motion_reports_the_peak_since_the_previous_reading():
    m = FakeMotion([(0.1, 0.0, 0.0), (0.0, 3.0, 4.0), (0.3, 0.0, 0.0)])
    imu = IosMotion(motion_module=m, start_thread=False)
    assert imu.read() == {"accel_peak_g": 0.1}  # one sample is taken at start
    imu.sample_once()
    imu.sample_once()
    assert imu.read() == {"accel_peak_g": 5.0}  # |(0, 3, 4)| = 5 g: a drop between two readings
    assert imu.read() == {}  # each read starts a new window
    m.samples = [(60.0, 0.0, 0.0)]
    imu.sample_once()
    assert imu.read() == {"accel_peak_g": 50.0}  # clamped to the schema's range
    imu.close()
    assert m.calls == ["start", "stop"]


def test_motion_samples_in_the_background_until_closed():
    m = FakeMotion([(0.0, 0.0, 2.6)] * 5)
    imu = IosMotion(rate_hz=200, motion_module=m)
    deadline = time.monotonic() + 2
    while m.samples and time.monotonic() < deadline:
        time.sleep(0.01)
    imu.close()
    assert imu.read() == {"accel_peak_g": 2.6}
    assert imu._thread is not None and not imu._thread.is_alive()


def test_make_signal_builds_gps_and_motion_and_none_means_no_probe(monkeypatch):
    monkeypatch.setitem(sys.modules, "location", FakeLocation())
    monkeypatch.setitem(sys.modules, "motion", FakeMotion())
    assert isinstance(make_signal("ios_location"), IosLocation)
    imu = make_signal("ios_motion")
    assert isinstance(imu, IosMotion)
    imu.close()
    assert make_sensor("none") is None
    with pytest.raises(ValueError):
        make_signal("barometer")


# -- config, end to end ------------------------------------------------------------------------


def write_iphone_config(folder, url, iface, thermometer=False):
    os.makedirs(folder, exist_ok=True)
    cfg = provision.iphone_config("iphone-fridge-01", "1.1", url, "keepalive", iface, 30, thermometer)
    with open(os.path.join(folder, "agent.json"), "w") as f:
        json.dump(cfg, f)
    with open(os.path.join(folder, "device.key"), "w") as f:
        f.write("ab" * 32 + "\n")
    return os.path.join(folder, "agent.json")


def test_json_config_resolves_paths_next_to_it(tmp_path):
    path = write_iphone_config(tmp_path / "coldchain-iphone", "https://x.telnyxcompute.com", "pdp_ip0")
    cfg = load_config(path)
    assert cfg.device_key == bytes.fromhex("ab" * 32)
    assert cfg.outbox_path == str(tmp_path / "coldchain-iphone" / "outbox.sqlite3")
    assert cfg.bind_interface == "pdp_ip0" and cfg.sensor == {"type": "none"} and cfg.modem == {"type": "ios"}
    assert [s["type"] for s in cfg.signals] == ["ios_location", "ios_motion"]
    with_thermometer = provision.iphone_config("iphone-01", "1.1", "https://x", "keepalive", "pdp_ip0", 30, True)
    assert with_thermometer["sensor"]["type"] == "lywsd03mmc" and with_thermometer["signals"] == cfg.signals


class Ingest(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    received: list = []

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers["Content-Length"]))
        Ingest.received.append((self.path, dict(self.headers), body))
        out = json.dumps({"ok": True, "n": {"accepted": len(json.loads(body)["readings"])}}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args):
        pass


def run_iphone(tmp_path, monkeypatch, thermometer):
    """Run the Pythonista entry point against a local ingest server until the first POST."""
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Ingest)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    Ingest.received = []
    iface = "lo0" if sys.platform == "darwin" else ""  # exercises IP_BOUND_IF on macOS
    url = f"http://127.0.0.1:{server.server_address[1]}"
    path = write_iphone_config(tmp_path / "coldchain-iphone", url, iface, thermometer)

    fakes = types.SimpleNamespace(
        cb=FakeCB(),
        console=types.ModuleType("console"),
        location=FakeLocation(
            {"latitude": 21.16123, "longitude": -86.85151, "horizontal_accuracy": 7.0, "timestamp": time.time()}
        ),
        motion=FakeMotion([(0.0, 0.0, 2.6)]),
    )
    fakes.cb.nearby = [Peripheral(fakes.cb, "LYWSD03MMC", "BBBB", stream=payload(4.53))]
    fakes.console.idle = []
    fakes.console.set_idle_timer_disabled = fakes.console.idle.append
    for name in ("cb", "console", "location", "motion"):
        monkeypatch.setitem(sys.modules, name, getattr(fakes, name))
    monkeypatch.setitem(sys.modules, "objc_util", FakeObjC({"x": "CTRadioAccessTechnologyLTE"}, "x"))

    stop = threading.Event()
    t = threading.Thread(target=run, args=(path,), kwargs={"first_value_timeout_s": 5, "stop": stop}, daemon=True)
    t.start()
    deadline = time.monotonic() + 10
    while not Ingest.received and time.monotonic() < deadline:
        time.sleep(0.05)
    stop.set()
    t.join(20)
    server.shutdown()

    assert not t.is_alive() and Ingest.received
    req_path, headers, body = Ingest.received[0]
    headers = {k.lower(): v for k, v in headers.items()}
    assert req_path == "/v1/telemetry" and headers["x-device-id"] == "iphone-fridge-01"
    canonical = canonical_string("iphone-fridge-01", "1.1", headers["x-timestamp"], body_sha256(body))
    assert headers["x-signature"] == sign(bytes.fromhex("ab" * 32), canonical)  # same signing as the Pi
    envelope = json.loads(body)
    jsonschema.validate(envelope, SCHEMA)
    assert fakes.console.idle == [True, False]
    assert fakes.location.calls == ["start", "stop"] and fakes.motion.calls == ["start", "stop"]
    return envelope["readings"][0], fakes


def test_the_iphone_runner_sends_signed_position_and_motion_until_stopped(tmp_path, monkeypatch):
    reading, fakes = run_iphone(tmp_path, monkeypatch, thermometer=False)
    assert "temp_c" not in reading and reading["rat"] == "LTE" and reading["rsrp_dbm"] is None
    assert reading["lat"] == 21.1612 and reading["lon"] == -86.8515 and reading["pos_acc_m"] == 7.0
    assert reading["accel_peak_g"] == 2.6
    assert fakes.cb.calls == []  # no thermometer configured: Bluetooth is never touched


def test_the_iphone_runner_also_reads_a_thermometer_when_configured(tmp_path, monkeypatch):
    reading, fakes = run_iphone(tmp_path, monkeypatch, thermometer=True)
    assert reading["temp_c"] == 4.53 and reading["lat"] == 21.1612 and reading["accel_peak_g"] == 2.6
    assert fakes.cb.calls[-1] == "reset"


def test_the_iphone_runner_run_from_outside_its_folder_says_what_to_open(tmp_path):
    """On a real iPhone a loose run_iphone.py died on a bare ModuleNotFoundError instead of
    telling the user which file to open."""
    (tmp_path / "run_iphone.py").write_text(provision.IPHONE_RUNNER)
    p = subprocess.run([sys.executable, str(tmp_path / "run_iphone.py")], capture_output=True, text=True)
    assert p.returncode != 0
    assert "coldchain-iphone" in p.stderr


# -- provisioning ------------------------------------------------------------------------------


class Admin(http.server.BaseHTTPRequestHandler):
    def do_PUT(self):  # noqa: N802
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        out = json.dumps(
            {"credentials": {"device_key": "cd" * 32, "kid": "1.1"}, "registry": {"sim_card_id": "sim-123"}}
        ).encode()
        self.send_response(201)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args):
        pass


def test_provision_writes_a_pythonista_bundle(tmp_path, monkeypatch, capsys):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Admin)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("COLDCHAIN_ADMIN_TOKEN", "t")
    url = f"http://127.0.0.1:{server.server_address[1]}"
    argv = ["--url", url, "--device-id", "iphone-fridge-01", "--sim-card-id", "sim-123", "--out", str(tmp_path)]
    assert provision.main([*argv, "--platform", "iphone"]) == 0
    server.shutdown()

    out = tmp_path / "iphone-fridge-01"
    zpath = out / "coldchain-iphone-iphone-fridge-01.zip"
    names = set(zipfile.ZipFile(zpath).namelist())
    assert {"coldchain-iphone/run_iphone.py", "coldchain-iphone/agent.json", "coldchain-iphone/device.key"} <= names
    assert {f"coldchain-iphone/coldchain/{m}" for m in provision.IPHONE_MODULES} <= names
    assert {f"coldchain-iphone/coldchain/{m}" for m in provision.IPHONE_BENCH_MODULES} <= names
    assert {"coldchain-iphone/bench_iphone.py", "coldchain-iphone/bench-plan.json"} <= names
    assert not any(w in n for n in names for w in ("simulate", "provision", "observe", "analyze"))
    for secret in (zpath, out / "coldchain-iphone" / "device.key"):
        assert stat.S_IMODE(os.stat(secret).st_mode) == 0o600
    cfg = load_config(str(out / "coldchain-iphone" / "agent.json"))
    assert cfg.device_key == bytes.fromhex("cd" * 32) and cfg.bind_interface == "pdp_ip0"
    assert cfg.sensor == {"type": "none"} and [s["type"] for s in cfg.signals] == ["ios_location", "ios_motion"]
    compile((out / "coldchain-iphone" / "run_iphone.py").read_text(), "run_iphone.py", "exec")
    compile((out / "coldchain-iphone" / "bench_iphone.py").read_text(), "bench_iphone.py", "exec")
    plan = json.loads((out / "coldchain-iphone" / "bench-plan.json").read_text())
    assert plan == harness.load_plan(provision.IPHONE_BENCH_PLAN.read_text())  # the repo's plan, as JSON
    assert plan["run"]["iface"] == "pdp_ip0" and len(plan["phase"]) == 4
    assert "cd" * 32 not in capsys.readouterr().out  # the key is never printed

    # --repack ships new code to the same phone: same config and key, no server needed
    (out / "coldchain-iphone" / "coldchain" / "agent.py").write_text("stale")
    assert (
        provision.main(["--device-id", "iphone-fridge-01", "--out", str(tmp_path), "--platform", "iphone", "--repack"])
        == 0
    )
    assert (out / "coldchain-iphone" / "coldchain" / "agent.py").read_text() != "stale"
    assert load_config(str(out / "coldchain-iphone" / "agent.json")).device_key == bytes.fromhex("cd" * 32)
    assert stat.S_IMODE(os.stat(zpath).st_mode) == 0o600


@pytest.mark.skipif(sys.platform != "darwin", reason="IP_BOUND_IF is macOS/iOS")
def test_binding_to_a_missing_interface_fails_closed():
    from coldchain.httpclient import HttpClient, TransportError

    with pytest.raises(TransportError):
        HttpClient("http://127.0.0.1:9", bind_interface="pdp_ip9").post("/x", b"{}", {})


def test_the_bench_runner_run_from_outside_its_folder_says_what_to_open(tmp_path):
    (tmp_path / "bench_iphone.py").write_text(provision.IPHONE_BENCH_RUNNER)
    p = subprocess.run([sys.executable, str(tmp_path / "bench_iphone.py")], capture_output=True, text=True)
    assert p.returncode != 0 and "coldchain-iphone" in p.stderr and "bench_iphone.py" in p.stderr


# -- benchmark on the phone --------------------------------------------------------------------


def test_the_iphone_plan_fits_one_sitting_and_has_the_same_phases_as_the_pi_plan():
    root = Path(__file__).resolve().parents[2] / "bench" / "config"
    phone = harness.load_plan((root / "bytes-per-reading-iphone.toml").read_text())
    pi = harness.load_plan((root / "bytes-per-reading.toml").read_text())
    assert [(p["name"], p["mode"], p["batch"], p["interval_s"]) for p in phone["phase"]] == [
        (p["name"], p["mode"], p["batch"], p["interval_s"]) for p in pi["phase"]
    ]
    assert harness.plan_minutes(phone, quick=False) == 90 and harness.plan_minutes(phone, quick=True) < 5
    assert harness.load_plan(json.dumps(phone)) == phone  # the bundle's JSON copy reads the same


def test_interface_deltas_survive_a_32_bit_counter_wrap():
    before = {"tx_bytes": 2**32 - 100, "rx_bytes": 50, "counter_bits": 32}
    after = {"tx_bytes": 20, "rx_bytes": 150, "counter_bits": 32}
    assert analyze.iface_delta(before, after) == 120 + 100
    assert analyze.iface_delta({"tx_bytes": 1, "rx_bytes": 1}, {"tx_bytes": 3, "rx_bytes": 2}) == 3  # Linux: 64-bit
    assert analyze.iface_delta(None, after) is None


@pytest.mark.skipif(sys.platform != "darwin", reason="getifaddrs counters are the macOS/iOS path")
def test_darwin_interface_counters_count_loopback_traffic():
    before = harness.iface_counters("lo0")
    a, b = __import__("socket").socketpair()
    with a, b:
        a.sendall(b"x" * 10)  # a socketpair is not loopback IP: open a real TCP connection instead
    srv = __import__("socket").create_server(("127.0.0.1", 0))
    with srv, __import__("socket").create_connection(srv.getsockname()) as c, srv.accept()[0] as s:
        c.sendall(b"x" * 50_000)
        got = 0
        while got < 50_000:
            got += len(s.recv(65536))
    after = harness.iface_counters("lo0")
    assert before["counter_bits"] == 32 and analyze.iface_delta(before, after) >= 100_000
    assert harness.iface_counters("no-such-if0") is None


def test_the_iphone_benchmark_runs_every_phase_with_real_readings(tmp_path, monkeypatch):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Ingest)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    Ingest.received = []
    iface = "lo0" if sys.platform == "darwin" else ""
    path = write_iphone_config(tmp_path / "coldchain-iphone", f"http://127.0.0.1:{server.server_address[1]}", iface)
    plan = {
        "run": {"name": "t", "iface": iface, "settle_s": 0.2, "out_dir": "bench-out"},
        "phase": [
            {"name": "fresh", "mode": "fresh", "interval_s": 0.2, "batch": 1, "duration_s": 0.5},
            {"name": "keepalive-batch2", "mode": "keepalive", "interval_s": 0.2, "batch": 2, "duration_s": 0.5},
        ],
    }
    plan_path = tmp_path / "coldchain-iphone" / "bench-plan.json"
    plan_path.write_text(json.dumps(plan))
    console = types.ModuleType("console")
    console.idle = []
    console.set_idle_timer_disabled = console.idle.append
    location = FakeLocation(
        {"latitude": 21.16123, "longitude": -86.85151, "horizontal_accuracy": 7.0, "timestamp": time.time()}
    )
    for name, module in {"console": console, "location": location, "motion": FakeMotion([(0.0, 0.0, 3.1)])}.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setitem(sys.modules, "objc_util", FakeObjC({"x": "CTRadioAccessTechnologyLTE"}, "x"))

    out = Path(ios.bench(path, str(plan_path), quick=False))
    server.shutdown()

    assert out.parent == tmp_path / "coldchain-iphone" / "bench-out"
    lines = [json.loads(x) for x in (out / "phases.jsonl").read_text().splitlines()]
    phases = [x for x in lines if "phase" in x]
    assert [p["phase"] for p in phases] == ["fresh", "keepalive-batch2"]
    assert [x["settle_after"] for x in lines if "settle_after" in x] == ["fresh"]
    assert all(p["queue_left"] == 0 and p["readings_captured"] >= 2 for p in phases)
    if iface:
        assert phases[0]["iface_before"]["counter_bits"] == 32
    reqs = [json.loads(x) for x in (out / "requests.jsonl").read_text().splitlines()]
    assert reqs and all(r["status"] == 200 for r in reqs)
    assert {r["readings"] for r in reqs if r["phase"] == "keepalive-batch2"} <= {1, 2}
    readings = [r for _, _, body in Ingest.received for r in json.loads(body)["readings"]]
    assert readings[0]["lat"] == 21.1612 and readings[0]["rat"] == "LTE"  # real signals, not a payload stub
    assert any(r.get("accel_peak_g") == 3.1 for r in readings)
    assert console.idle == [True, False] and location.calls == ["start", "stop"]
    summary = analyze.analyze(out)  # the report reads what the phone wrote
    assert summary is not None


def test_the_benchmark_asks_for_a_quick_check_or_the_full_run():
    plan = harness.load_plan(provision.IPHONE_BENCH_PLAN.read_text())
    asked = []

    def alert(title, message, *buttons, hide_cancel_button=False):
        asked.append(buttons)
        return 1

    console = types.SimpleNamespace(alert=alert)
    assert ios._ask_quick(console, plan, harness) is True
    assert asked == [("Quick check (4 min)", "Full run (90 min)")]
