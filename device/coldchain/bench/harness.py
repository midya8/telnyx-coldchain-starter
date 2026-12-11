"""coldchain-bench: run benchmark phases on the device and record raw data.

    sudo systemctl stop coldchain-agent        # nothing else may use the SIM during a run
    coldchain-bench --plan bench/config/bytes-per-reading.toml --agent-config /etc/coldchain/agent.toml

On the iPhone, bench_iphone.py in the Pythonista bundle runs the same code with
bench/config/bytes-per-reading-iphone.toml (BENCHMARK.md, "Running it on an iPhone").

Each phase sends real readings (sensors + radio) through the real Agent code path with one
connection mode and batch size. Between phases the device stays silent for `settle_s`
so the SIM's billed usage (observed from another machine) can be attributed to a phase.

Output, under <out_dir>/<run id>/:
  plan.toml        the plan, copied verbatim (plan.json on the iPhone)
  phases.jsonl     one line per phase: times, interface counters before/after, radio context
  requests.jsonl   one line per HTTP request: bytes (TLS level), handshake bytes, connection
                   reuse, TLS resumption, RTT, server-side ingest lag, status, batch size
  environment.json host, kernel, agent version, modem identity, interface, clock sync state
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .. import __version__
from ..agent import Agent, AgentConfig, build_agent, load_config, log
from ..httpclient import HttpClient, Response

AF_LINK = 18  # Darwin <sys/socket.h>


class _SockAddr(ctypes.Structure):
    _fields_ = [("sa_len", ctypes.c_ubyte), ("sa_family", ctypes.c_ubyte)]


class _IfData(ctypes.Structure):
    """Darwin <net/if_var.h> struct if_data, up to the byte counters (32-bit: they wrap at 4 GiB)."""

    _fields_ = [
        ("ifi_type", ctypes.c_ubyte),
        ("ifi_typelen", ctypes.c_ubyte),
        ("ifi_physical", ctypes.c_ubyte),
        ("ifi_addrlen", ctypes.c_ubyte),
        ("ifi_hdrlen", ctypes.c_ubyte),
        ("ifi_recvquota", ctypes.c_ubyte),
        ("ifi_xmitquota", ctypes.c_ubyte),
        ("ifi_unused1", ctypes.c_ubyte),
        ("ifi_mtu", ctypes.c_uint32),
        ("ifi_metric", ctypes.c_uint32),
        ("ifi_baudrate", ctypes.c_uint32),
        ("ifi_ipackets", ctypes.c_uint32),
        ("ifi_ierrors", ctypes.c_uint32),
        ("ifi_opackets", ctypes.c_uint32),
        ("ifi_oerrors", ctypes.c_uint32),
        ("ifi_collisions", ctypes.c_uint32),
        ("ifi_ibytes", ctypes.c_uint32),
        ("ifi_obytes", ctypes.c_uint32),
    ]


class _IfAddrs(ctypes.Structure):
    pass


_IfAddrs._fields_ = [
    ("ifa_next", ctypes.POINTER(_IfAddrs)),
    ("ifa_name", ctypes.c_char_p),
    ("ifa_flags", ctypes.c_uint),
    ("ifa_addr", ctypes.POINTER(_SockAddr)),
    ("ifa_netmask", ctypes.c_void_p),
    ("ifa_dstaddr", ctypes.c_void_p),
    ("ifa_data", ctypes.c_void_p),
]


def darwin_iface_counters(iface: str) -> dict[str, int] | None:
    """macOS / iOS: the interface's link-layer entry from getifaddrs(). No privileges needed,
    so it works inside the iOS sandbox for pdp_ip0 (the cellular data interface)."""
    try:
        libc = ctypes.CDLL(None)
        libc.getifaddrs.argtypes = [ctypes.POINTER(ctypes.POINTER(_IfAddrs))]
        libc.freeifaddrs.argtypes = [ctypes.POINTER(_IfAddrs)]
    except (OSError, AttributeError):
        return None
    head = ctypes.POINTER(_IfAddrs)()
    if libc.getifaddrs(ctypes.byref(head)) != 0:
        return None
    try:
        node = head
        while node:
            ifa = node.contents
            if (
                ifa.ifa_name == iface.encode()
                and ifa.ifa_addr
                and ifa.ifa_addr.contents.sa_family == AF_LINK
                and ifa.ifa_data
            ):
                d = ctypes.cast(ifa.ifa_data, ctypes.POINTER(_IfData)).contents
                return {
                    "tx_bytes": d.ifi_obytes,
                    "rx_bytes": d.ifi_ibytes,
                    "tx_packets": d.ifi_opackets,
                    "rx_packets": d.ifi_ipackets,
                    "counter_bits": 32,
                }
            node = ifa.ifa_next
    finally:
        libc.freeifaddrs(head)
    return None


def iface_counters(iface: str | None) -> dict[str, int] | None:
    """Every IP byte on the cellular link, ours or not: kernel counters on Linux, getifaddrs()
    on macOS and iOS."""
    if not iface:
        return None
    if sys.platform in ("darwin", "ios"):
        return darwin_iface_counters(iface)
    base = Path("/sys/class/net") / iface / "statistics"
    if not base.exists():
        return None
    out = {}
    for name in ("tx_bytes", "rx_bytes", "tx_packets", "rx_packets"):
        try:
            out[name] = int((base / name).read_text())
        except (OSError, ValueError):
            return None
    return out


def clock_state() -> dict[str, Any]:
    """Latency numbers are only as good as the device clock: record whether NTP was synced."""
    state: dict[str, Any] = {"python_time": time.time()}
    if shutil.which("timedatectl"):
        try:
            out = subprocess.run(["timedatectl", "show"], capture_output=True, text=True, timeout=5).stdout
            state.update(dict(line.split("=", 1) for line in out.splitlines() if "=" in line))
        except (subprocess.SubprocessError, OSError):
            pass
    return state


class RecordingTransport:
    """Wraps the HTTP client and writes one JSON line per request."""

    def __init__(self, client: HttpClient, sink: Any, phase: str) -> None:
        self.client, self.sink, self.phase = client, sink, phase
        self.batch_size = 0
        self.oldest_ts = 0

    def post(self, path: str, body: bytes, headers: dict[str, str]) -> Response:
        t0 = time.time()
        rec: dict[str, Any] = {
            "phase": self.phase,
            "t": round(t0, 3),
            "body_bytes": len(body),
            "readings": self.batch_size,
        }
        try:
            res = self.client.post(path, body, headers)
        except Exception as e:
            rec.update(error=str(e)[:200])
            self.sink.write(json.dumps(rec) + "\n")
            self.sink.flush()
            raise
        server_t = None
        with contextlib.suppress(json.JSONDecodeError, AttributeError):
            server_t = json.loads(res.body or b"{}").get("t")
        rec.update(
            status=res.status,
            tx_bytes=res.tx_bytes,
            rx_bytes=res.rx_bytes,
            handshake_tx=res.handshake_tx,
            handshake_rx=res.handshake_rx,
            response_body_bytes=len(res.body),
            new_connection=res.new_connection,
            tls_resumed=res.tls_resumed,
            connect_ms=None if res.connect_ms is None else round(res.connect_ms, 1),
            rtt_ms=round(res.rtt_ms, 1),
            total_ms=round(res.total_ms, 1),
            # capture-to-ingest latency for the oldest reading in this batch (device clock vs server clock)
            ingest_lag_ms=(server_t - self.oldest_ts) if server_t and self.oldest_ts else None,
        )
        self.sink.write(json.dumps(rec) + "\n")
        self.sink.flush()
        return res


class BenchAgent(Agent):
    """The real Agent, but it only sends once `batch` readings are queued."""

    def __init__(self, *args: Any, batch: int, recorder: RecordingTransport, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.batch = batch
        self.recorder = recorder
        self.batch_size = batch

    def send(self, batch):  # type: ignore[override]
        self.recorder.batch_size = len(batch)
        self.recorder.oldest_ts = min(r["ts"] for r in batch)
        res = super().send(batch)
        # Hold the batch size the phase asked for (the real agent grows it back after a 413).
        self.batch_size = min(self.batch, self.batch_size) if res.status == 413 else self.batch
        return res


@dataclass
class Phase:
    name: str
    mode: str
    interval_s: float
    batch: int
    duration_s: float


def run_phase(base: Agent, cfg: AgentConfig, p: Phase, req_sink: Any, iface: str | None) -> dict[str, Any]:
    client = HttpClient(
        cfg.url, mode=p.mode, timeout=cfg.timeout_s, bind_interface=cfg.bind_interface, cafile=cfg.cafile
    )
    recorder = RecordingTransport(client, req_sink, p.name)
    agent = BenchAgent(
        cfg,
        sensor=base.sensor,
        modem=base.modem,
        outbox=base.outbox,
        transport=recorder,
        clock=base.clock,
        signals=base.signals,  # GPS and motion on the iPhone: same real readings as in production
        batch=p.batch,
        recorder=recorder,
    )
    log("phase_start", phase=p.name, mode=p.mode, interval_s=p.interval_s, batch=p.batch, duration_s=p.duration_s)
    before = iface_counters(iface)
    started = time.time()
    radio: list[dict[str, Any]] = []
    captured = 0
    next_capture = time.monotonic()
    end = time.monotonic() + p.duration_s
    while time.monotonic() < end:
        r = agent.capture()
        captured += 1
        radio.append({k: r.get(k) for k in ("rat", "rsrp_dbm", "rsrq_db", "sinr_db", "cell_id")})
        if agent.outbox.depth() >= p.batch:
            agent.flush()
        next_capture += p.interval_s
        time.sleep(max(0.0, next_capture - time.monotonic()))
    while agent.outbox.depth():  # send the remainder so every reading of the phase is accounted for
        agent.backoff_until = 0
        if not agent.flush():
            time.sleep(2)
            if time.time() - started > p.duration_s + 300:
                break
    client.close()
    ended = time.time()
    after = iface_counters(iface)
    summary = {
        "phase": p.name,
        "mode": p.mode,
        "interval_s": p.interval_s,
        "batch": p.batch,
        "started_at": round(started, 3),
        "ended_at": round(ended, 3),
        "readings_captured": captured,
        "queue_left": agent.outbox.depth(),
        "iface_before": before,
        "iface_after": after,
        "client_totals": client.totals,
        "radio": radio,
    }
    log(
        "phase_end",
        phase=p.name,
        readings=captured,
        requests=client.totals["requests"],
        tx=client.totals["tx_bytes"],
        rx=client.totals["rx_bytes"],
    )
    return summary


def load_plan(text: str) -> dict[str, Any]:
    """TOML on a laptop or Pi. The iPhone bundle carries the same plan as JSON, because
    Pythonista's Python 3.10 has no tomllib."""
    if text.lstrip().startswith("{"):
        return json.loads(text)
    import tomllib  # noqa: PLC0415 (Python 3.11+, only needed for TOML plans)

    return tomllib.loads(text)


