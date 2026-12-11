"""Radio metrics from the cellular modem: RAT, RSRP, RSRQ, SINR, RSSI, serving cell.

These are the second "real physical signal" in every reading, and the context the
benchmark needs (what radio conditions was this number measured under?).

Backends:
  at     AT commands over the modem's serial port (pyserial). Tries SIMCom AT+CPSI?
         (SIM7600, SIM7000, SIM7080), then Quectel AT+QENG="servingcell" (EC25, BG95/96),
         then AT+CSQ as a last resort.
  mmcli  ModemManager's JSON output, for setups where ModemManager owns the modem.
  none   no radio metrics (simulator).
  ios    iPhone fallback: RAT only, from CoreTelephony (coldchain/ios.py).

Units differ by module: SIM7600 reports RSRP/RSRQ/RSSI in tenths of a dB, SIM7000/7080
in whole dB, and some Quectel modules encode SINR as (value / 5) - 20. normalize()
uses each metric's physical range to tell them apart. VERIFY on the real modem and
record what it printed in docs/connectivity.md.
"""

from __future__ import annotations

import contextlib
import json
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass
from typing import Any, Protocol


@dataclass
class ModemInfo:
    rat: str | None = None
    rsrp_dbm: float | None = None
    rsrq_db: float | None = None
    sinr_db: float | None = None
    rssi_dbm: float | None = None
    cell_id: str | None = None
    operator: str | None = None
    raw: str | None = None

    def metrics(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("raw")
        d.pop("operator")
        return d


class Modem(Protocol):
    def read(self) -> ModemInfo: ...


def _num(s: str) -> float | None:
    try:
        return float(s.strip().strip('"'))
    except (ValueError, AttributeError):
        return None


def _scale(v: float | None, lo: float, hi: float, tenths_below: float) -> float | None:
    """Values below what the metric can physically be in whole dB are taken as tenths of a dB."""
    if v is None:
        return None
    if v < tenths_below:
        v = v / 10
    return round(v, 1) if lo <= v <= hi else None


def normalize(info: ModemInfo) -> ModemInfo:
    # RSRP is -140..-44 dBm (3GPP), so anything below -160 must be tenths (SIM7600: -850 = -85.0).
    info.rsrp_dbm = _scale(info.rsrp_dbm, -160, -30, tenths_below=-160)
    # RSRQ is about -20..-3 dB; SIM7600 tenths run -200..-30, so below -25 means tenths.
    info.rsrq_db = _scale(info.rsrq_db, -40, 10, tenths_below=-25)
    info.rssi_dbm = _scale(info.rssi_dbm, -130, 0, tenths_below=-130)
    if info.sinr_db is not None and info.sinr_db > 50:
        info.sinr_db = info.sinr_db / 5 - 20  # Quectel 0..250 encoding
    if info.sinr_db is not None and not -30 <= info.sinr_db <= 50:
        info.sinr_db = None
    elif info.sinr_db is not None:
        info.sinr_db = round(info.sinr_db, 1)
    return info


def rat_from_mode(mode: str) -> str:
    m = mode.upper().replace("_", "-")
    if "CAT-M" in m or "EMTC" in m:
        return "LTE-M"
    if "NB-IOT" in m or "NBIOT" in m or "CAT-NB" in m:
        return "NB-IoT"
    if m.startswith("LTE"):
        return "LTE"
    if "NR" in m:
        return "NR"
    if "WCDMA" in m or "UMTS" in m or "HSPA" in m:
        return "WCDMA"
    if "GSM" in m or "EDGE" in m or "GPRS" in m:
        return "GSM"
    return "unknown"


def parse_cpsi(line: str) -> ModemInfo | None:
    """SIMCom: +CPSI: LTE,Online,310-410,0x1A2B,26718465,123,EUTRAN-BAND12,5110,5,5,-94,-850,-545,15"""
    if "+CPSI:" not in line:
        return None
    f = [x.strip() for x in line.split("+CPSI:", 1)[1].split(",")]
    if not f or f[0].upper().startswith("NO SERVICE"):
        return ModemInfo(rat="unknown", raw=line)
    rat = rat_from_mode(f[0])
    info = ModemInfo(rat=rat, operator=f[2] if len(f) > 2 else None, raw=line)
    if rat in ("LTE", "LTE-M", "NB-IoT") and len(f) >= 14:
        info.cell_id = f[4]
        info.rsrq_db, info.rsrp_dbm, info.rssi_dbm, info.sinr_db = _num(f[10]), _num(f[11]), _num(f[12]), _num(f[13])
    return normalize(info)


def parse_qeng(line: str) -> ModemInfo | None:
    """Quectel: +QENG: "servingcell","NOCONN","LTE","FDD",310,410,1A2B3C4,123,5110,12,5,5,1A2B,-95,-11,-65,8,..."""
    if "+QENG:" not in line or "servingcell" not in line:
        return None
    f = [x.strip().strip('"') for x in line.split("+QENG:", 1)[1].split(",")]
    if len(f) < 3 or f[1].upper() in ("SEARCH", "LIMSRV"):
        return ModemInfo(rat="unknown", raw=line)
    rat = rat_from_mode(f[2])
    info = ModemInfo(rat=rat, raw=line)
    if rat in ("LTE", "LTE-M", "NB-IoT") and len(f) >= 17:
        info.operator = f"{f[4]}-{f[5]}"
        info.cell_id = f[6]
        info.rsrp_dbm, info.rsrq_db, info.rssi_dbm, info.sinr_db = _num(f[13]), _num(f[14]), _num(f[15]), _num(f[16])
    return normalize(info)


def parse_csq(line: str) -> ModemInfo | None:
    """3GPP: +CSQ: <rssi>,<ber>; rssi 0..31 maps to -113..-51 dBm, 99 is unknown."""
    if "+CSQ:" not in line:
        return None
    try:
        v = int(line.split("+CSQ:", 1)[1].split(",")[0])
    except ValueError:
        return None
    rssi = None if v == 99 else float(-113 + 2 * min(v, 31))
    return ModemInfo(rat="unknown", rssi_dbm=rssi, raw=line)


class ATModem:
    def __init__(self, port: str = "/dev/ttyUSB2", baud: int = 115200, timeout: float = 2.0) -> None:
        self.port, self.baud, self.timeout = port, baud, timeout
        self._ser: Any = None

    def _open(self) -> Any:
        if self._ser is None:
            import serial  # pyserial, optional dependency: pip install coldchain-device[modem]

            self._ser = serial.Serial(self.port, self.baud, timeout=0.2)
        return self._ser

    def command(self, cmd: str) -> list[str]:
        try:
            ser = self._open()
            ser.reset_input_buffer()
            ser.write((cmd + "\r").encode())
            deadline = time.monotonic() + self.timeout
            lines: list[str] = []
            buf = b""
            while time.monotonic() < deadline:
                buf += ser.read(256)
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    line = raw.decode(errors="replace").strip()
                    if not line or line == cmd:
                        continue
                    if line in ("OK", "ERROR") or line.startswith("+CME ERROR"):
                        return lines + [line]
                    lines.append(line)
            return lines
        except Exception:
            # Unplugged modem, permissions, busy port: report no radio data, keep sampling.
            if self._ser is not None:
                with contextlib.suppress(Exception):
                    self._ser.close()
            self._ser = None
            return []

    def read(self) -> ModemInfo:
        for cmd, parser in (("AT+CPSI?", parse_cpsi), ('AT+QENG="servingcell"', parse_qeng), ("AT+CSQ", parse_csq)):
            for line in self.command(cmd):
                info = parser(line)
                if info is not None:
                    return info
        return ModemInfo()


_MM_RAT = {
    "lte": "LTE",
    "lte-cat-m": "LTE-M",
    "lte-nb-iot": "NB-IoT",
    "5gnr": "NR",
    "umts": "WCDMA",
    "hsdpa": "WCDMA",
    "hsupa": "WCDMA",
    "hspa": "WCDMA",
    "hspa-plus": "WCDMA",
    "gsm": "GSM",
    "gprs": "GSM",
    "edge": "GSM",
}


def parse_mmcli(modem_json: dict[str, Any], signal_json: dict[str, Any]) -> ModemInfo:
    techs = modem_json.get("modem", {}).get("generic", {}).get("access-technologies") or []
    rat = next((_MM_RAT[t] for t in techs if t in _MM_RAT), "unknown")
    lte = signal_json.get("modem", {}).get("signal", {}).get("lte", {}) or {}
    info = ModemInfo(
        rat=rat,
        rsrp_dbm=_num(lte.get("rsrp", "--")),
        rsrq_db=_num(lte.get("rsrq", "--")),
        sinr_db=_num(lte.get("snr", "--")),
        rssi_dbm=_num(lte.get("rssi", "--")),
        operator=modem_json.get("modem", {}).get("3gpp", {}).get("operator-code"),
    )
    return normalize(info)


class MMCLIModem:
    def __init__(self, modem: str = "any") -> None:
        self.modem = modem
        self._setup_done = False

    def _json(self, *args: str) -> dict[str, Any]:
        out = subprocess.run(["mmcli", "-m", self.modem, "-J", *args], capture_output=True, text=True, timeout=10)
        return json.loads(out.stdout) if out.returncode == 0 and out.stdout else {}

    def read(self) -> ModemInfo:
        if shutil.which("mmcli") is None:
            return ModemInfo()
        try:
            if not self._setup_done:
                subprocess.run(["mmcli", "-m", self.modem, "--signal-setup=10"], capture_output=True, timeout=10)
                self._setup_done = True
            return parse_mmcli(self._json(), self._json("--signal-get"))
        except (subprocess.SubprocessError, json.JSONDecodeError, OSError):
            return ModemInfo()


class NullModem:
    def read(self) -> ModemInfo:
        return ModemInfo()


def make_modem(kind: str, **kwargs: Any) -> Modem:
    if kind == "at":
        return ATModem(**kwargs)
    if kind == "mmcli":
        return MMCLIModem(**kwargs)
    if kind == "none":
        return NullModem()
    if kind == "ios":  # iPhone fallback: RAT from CoreTelephony, via Pythonista
        from .ios import IosRadio

        return IosRadio()
    raise ValueError(f"unknown modem type: {kind}")
