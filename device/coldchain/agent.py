"""coldchain-agent: capture -> durable outbox -> signed batch POST over the cellular link.

Behaviour that matters on a real cellular link:
  - Capture never waits on the network. Readings go to the SQLite outbox first.
  - The backlog after a dead zone drains in batches of up to batch_max readings.
  - Transient failures (timeouts, 5xx) back off exponentially with jitter, capped.
  - A 200 means every reading in the batch reached a final state on the server
    (accepted, late, duplicate, stale or rejected), so the whole batch is acked.
  - A 401 timestamp_out_of_window carries the server's time: the agent corrects its
    clock offset and retries, instead of going silent until someone fixes NTP.
  - Bad credentials or a revoked device back off for minutes, keeping the data.
  - A malformed batch (device bug) is dead-lettered so it cannot block the queue.
  - Downlink commands (set_interval) arrive in responses and are acked in the next batch.

Run as a systemd service (device/systemd/coldchain-agent.service). With WatchdogSec set,
the loop pings systemd, so a hung agent is restarted rather than silently stuck.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import random
import secrets
import signal
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from . import __version__
from .httpclient import HttpClient, Response, TransportError
from .modem import Modem, ModemInfo, make_modem
from .outbox import Outbox
from .protocol import build_envelope, encode, signed_headers
from .sensors import SignalSource, TemperatureSensor, make_sensor, make_signal


def log(event: str, **fields: Any) -> None:
    print(json.dumps({"t": round(time.time(), 3), "event": event, **fields}, separators=(",", ":")), flush=True)


class Transport(Protocol):
    def post(self, path: str, body: bytes, headers: dict[str, str]) -> Response: ...


class Clock:
    """Wall clock plus an offset learned from the server (x-server-time)."""

    def __init__(self, offset_ms: int = 0) -> None:
        self.offset_ms = offset_ms

    def now_ms(self) -> int:
        return int(time.time() * 1000) + self.offset_ms


@dataclass
class AgentConfig:
    device_id: str
    kid: str
    device_key: bytes
    url: str
    interval_s: float = 30.0
    batch_max: int = 50
    mode: str = "keepalive"
    timeout_s: float = 20.0
    bind_interface: str | None = None
    cafile: str | None = None
    outbox_path: str = "/var/lib/coldchain/outbox.sqlite3"
    max_rows: int = 20_000
    sensor: dict[str, Any] = field(default_factory=lambda: {"type": "ds18b20"})
    modem: dict[str, Any] = field(default_factory=lambda: {"type": "at", "port": "/dev/ttyUSB2"})
    signals: list[dict[str, Any]] = field(default_factory=list)


def load_config(path: str) -> AgentConfig:
    """agent.toml on the Pi; agent.json on the iPhone (Pythonista's Python 3.10 has no tomllib).
    Relative key_file and storage paths are taken from the config file's directory."""
    with open(path, "rb") as f:
        if path.endswith(".json"):
            c = json.load(f)
        else:
            import tomllib

            c = tomllib.load(f)
    here = os.path.dirname(os.path.abspath(path))
    dev, srv, smp = c["device"], c["server"], c.get("sampling", {})
    key_hex = os.environ.get("COLDCHAIN_DEVICE_KEY")
    if not key_hex:
        with open(os.path.join(here, dev["key_file"])) as kf:
            key_hex = kf.read().strip()
    return AgentConfig(
        device_id=dev["device_id"],
        kid=dev["kid"],
        device_key=bytes.fromhex(key_hex),
        url=srv["url"],
        interval_s=float(smp.get("interval_s", 30)),
        batch_max=int(smp.get("batch_max", 50)),
        mode=srv.get("mode", "keepalive"),
        timeout_s=float(srv.get("timeout_s", 20)),
        bind_interface=srv.get("bind_interface") or None,
        cafile=srv.get("cafile") or None,
        outbox_path=os.path.join(here, c.get("storage", {}).get("path", "/var/lib/coldchain/outbox.sqlite3")),
        max_rows=int(c.get("storage", {}).get("max_rows", 20_000)),
        sensor=c.get("sensor", {"type": "ds18b20"}),
        modem=c.get("modem", {"type": "at", "port": "/dev/ttyUSB2"}),
        signals=c.get("signals", []),
    )


@dataclass
class SendResult:
    outcome: str  # ok | retry | blocked | dead
    status: int | None = None
    error: str | None = None
    response: dict[str, Any] | None = None


class Agent:
    def __init__(
        self,
        cfg: AgentConfig,
        *,
        sensor: TemperatureSensor | None,
        modem: Modem,
        outbox: Outbox,
        transport: Transport,
        clock: Clock | None = None,
        rng: random.Random | None = None,
        signals: list[SignalSource] | None = None,
    ) -> None:
        self.cfg = cfg
        self.sensor = sensor
        self.signals = signals or []
        self.modem = modem
        self.outbox = outbox
        self.transport = transport
        self.clock = clock or Clock(int(outbox.get_meta("clock_offset_ms", "0") or "0"))
        self.rng = rng or random.Random()
        self.boot_id = secrets.token_hex(8)
        self.interval_s = float(outbox.get_meta("interval_s") or cfg.interval_s)
        self.batch_size = cfg.batch_max
        self.pending_acks: list[str] = []
        self.failures = 0
        self.backoff_until = 0.0
        self.last_radio: ModemInfo = ModemInfo()

    # -- capture ------------------------------------------------------------------------

    def capture(self) -> dict[str, Any]:
        radio = self.modem.read()
        self.last_radio = radio
        reading: dict[str, Any] = {"ts": self.clock.now_ms()}
        # No probe (sensor type "none"): no temp_c at all, which the server reads as "nothing
        # to alert on". A probe that fails sends null, which ends in a sensor_fault alert.
        if self.sensor is not None:
            reading["temp_c"] = self.sensor.read()
        reading["rsrp_dbm"] = radio.rsrp_dbm
        # Optional fields only when known: every byte is sent over the cellular link.
        for k, v in radio.metrics().items():
            if k not in ("rsrp_dbm",) and v is not None:
                reading[k] = v
        for source in self.signals:
            try:
                extra = source.read()
            except Exception as e:  # one broken signal must not cost the whole reading
                log("signal_failed", source=type(source).__name__, error=repr(e)[:200])
                continue
            reading.update({k: v for k, v in extra.items() if v is not None})
        full = self.outbox.capture(reading)
        extras = {k: full[k] for k in ("temp_c", "lat", "lon", "pos_acc_m", "accel_peak_g") if k in full}
        log("capture", seq=full["seq"], **extras, rsrp_dbm=radio.rsrp_dbm, rat=radio.rat, queue=self.outbox.depth())
        return full

    # -- send ---------------------------------------------------------------------------

    def _backoff(self, seconds: float | None = None) -> float:
        self.failures += 1
        if seconds is None:
            seconds = min(300.0, 5.0 * 2 ** min(self.failures - 1, 6))
        seconds *= 0.8 + 0.4 * self.rng.random()
        self.backoff_until = time.monotonic() + seconds
        return seconds

    def plan_batches(self, batch: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
        """Hook for the simulator (reordering). The real agent sends the batch as is."""
        return [batch]

    def send(self, batch: list[dict[str, Any]]) -> SendResult:
        sent_at = self.clock.now_ms()
        envelope = build_envelope(
            device_id=self.cfg.device_id,
            seq_epoch=self.outbox.seq_epoch,
            readings=batch,
            sent_at=sent_at,
            boot_id=self.boot_id,
            fw=__version__,
            queue_depth=max(0, self.outbox.depth() - len(batch)),
            cmd_acks=self.pending_acks,
        )
        body = encode(envelope)
        headers = signed_headers(self.cfg.device_id, self.cfg.kid, self.cfg.device_key, body, sent_at)
        seqs = [r["seq"] for r in batch]
        try:
            res = self.transport.post("/v1/telemetry", body, headers)
        except TransportError as e:
            wait = self._backoff()
            log("send_failed", seqs=[seqs[0], seqs[-1]], error=str(e)[:200], backoff_s=round(wait, 1))
            return SendResult("retry", error=str(e))

        self._learn_clock(res)
        data: dict[str, Any] = {}
        with contextlib.suppress(json.JSONDecodeError):
            data = json.loads(res.body or b"{}")
        common = {
            "seqs": [seqs[0], seqs[-1]],
            "n": len(batch),
            "status": res.status,
            "rtt_ms": round(res.rtt_ms),
            "tx": res.tx_bytes,
            "rx": res.rx_bytes,
            "new_conn": res.new_connection,
            "resumed": res.tls_resumed,
        }

        if res.status == 200:
            self.outbox.ack(seqs)
            self.failures = 0
            self.backoff_until = 0.0
            self.pending_acks = []
            self._apply_commands(data.get("cmd") or [])
            if self.batch_size < self.cfg.batch_max:
                self.batch_size = min(self.cfg.batch_max, self.batch_size * 2)
            log("sent", **common, result=data.get("n"), alert=data.get("alert"), queue=self.outbox.depth())
            return SendResult("ok", res.status, response=data)

        error = str(data.get("error", "")) or f"http_{res.status}"
        if res.status == 401 and error == "timestamp_out_of_window":
            log("clock_corrected", **common, offset_ms=self.clock.offset_ms)
            return SendResult("retry", res.status, error)  # retried immediately with the corrected clock
        if res.status == 400:
            # The server will never accept this batch as is: a bug on our side. Park it.
            self.outbox.dead_letter(batch, json.dumps(data)[:500])
            log("dead_lettered", **common, error=error, detail=data.get("errors"))
            return SendResult("dead", res.status, error)
        if res.status == 413:
            self.batch_size = max(1, len(batch) // 2)
            log("batch_too_large", **common, next_batch=self.batch_size)
            return SendResult("retry", res.status, error)
        if res.status in (401, 403):
            wait = self._backoff(300.0)
            log("auth_refused", **common, error=error, backoff_s=round(wait))
            return SendResult("blocked", res.status, error)
        if res.status == 429:
            retry_after = float(res.headers.get("retry-after", "10") or 10)
            wait = self._backoff(retry_after)
            log("rate_limited", **common, backoff_s=round(wait))
            return SendResult("retry", res.status, error)
        wait = self._backoff()
        log("server_error", **common, error=error, backoff_s=round(wait, 1))
        return SendResult("retry", res.status, error)

    def _learn_clock(self, res: Response) -> None:
        st = res.headers.get("x-server-time")
        if not st or not st.isdigit():
            return
        local_mid = int(time.time() * 1000) - int(res.rtt_ms / 2)
        offset = int(st) - local_mid
        # Ignore network jitter; correct only real skew (no NTP yet, RTC drift).
        if abs(offset - self.clock.offset_ms) > 2000:
            self.clock.offset_ms = offset
            self.outbox.set_meta("clock_offset_ms", str(offset))
            log("clock_offset", offset_ms=offset)

    def _apply_commands(self, cmds: list[dict[str, Any]]) -> None:
        for c in cmds:
            if c.get("type") == "set_interval" and isinstance(c.get("interval_s"), int | float):
                self.interval_s = float(max(5, min(3600, c["interval_s"])))
                self.outbox.set_meta("interval_s", str(self.interval_s))
                log("command_applied", id=c.get("id"), type="set_interval", interval_s=self.interval_s)
            if c.get("id"):
                self.pending_acks.append(str(c["id"]))

    def flush(self, max_requests: int = 20) -> int:
        """Send queued readings until empty, a failure, or max_requests. Returns readings sent."""
        sent = 0
        for _ in range(max_requests):
            if time.monotonic() < self.backoff_until:
                break
            batch = self.outbox.peek(self.batch_size)
            if not batch:
                break
            results = [self.send(b) for b in self.plan_batches(batch)]
            if all(r.outcome in ("ok", "dead") for r in results):
                sent += len(batch)
                continue
            if any(r.outcome == "retry" and r.status in (401, 413) for r in results):
                continue  # fixed on our side (clock corrected, batch halved): go again right away
            break
        return sent

    # -- main loop ----------------------------------------------------------------------

    def run(self, stop: threading.Event) -> None:
        log(
            "start",
            device_id=self.cfg.device_id,
            kid=self.cfg.kid,
            interval_s=self.interval_s,
            url=self.cfg.url,
            mode=self.cfg.mode,
            epoch=self.outbox.seq_epoch,
            queue=self.outbox.depth(),
            boot_id=self.boot_id,
        )
        notify = _Notifier()
        next_capture = time.monotonic()
        while not stop.is_set():
            now = time.monotonic()
            if now >= next_capture:
                try:
                    self.capture()
                except Exception as e:  # a sensor or modem driver bug must not kill the agent
                    log("capture_failed", error=repr(e)[:200])
                next_capture += self.interval_s
                if next_capture < now:
                    next_capture = now + self.interval_s
            if self.outbox.depth():
                self.flush()
            notify.watchdog()
            wake = next_capture
            if self.outbox.depth() and self.backoff_until > time.monotonic():
                wake = min(wake, self.backoff_until)
            stop.wait(max(0.05, wake - time.monotonic()))
        # Shutting down: one last bounded attempt to drain the queue.
        deadline = time.monotonic() + 10
        while self.outbox.depth() and time.monotonic() < deadline and self.flush(max_requests=1):
            pass
        log("stop", queue=self.outbox.depth())


class _Notifier:
    """Minimal sd_notify for systemd's watchdog (no dependency)."""

    def __init__(self) -> None:
        self.addr = os.environ.get("NOTIFY_SOCKET")
        self.sock: socket.socket | None = None
        if self.addr:
            if self.addr.startswith("@"):
                self.addr = "\0" + self.addr[1:]
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            self._send(b"READY=1")

    def _send(self, msg: bytes) -> None:
        if self.sock and self.addr:
            with contextlib.suppress(OSError):
                self.sock.sendto(msg, self.addr)

    def watchdog(self) -> None:
        self._send(b"WATCHDOG=1")


def build_agent(cfg: AgentConfig) -> Agent:
    sensor_cfg = dict(cfg.sensor)
    modem_cfg = dict(cfg.modem)
    sensor = make_sensor(sensor_cfg.pop("type"), **sensor_cfg)
    modem = make_modem(modem_cfg.pop("type"), **modem_cfg)
    signals = []
    for sc in cfg.signals:
        sc = dict(sc)
        signals.append(make_signal(sc.pop("type"), **sc))
    transport = HttpClient(
        cfg.url, mode=cfg.mode, timeout=cfg.timeout_s, bind_interface=cfg.bind_interface, cafile=cfg.cafile
    )
    outbox = Outbox(cfg.outbox_path, cfg.max_rows)
    return Agent(cfg, sensor=sensor, modem=modem, outbox=outbox, transport=transport, signals=signals)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Cold-chain device agent")
    p.add_argument("--config", default="/etc/coldchain/agent.toml")
    p.add_argument("--once", action="store_true", help="capture one reading, flush, exit (smoke test)")
    args = p.parse_args(argv)
    cfg = load_config(args.config)
    agent = build_agent(cfg)
    if args.once:
        agent.capture()
        sent = agent.flush()
        log("once", sent=sent, queue=agent.outbox.depth())
        return 0 if agent.outbox.depth() == 0 else 1
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    agent.run(stop)
    return 0


if __name__ == "__main__":
    sys.exit(main())
