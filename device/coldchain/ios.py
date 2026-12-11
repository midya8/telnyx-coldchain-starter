"""iPhone fallback: the agent under Pythonista, with a Telnyx eSIM as the cellular link.

The brief accepts a phone with a Telnyx eSIM running a script when hardware is blocked.
iOS gives apps neither a temperature sensor nor signal metrics (RSRP/RSRQ/SINR), so:

  - the real signals are the phone's own: its GPS fix (`location`, Core Location) and its
    peak acceleration between readings (`motion`, Core Motion), for a shipment tracker that
    reports where the goods are and whether they were dropped;
  - temperature is optional: a Xiaomi LYWSD03MMC Bluetooth thermometer in the fridge, read
    over GATT notifications with Pythonista's `cb` module (stock firmware, no pairing);
  - the radio context is the RAT of the line carrying cellular data, from CoreTelephony
    through `objc_util`. rsrp_dbm goes out as null.

Everything else (outbox, signing, retries, clock correction, downlink) is the same agent
code as on the Raspberry Pi. Runs on Pythonista 3.4 (Python 3.10): `cb`, `objc_util` and
`console` exist only there, so they are imported when a driver is built, never at import
time. docs/iphone.md has the setup and what still needs checking on a real phone.
"""

from __future__ import annotations

import contextlib
import importlib
import math
import os
import socket
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .agent import AgentConfig, build_agent, load_config, log
from .modem import ModemInfo

# LYWSD03MMC (stock firmware): this characteristic notifies about every 6 s while connected.
LYWSD03MMC_SERVICE = "EBE0CCB0-7A0A-4B0C-8A1A-6FF2997DA3A6"
LYWSD03MMC_TEMP_HUM = "EBE0CCC1-7A0A-4B0C-8A1A-6FF2997DA3A6"


def _uuid(u: object) -> str:
    return str(u).replace("-", "").upper()


def parse_lywsd03mmc(data: bytes | None) -> tuple[float, int, float] | None:
    """5-byte notification: int16 LE temperature in 0.01 C, uint8 humidity %, uint16 LE battery mV.

    Anything shorter is rejected: the characteristic's initial value is 3 zero bytes, which
    would otherwise read as a perfect 0.00 C.
    """
    if not data or len(data) < 5:
        return None
    temp_c = int.from_bytes(data[0:2], "little", signed=True) / 100
    humidity = data[2]
    battery_v = int.from_bytes(data[3:5], "little") / 1000
    if not -40 <= temp_c <= 85 or humidity > 100:
        return None
    return round(temp_c, 2), humidity, battery_v


class Lywsd03mmc:
    """The fridge thermometer, kept connected and subscribed by Pythonista's `cb` callbacks.

    read() returns the latest temperature only while it is fresher than max_age_s. A sensor
    out of range or with a flat battery becomes null readings and then the server's
    sensor_fault alert, never a frozen 'healthy' value. After restart_after_s without a
    value, the BLE side starts over (reset, scan, connect).
    """

    def __init__(
        self,
        name: str = "LYWSD03MMC",
        peripheral_uuid: str | None = None,
        max_age_s: float = 60.0,
        restart_after_s: float = 180.0,
        clock: Callable[[], float] = time.monotonic,
        cb_module: Any = None,
    ) -> None:
        self.cb = cb_module or importlib.import_module("cb")
        self.name = name
        self.peripheral_uuid = _uuid(peripheral_uuid) if peripheral_uuid else None
        self.max_age_s = max_age_s
        self.restart_after_s = restart_after_s
        self.clock = clock
        self.peripheral: Any = None  # cb needs a live reference, or the connection drops
        self.temp_c: float | None = None
        self.humidity: int | None = None
        self.battery_v: float | None = None
        self.updated_at: float | None = None
        self._logged_value = False
        self._delegate = _Delegate(self)
        self._start()

    def _start(self) -> None:
        self.peripheral = None
        self.started_at = self.clock()
        self.cb.set_central_delegate(self._delegate)
        self.cb.scan_for_peripherals()
        log("ble_scan", name=self.name, uuid=self.peripheral_uuid)

    def matches(self, p: Any) -> bool:
        if self.peripheral_uuid:
            return _uuid(p.uuid) == self.peripheral_uuid
        return bool(p.name) and str(p.name).startswith(self.name)

    def update(self, data: bytes | None) -> None:
        parsed = parse_lywsd03mmc(data)
        if parsed is None:
            return
        self.temp_c, self.humidity, self.battery_v = parsed
        self.updated_at = self.clock()
        if not self._logged_value:
            self._logged_value = True
            log("ble_value", temp_c=self.temp_c, humidity=self.humidity, battery_v=self.battery_v)

    def read(self) -> float | None:
        now = self.clock()
        if self.updated_at is not None and now - self.updated_at <= self.max_age_s:
            return self.temp_c
        last = max(self.updated_at or 0.0, self.started_at)
        if now - last > self.restart_after_s:
            log("ble_restart", silent_s=round(now - last))
            self.cb.reset()
            self._logged_value = False
            self._start()
        return None

    def wait_for_value(self, timeout_s: float, sleep: Callable[[float], None] = time.sleep) -> bool:
        deadline = self.clock() + timeout_s
        while self.clock() < deadline:
            if self.read() is not None:
                return True
            sleep(0.25)
        return self.read() is not None

    def close(self) -> None:
        self.cb.reset()