def plan_phases(plan: dict[str, Any], quick: bool) -> list[Phase]:
    return [
        Phase(
            name=p["name"],
            mode=p["mode"],
            interval_s=float(p["interval_s"]),
            batch=int(p["batch"]),
            duration_s=60.0 if quick else float(p["duration_s"]),
        )
        for p in plan["phase"]
    ]


def plan_minutes(plan: dict[str, Any], quick: bool) -> float:
    """How long a run takes, phases plus the settle periods between them."""
    phases = plan_phases(plan, quick)
    settle = 5.0 if quick else float(plan["run"].get("settle_s", 900))
    return (sum(p.duration_s for p in phases) + settle * (len(phases) - 1)) / 60


def settle(phase_sink: Any, after: str, seconds: float, iface: str | None) -> None:
    log("settle", seconds=seconds)
    quiet_before = iface_counters(iface)
    time.sleep(seconds)
    quiet_after = iface_counters(iface)
    line = {"settle_after": after, "seconds": seconds, "iface_before": quiet_before, "iface_after": quiet_after}
    phase_sink.write(json.dumps(line) + "\n")
    phase_sink.flush()


def run_bench(plan_text: str, cfg: AgentConfig, base: Agent, out_dir: str | None = None, quick: bool = False) -> Path:
    """Run every phase of the plan with the agent's own sensors, modem and outbox, and write
    the raw data. Shared by the coldchain-bench command and the iPhone's bench_iphone.py."""
    plan = load_plan(plan_text)
    run = plan["run"]
    phases = plan_phases(plan, quick)
    settle_s = 5.0 if quick else float(run.get("settle_s", 900))
    iface = run.get("iface") or None

    run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + run.get("name", "bench") + ("-quick" if quick else "")
    out = Path(out_dir or run.get("out_dir", "bench/out")) / run_id
    out.mkdir(parents=True, exist_ok=True)
    (out / ("plan.json" if plan_text.lstrip().startswith("{") else "plan.toml")).write_text(plan_text)
    modem_probe = base.modem.read()
    (out / "environment.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "agent_version": __version__,
                "python": sys.version,
                "platform": platform.platform(),
                "device_id": cfg.device_id,
                "url": cfg.url,
                "bind_interface": cfg.bind_interface,
                "iface": iface,
                "iface_counters_at_start": iface_counters(iface),
                "modem": {"rat": modem_probe.rat, "operator": modem_probe.operator, "raw": modem_probe.raw},
                "clock": clock_state(),
                "settle_s": settle_s,
                "quick": quick,
            },
            indent=2,
        )
    )
    if iface and iface_counters(iface) is None:
        log("warning", detail=f"interface {iface} has no counters: interface-level bytes will be missing")

    log("bench_start", run_id=run_id, phases=[p.name for p in phases], out=str(out))
    with open(out / "requests.jsonl", "a") as req_sink, open(out / "phases.jsonl", "a") as phase_sink:
        if base.outbox.depth():
            # Readings left over from normal operation would inflate the first phase: send them
            # first, then stay quiet so their billed bytes settle before measuring starts.
            log("draining_backlog", queued=base.outbox.depth())
            deadline = time.time() + 300
            while base.outbox.depth() and time.time() < deadline:
                base.backoff_until = 0
                if not base.flush():
                    time.sleep(2)
            with contextlib.suppress(Exception):
                base.transport.close()  # type: ignore[attr-defined]
            settle(phase_sink, "backlog", settle_s, iface)
        for i, p in enumerate(phases):
            phase_sink.write(json.dumps(run_phase(base, cfg, p, req_sink, iface)) + "\n")
            phase_sink.flush()
            if i < len(phases) - 1:
                settle(phase_sink, p.name, settle_s, iface)
    log("bench_done", out=str(out), next="coldchain-bench-report --run " + str(out))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run the wireless benchmark phases on the device.")
    ap.add_argument("--plan", required=True, help="benchmark plan (TOML), e.g. bench/config/bytes-per-reading.toml")
    ap.add_argument("--agent-config", default="/etc/coldchain/agent.toml")
    ap.add_argument("--out", default=None, help="output directory (default: plan's out_dir)")
    ap.add_argument("--quick", action="store_true", help="shorten every phase to 60 s and settle to 5 s (dry run)")
    a = ap.parse_args(argv)

    plan_text = Path(a.plan).read_text()
    cfg = load_config(a.agent_config)
    base = build_agent(cfg)
    if os.path.exists("/run/systemd/system") and shutil.which("systemctl"):
        active = subprocess.run(["systemctl", "is-active", "coldchain-agent"], capture_output=True, text=True).stdout
        if active.strip() == "active":
            log("warning", detail="coldchain-agent is running: its traffic will pollute the measurement; stop it first")
    run_bench(plan_text, cfg, base, a.out, a.quick)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
