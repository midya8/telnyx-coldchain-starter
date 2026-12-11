"""Temperature sources.

DS18B20 is the real sensor: a waterproof 1-Wire probe that lives in the fridge. Read
through the kernel's w1-therm driver (enable with `dtoverlay=w1-gpio` in
/boot/firmware/config.txt, data line on GPIO4 with a 4.7 kOhm pull-up to 3.3 V).
A failed read returns None, which the server turns into a sensor_fault alert after a
few in a row, so a dead probe never looks like a healthy fridge.

MockSensor is for the simulator and tests only: no real device ever uses it.

The iPhone fallback has no probe by default (sensor type "none": its readings carry no
temp_c at all, so the server runs no temperature alert for it). It reports other real
signals instead, through make_signal: its GPS fix and peak acceleration (coldchain/ios.py).
It can also read a Bluetooth thermometer (sensor type "lywsd03mmc").
"""

from __future__ import annotations

import glob
import math
import os
import random
import time
from typing import Any, Protocol


class TemperatureSensor(Protocol):
    def read(self) -> float | None: ...


class SignalSource(Protocol):
    """Another real signal, merged into each reading: read() returns the fields to add
    (an empty dict when there is nothing fresh to report)."""

    def read(self) -> dict[str, Any]: ...


class DS18B20:
    def __init__(self, device_glob: str = "/sys/bus/w1/devices/28-*", retries: int = 3) -> None:
        self.device_glob = device_glob
        self.retries = retries

    def _path(self) -> str | None:
        found = sorted(glob.glob(self.device_glob))
        return found[0] if found else None

    def read(self) -> float | None:
        base = self._path()
        if base is None:
            return None
        for _ in range(self.retries):
            value = parse_w1_slave(_read(os.path.join(base, "w1_slave")))
            # 85.0 C is the sensor's power-on reset value: a read that happened mid-conversion.
            if value is not None and value != 85.0:
                return round(value, 2)
            time.sleep(0.2)
        return None


def _read(path: str) -> str:
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def parse_w1_slave(text: str) -> float | None:
    """Parse the w1-therm driver output:
    '72 01 4b 46 7f ff 0e 10 57 : crc=57 YES\\n72 01 4b 46 7f ff 0e 10 57 t=23125\\n'
    """
    lines = text.strip().splitlines()
    if len(lines) < 2 or not lines[0].strip().endswith("YES"):
        return None
    _, sep, raw = lines[1].partition("t=")
    if not sep:
        return None
    try:
        return int(raw.strip()) / 1000.0
    except ValueError:
        return None


class MockSensor:
    """Fridge at ~4.5 C with small noise. heat() makes it warm up, like opening the door."""

    def __init__(self, base_c: float = 4.5, seed: int | None = None) -> None:
        self.base = base_c
        self.rng = random.Random(seed)
        self.offset = 0.0
        self.fail = False

    def heat(self, delta_c: float) -> None:
        self.offset = delta_c

    def read(self) -> float | None:
        if self.fail:
            return None
        wobble = 0.15 * math.sin(time.time() / 60) + self.rng.gauss(0, 0.05)
        return round(self.base + self.offset + wobble, 2)


def make_sensor(kind: str, **kwargs: object) -> TemperatureSensor | None:
    if kind == "none":  # no probe on this device: its readings carry no temp_c
        return None
    if kind == "ds18b20":
        return DS18B20(**kwargs)  # type: ignore[arg-type]
    if kind == "mock":
        return MockSensor(**kwargs)  # type: ignore[arg-type]
    if kind == "lywsd03mmc":  # iPhone fallback: Bluetooth thermometer via Pythonista
        from .ios import Lywsd03mmc

        return Lywsd03mmc(**kwargs)  # type: ignore[arg-type]
    raise ValueError(f"unknown sensor type: {kind}")


def make_signal(kind: str, **kwargs: object) -> SignalSource:
    if kind == "ios_location":  # iPhone: GPS fix (lat, lon, pos_acc_m)
        from .ios import IosLocation

        return IosLocation(**kwargs)  # type: ignore[arg-type]
    if kind == "ios_motion":  # iPhone: peak acceleration since the previous reading
        from .ios import IosMotion

        return IosMotion(**kwargs)  # type: ignore[arg-type]
    raise ValueError(f"unknown signal type: {kind}")