class _Delegate:
    """Pythonista `cb` central delegate: find, connect, discover, subscribe, reconnect."""

    def __init__(self, sensor: Lywsd03mmc) -> None:
        self.s = sensor

    def did_update_state(self) -> None:
        if self.s.peripheral is None and self.s.cb.get_state() == getattr(self.s.cb, "CM_STATE_POWERED_ON", 5):
            self.s.cb.scan_for_peripherals()

    def did_discover_peripheral(self, p: Any) -> None:
        if self.s.peripheral is not None or not self.s.matches(p):
            return
        self.s.peripheral = p
        self.s.cb.stop_scan()
        log("ble_found", name=p.name, uuid=p.uuid)
        self.s.cb.connect_peripheral(p)

    def did_connect_peripheral(self, p: Any) -> None:
        log("ble_connected", uuid=p.uuid)
        p.discover_services()

    def did_fail_to_connect_peripheral(self, p: Any, error: Any) -> None:
        log("ble_connect_failed", uuid=p.uuid, error=str(error)[:120])
        self.s.peripheral = None
        self.s.cb.scan_for_peripherals()

    def did_disconnect_peripheral(self, p: Any, error: Any) -> None:
        # iOS keeps a connection request open until the sensor is back in range.
        log("ble_disconnected", uuid=p.uuid, error=str(error)[:120] if error else None)
        if self.s.peripheral is p:
            self.s.cb.connect_peripheral(p)

    def did_discover_services(self, p: Any, error: Any) -> None:
        for service in p.services or []:
            if _uuid(service.uuid) == _uuid(LYWSD03MMC_SERVICE):
                p.discover_characteristics(service)

    def did_discover_characteristics(self, service: Any, error: Any) -> None:
        for c in service.characteristics or []:
            if _uuid(c.uuid) == _uuid(LYWSD03MMC_TEMP_HUM) and self.s.peripheral is not None:
                self.s.peripheral.set_notify_value(c, True)
                log("ble_subscribed", uuid=self.s.peripheral.uuid)

    def did_update_value(self, c: Any, error: Any) -> None:
        if not error and _uuid(c.uuid) == _uuid(LYWSD03MMC_TEMP_HUM):
            self.s.update(c.value)


# CTRadioAccessTechnology* values -> the telemetry schema's rat enum.
IOS_RAT = {
    "CTRadioAccessTechnologyLTE": "LTE",
    "CTRadioAccessTechnologyNRNSA": "NR",  # 5G non-standalone (LTE anchor, NR data)
    "CTRadioAccessTechnologyNR": "NR",
    "CTRadioAccessTechnologyWCDMA": "WCDMA",
    "CTRadioAccessTechnologyHSDPA": "WCDMA",
    "CTRadioAccessTechnologyHSUPA": "WCDMA",
    "CTRadioAccessTechnologyGPRS": "GSM",
    "CTRadioAccessTechnologyEdge": "GSM",
}


def rat_from_ios(value: str | None) -> str | None:
    if not value:
        return None
    return IOS_RAT.get(value, "unknown")


class IosRadio:
    """RAT of the line that carries cellular data (CTTelephonyNetworkInfo). No RSRP on iOS."""

    def __init__(self, objc_module: Any = None) -> None:
        self._info: Any = None
        self._failed = False
        try:
            objc = objc_module or importlib.import_module("objc_util")
            loader = getattr(objc, "load_framework", None)
            if loader:
                loader("CoreTelephony")
            else:
                import ctypes

                ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreTelephony.framework/CoreTelephony")
            self._info = objc.ObjCClass("CTTelephonyNetworkInfo").alloc().init()
        except Exception as e:  # no radio context is better than no readings
            log("radio_unavailable", error=repr(e)[:200])

    def read(self) -> ModemInfo:
        if self._info is None:
            return ModemInfo()
        try:
            techs = self._info.serviceCurrentRadioAccessTechnology()
            if techs is None:
                return ModemInfo()
            ident = self._info.dataServiceIdentifier()
            value = techs.objectForKey_(ident) if ident is not None else None
            if value is None and techs.count() == 1:
                value = techs.allValues().objectAtIndex_(0)
            return ModemInfo(rat=rat_from_ios(str(value)) if value is not None else None)
        except Exception as e:
            if not self._failed:
                self._failed = True
                log("radio_read_failed", error=repr(e)[:200])
            return ModemInfo()


class IosLocation:
    """The phone's GPS fix, from Pythonista's `location` module (Core Location).

    read() returns lat, lon and pos_acc_m only for a fix younger than max_age_s, so a stale
    position is never sent as the current one; with no fresh fix the reading just has no
    position. Coordinates are rounded to `decimals` (4 is about 11 m).
    """

    def __init__(
        self,
        max_age_s: float = 120.0,
        decimals: int = 4,
        location_module: Any = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.loc = location_module or importlib.import_module("location")
        self.max_age_s = max_age_s
        self.decimals = decimals
        self.clock = clock
        self._logged_fix = False
        self.loc.start_updates()
        is_authorized = getattr(self.loc, "is_authorized", None)
        log("gps_start", authorized=bool(is_authorized()) if is_authorized else None)

    def read(self) -> dict[str, Any]:
        fix = self.loc.get_location()
        if not fix or fix.get("latitude") is None or fix.get("longitude") is None:
            return {}
        acc = fix.get("horizontal_accuracy")
        if acc is not None and acc < 0:  # Core Location's "invalid fix"
            return {}
        ts = fix.get("timestamp")
        # A Unix timestamp tells the fix's age. Anything else (no timestamp, or one on another
        # epoch) is accepted rather than dropping every fix.
        if isinstance(ts, int | float) and ts > 1e9 and self.clock() - ts > self.max_age_s:
            return {}
        out: dict[str, Any] = {
            "lat": round(fix["latitude"], self.decimals),
            "lon": round(fix["longitude"], self.decimals),
        }
        if acc is not None:
            out["pos_acc_m"] = round(min(acc, 100_000.0), 1)
        if not self._logged_fix:
            self._logged_fix = True
            log("gps_fix", acc_m=out.get("pos_acc_m"))
        return out

    def close(self) -> None:
        self.loc.stop_updates()


class IosMotion:
    """Peak acceleration between two readings, from Pythonista's `motion` module (Core
    Motion's user acceleration: gravity removed, in g).

    A background thread samples at rate_hz and keeps the highest magnitude; read() returns
    it and starts a new window. So a drop is caught however long the reporting interval is,
    and the server records a shock event when the peak reaches its shock_g threshold.
    """

    def __init__(self, rate_hz: float = 50.0, motion_module: Any = None, start_thread: bool = True) -> None:
        self.motion = motion_module or importlib.import_module("motion")
        self.period = 1.0 / rate_hz
        self._lock = threading.Lock()
        self._peak: float | None = None
        self._stop = threading.Event()
        self._failed = False
        self.motion.start_updates()
        with contextlib.suppress(Exception):
            self.sample_once()  # so the first reading already has a value
        self._thread: threading.Thread | None = None
        if start_thread:
            self._thread = threading.Thread(target=self._loop, name="coldchain-motion", daemon=True)
            self._thread.start()
        log("motion_start", rate_hz=rate_hz)

    def sample_once(self) -> None:
        a = self.motion.get_user_acceleration()
        if not a:
            return
        g = math.sqrt(a[0] ** 2 + a[1] ** 2 + a[2] ** 2)
        with self._lock:
            if self._peak is None or g > self._peak:
                self._peak = g

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.sample_once()
            except Exception as e:  # keep sampling: a hiccup must not end motion reporting
                if not self._failed:
                    self._failed = True
                    log("motion_sample_failed", error=repr(e)[:200])
                self._stop.wait(1.0)
            self._stop.wait(self.period)

    def read(self) -> dict[str, Any]:
        with self._lock:
            peak, self._peak = self._peak, None
        return {} if peak is None else {"accel_peak_g": round(min(peak, 50.0), 2)}

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(2)
        self.motion.stop_updates()


def run(config_path: str, first_value_timeout_s: float = 30.0, stop: threading.Event | None = None) -> int:
    """Pythonista entry point (run_iphone.py in the bundle that coldchain-provision writes).

    The agent runs in a worker thread; this thread sleeps in short steps so Pythonista's
    stop button (a KeyboardInterrupt here) stops it promptly, then the agent drains what it
    can and the BLE connection is released.
    """
    console, cfg = _prepare(config_path)
    agent = build_agent(cfg)
    if console is not None:
        console.set_idle_timer_disabled(True)  # iOS suspends a script in the background: keep the screen on
    stop = stop or threading.Event()
    worker = threading.Thread(target=agent.run, args=(stop,), name="coldchain-agent", daemon=True)
    try:
        wait = getattr(agent.sensor, "wait_for_value", None)
        if wait is not None and not wait(first_value_timeout_s):
            log("sensor_not_ready", waited_s=first_value_timeout_s)  # starts anyway: nulls are the truth
        worker.start()
        while worker.is_alive():
            time.sleep(0.5)
    except KeyboardInterrupt:
        log("stop_requested")
    finally:
        stop.set()
        if worker.is_alive():
            worker.join(15)
        _release(agent, console)
    return 0


def bench(config_path: str, plan_path: str, quick: bool | None = None) -> str | None:
    """Pythonista entry point for the benchmark (bench_iphone.py in the bundle).

    Runs the plan's phases through the same agent, sensors and outbox as run(), writing the
    raw data to bench-out/<run id>/ next to agent.json. Asks for a quick check or the full
    run unless `quick` is given. Returns the output folder, or None if stopped.
    """
    from .bench import harness  # only the benchmark needs it

    console, cfg = _prepare(config_path)
    plan_text = Path(plan_path).read_text()
    plan = harness.load_plan(plan_text)
    if quick is None:
        quick = console is not None and _ask_quick(console, plan, harness)
    agent = build_agent(cfg)
    if console is not None:
        console.set_idle_timer_disabled(True)  # a locked screen or another app pauses the run: keep it on
    out_dir = os.path.join(os.path.dirname(os.path.abspath(config_path)), plan["run"].get("out_dir", "bench-out"))
    try:
        out = harness.run_bench(plan_text, cfg, agent, out_dir=out_dir, quick=bool(quick))
        log("bench_saved", out=str(out), next="AirDrop this folder to the laptop: BENCHMARK.md")
        return str(out)
    except KeyboardInterrupt:
        log("stop_requested")
        return None
    finally:
        with contextlib.suppress(Exception):
            agent.transport.close()  # type: ignore[attr-defined]
        _release(agent, console)


def _ask_quick(console: Any, plan: dict[str, Any], harness: Any) -> bool:
    full = round(harness.plan_minutes(plan, quick=False))
    choice = console.alert(
        "coldchain benchmark",
        f"Keep Pythonista on screen and the phone plugged in. The full run takes about {full} min.",
        f"Quick check ({round(harness.plan_minutes(plan, quick=True))} min)",
        f"Full run ({full} min)",
        hide_cancel_button=True,
    )
    return choice == 1


def _prepare(config_path: str) -> tuple[Any, AgentConfig]:
    """Shared by run() and bench(): Pythonista's console, the config, the CA bundle and a
    check that the cellular interface exists."""
    console: Any = None
    with contextlib.suppress(ImportError):
        console = importlib.import_module("console")
    cfg = load_config(config_path)
    if cfg.cafile is None:
        with contextlib.suppress(ImportError):
            cfg.cafile = importlib.import_module("certifi").where()
    if cfg.bind_interface:
        try:
            socket.if_nametoindex(cfg.bind_interface)
            log("iface", name=cfg.bind_interface, present=True)
        except OSError:
            # Not fatal: readings queue in the outbox and go out when the link is back.
            log("iface", name=cfg.bind_interface, present=False, hint="cellular data off, or on another line?")
    return console, cfg


def _release(agent: Any, console: Any) -> None:
    for part in (agent.sensor, *agent.signals):  # release Bluetooth, GPS and motion updates
        close = getattr(part, "close", None)
        if close is not None:
            with contextlib.suppress(Exception):
                close()
    if console is not None:
        console.set_idle_timer_disabled(False)
