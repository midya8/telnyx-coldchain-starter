"""coldchain-sim: virtual devices that misbehave on purpose.

Runs the real Agent (same outbox, signing, retry and clock logic as the hardware agent)
with a mock probe and radio, plus a chaos layer, against any ingest URL: the local
`telnyx-edge dev` stack or the deployed function. Lets someone without hardware run the
whole cloud side, and reproduces on demand what a real device on a real network does
only occasionally.

Scenarios:
  steady        normal reporting
  heat          the fridge warms past the threshold: expect a too_warm alert
  retry         30% of responses are lost after the server processed them: duplicates, no loss
  reorder       every batch is split and sent newest half first: late readings, no loss
  dead-zone     no network for a while (capture continues): offline, then a burst on reconnect
  malformed     impossible readings mixed in, plus a garbage body and a bad signature
  skew          device clock 10 minutes slow: refused once, self-corrects from x-server-time
  reflash       outbox wiped mid-run: new seq epoch, dedupe restarts cleanly
  sensor-fault  the probe stops answering: expect sensor_fault
  silent        the device stops sending: offline alarm, then diagnosis
  canary        one steady low-rate device, to run next to real hardware (ingest liveness)

  coldchain-sim --url http://127.0.0.1:8787 --scenario all --check
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from .agent import Agent, AgentConfig, Clock, log
from .httpclient import HttpClient, Response, TransportError
from .modem import ModemInfo
from .outbox import Outbox
from .protocol import signed_headers
from .sensors import MockSensor

ALL = ["steady", "heat", "retry", "reorder", "dead-zone", "malformed", "skew", "reflash", "sensor-fault", "silent"]


class FakeRadio:
    def __init__(self, rng: random.Random) -> None:
        self.rng = rng

    def read(self) -> ModemInfo:
        return ModemInfo(
            rat="LTE",
            rsrp_dbm=round(-95 + self.rng.gauss(0, 2), 1),
            rsrq_db=-10.0,
            sinr_db=round(8 + self.rng.gauss(0, 1), 1),
            cell_id="sim-cell-1",
        )


class ChaosTransport:
    def __init__(self, inner: HttpClient, rng: random.Random) -> None:
        self.inner = inner
        self.rng = rng
        self.lose_response_p = 0.0
        self.blackout_until = 0.0
        self.lost = 0

    def post(self, path: str, body: bytes, headers: dict[str, str]) -> Response:
        if time.monotonic() < self.blackout_until:
            raise TransportError("no network (simulated dead zone)")
        res = self.inner.post(path, body, headers)
        if res.status == 200 and self.rng.random() < self.lose_response_p:
            self.lost += 1
            raise TransportError("response lost (simulated): the server did process this batch")
        return res


class ReorderingAgent(Agent):
    def plan_batches(self, batch: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
        if len(batch) < 2:
            return [batch]
        mid = len(batch) // 2
        return [batch[mid:], batch[:mid]]


@dataclass
class Api:
    url: str
    admin_token: str
    read_token: str

    def call(self, method: str, path: str, body: Any = None, token: str | None = None) -> tuple[int, Any]:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.url.rstrip("/") + path, data=data, method=method)
        req.add_header("authorization", f"Bearer {token or self.admin_token}")
        if data is not None:
            req.add_header("content-type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw or b"null")
            except json.JSONDecodeError:
                return e.code, raw.decode(errors="replace")

    def credentials(self, device_id: str, sim_card_id: str) -> tuple[str, bytes]:
        st, body = self.call(
            "PUT", f"/v1/admin/devices/{device_id}", {"sim_card_id": sim_card_id, "label": "simulated"}
        )
        if st == 200:  # already registered: issue a fresh key (the old one stays valid until this one is used)
            st, body = self.call("POST", f"/v1/admin/devices/{device_id}/rotate-key")
        if st not in (200, 201):
            raise SystemExit(f"could not register {device_id}: HTTP {st} {body}")
        cred = body["credentials"]
        return cred["kid"], bytes.fromhex(cred["device_key"])

    def device(self, device_id: str) -> dict[str, Any]:
        return self.call("GET", f"/v1/devices/{device_id}?sim=0", token=self.read_token)[1]

    def diagnose(self, device_id: str) -> dict[str, Any]:
        return self.call("GET", f"/v1/devices/{device_id}/diagnose", token=self.read_token)[1]


@dataclass
class SimDevice:
    scenario: str
    device_id: str
    agent: Agent
    sensor: MockSensor
    chaos: ChaosTransport
    outbox_path: str
    notes: dict[str, Any] = field(default_factory=dict)


def make_device(api: Api, url: str, scenario: str, index: int, interval: float, workdir: str, seed: int) -> SimDevice:
    device_id = "canary-01" if scenario == "canary" else f"sim-{scenario}-{index:02d}"
    # Stable fake SIM id per device (mock SIM provider only; never a real Telnyx SIM).
    sim_card_id = f"5150{index:04d}-0000-4000-8000-{hashlib.sha256(device_id.encode()).hexdigest()[:12]}"
    kid, key = api.credentials(device_id, sim_card_id)
    rng = random.Random(seed + index)
    sensor = MockSensor(seed=seed + index)
    chaos = ChaosTransport(HttpClient(url, mode="keepalive", timeout=15), rng)
    path = os.path.join(workdir, f"{device_id}.sqlite3")
    cfg = AgentConfig(
        device_id=device_id, kid=kid, device_key=key, url=url, interval_s=interval, batch_max=20, outbox_path=path
    )
    cls = ReorderingAgent if scenario == "reorder" else Agent
    clock = Clock(-600_000) if scenario == "skew" else Clock(0)
    agent = cls(cfg, sensor=sensor, modem=FakeRadio(rng), outbox=Outbox(path), transport=chaos, clock=clock, rng=rng)
    return SimDevice(scenario, device_id, agent, sensor, chaos, path)


def run_device(d: SimDevice, api: Api, duration: float, interval: float, stop: threading.Event) -> None:
    start = time.monotonic()
    i = 0
    if d.scenario == "retry":
        d.chaos.lose_response_p = 0.3
    while not stop.is_set() and time.monotonic() - start < duration:
        elapsed = time.monotonic() - start
        sc = d.scenario
        if sc == "heat" and i == 4:
            d.sensor.heat(+6.0)  # 4.5 C -> ~10.5 C
        if sc == "sensor-fault" and i == 3:
            d.sensor.fail = True
        if sc == "dead-zone" and i == 3:
            d.chaos.blackout_until = time.monotonic() + d.notes.get("blackout_s", duration / 2)
            d.notes["blackout_started"] = round(elapsed, 1)
        if sc == "malformed":
            d.sensor.heat(999.0 if i % 5 == 4 else 0.0)  # impossible temperature on every 5th reading
            if i == 2:
                d.notes["garbage_body"] = send_raw(d, b"{not json", sign=True)
                d.notes["bad_signature"] = send_raw(d, b'{"v":1}', sign=False)
        if sc == "reflash" and i == 6:
            d.agent.outbox.close()
            for suffix in ("", "-wal", "-shm"):  # WAL mode: the journal files must go too
                if os.path.exists(d.outbox_path + suffix):
                    os.remove(d.outbox_path + suffix)
            d.agent.outbox = Outbox(d.outbox_path)
            d.notes["new_epoch"] = d.agent.outbox.seq_epoch
        if sc == "silent" and i == 4:
            d.notes["went_silent_at"] = round(elapsed, 1)
            return
        d.agent.capture()
        # The reorder device sends every third capture, so each batch has readings to shuffle.
        if sc != "reorder" or i % 3 == 2:
            d.agent.flush()
        i += 1
        stop.wait(interval)
    # Drain what is left (dead zone backlog, lost responses).
    deadline = time.monotonic() + 30
    while d.agent.outbox.depth() and time.monotonic() < deadline:
        d.agent.backoff_until = 0
        d.agent.flush()
        time.sleep(0.2)


def send_raw(d: SimDevice, body: bytes, sign: bool) -> int:
    headers = signed_headers(
        d.device_id, d.agent.cfg.kid, d.agent.cfg.device_key if sign else b"x" * 32, body, d.agent.clock.now_ms()
    )
    try:
        return d.chaos.inner.post("/v1/telemetry", body, headers).status
    except TransportError:
        return -1


def check(d: SimDevice, api: Api) -> tuple[bool, str]:
    v = api.device(d.device_id)
    st = (v or {}).get("state") or {}
    seq, totals = st.get("seq", {}), st.get("totals", {})
    trans = st.get("transitions", [])
    kinds = {(t["kind"], t["to"]) for t in trans}
    drained = d.agent.outbox.depth() == 0
    sc = d.scenario
    summary = (
        f"acc={totals.get('accepted')} late={totals.get('late')} dup={totals.get('duplicate')} "
        f"rej={totals.get('rejected')} gaps={seq.get('gaps_open')} lost={seq.get('lost')} "
        f"delivery={seq.get('delivery_ratio')} alert={st.get('alert', {}).get('state')} "
        f"conn={st.get('connectivity', {}).get('state')} queue={d.agent.outbox.depth()}"
    )
    no_loss = seq.get("gaps_open") == 0 and seq.get("lost") == 0 and drained
    ok = {
        "steady": no_loss and totals.get("duplicate") == 0,
        "canary": no_loss,
        "heat": ("alert", "too_warm") in kinds and no_loss,
        "retry": no_loss and totals.get("duplicate", 0) > 0,
        "reorder": no_loss and totals.get("late", 0) > 0,
        "dead-zone": no_loss
        and (("connectivity", "offline") in kinds or d.notes.get("blackout_s", 0) < d.notes.get("offline_after", 75)),
        "malformed": drained
        and totals.get("rejected", 0) > 0
        and totals.get("accepted", 0) > 0
        and d.notes.get("garbage_body") == 400
        and d.notes.get("bad_signature") == 401,
        "skew": drained
        and totals.get("accepted", 0) > 0
        and any(r["reason"] == "timestamp_out_of_window" for r in st.get("recent_rejections", [])),
        "reflash": ("seq_epoch", str(d.notes.get("new_epoch"))) in kinds and drained,
        "sensor-fault": ("alert", "sensor_fault") in kinds,
        "silent": st.get("connectivity", {}).get("state") == "offline",
    }[sc]
    if sc == "silent":
        diag = api.diagnose(d.device_id)
        summary += f" diagnose={diag.get('verdict')}"
        ok = ok and diag.get("verdict") in ("device_app_silent", "device_offline_network", "device_silent")
    if d.chaos.lost:
        summary += f" responses_lost={d.chaos.lost}"
    return ok, summary


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default=os.environ.get("COLDCHAIN_URL", "http://127.0.0.1:8787"))
    p.add_argument("--admin-token", default=os.environ.get("COLDCHAIN_ADMIN_TOKEN", "dev-admin-token"))
    p.add_argument("--read-token", default=os.environ.get("COLDCHAIN_READ_TOKEN", "dev-read-token"))
    p.add_argument("--scenario", default="steady", help=f"one of: {', '.join(ALL + ['canary'])}, or all")
    p.add_argument("--devices", type=int, default=1, help="devices per scenario")
    p.add_argument("--interval", type=float, default=2.0, help="seconds between readings")
    p.add_argument("--duration", type=float, default=30.0, help="seconds per scenario")
    p.add_argument(
        "--offline-after",
        type=int,
        default=None,
        help="temporarily set offline_after_s in the server config (e.g. 15 for a quick 'silent' run)",
    )
    p.add_argument("--check", action="store_true", help="assert the expected server-side outcome; exit 1 on failure")
    p.add_argument("--seed", type=int, default=1)
    a = p.parse_args(argv)

    api = Api(a.url, a.admin_token, a.read_token)
    scenarios = ALL if a.scenario == "all" else a.scenario.split(",")
    previous_offline = None
    if a.offline_after:
        st, cfg = api.call("GET", "/v1/admin/config")
        previous_offline = cfg["alerts"]["offline_after_s"] if st == 200 else None
        api.call("PUT", "/v1/admin/config", {"alerts": {"offline_after_s": a.offline_after}})

    workdir = tempfile.mkdtemp(prefix="coldchain-sim-")
    offline_after = a.offline_after or 75
    # Telling "device silent" from "ingest down" needs another device that keeps talking:
    # a silent run brings a canary along for the whole wait.
    if "silent" in scenarios and "canary" not in scenarios:
        scenarios = scenarios + ["canary"]
    devices = [
        make_device(api, a.url, sc, i + 1, a.interval, workdir, a.seed)
        for sc in scenarios
        for i in range(1 if sc == "canary" else a.devices)
    ]
    for d in devices:
        d.notes["offline_after"] = offline_after
        if d.scenario == "dead-zone":
            d.notes["blackout_s"] = min(a.duration * 0.6, offline_after + 10)
    stop = threading.Event()
    wait_offline = offline_after + 5 if "silent" in scenarios else 0
    threads = [
        threading.Thread(
            target=run_device,
            args=(d, api, a.duration + (wait_offline if d.scenario == "canary" else 0), a.interval, stop),
            daemon=True,
        )
        for d in devices
    ]
    log("sim_start", url=a.url, scenarios=scenarios, devices=len(devices), interval_s=a.interval, duration_s=a.duration)
    try:
        for t in threads:
            t.start()
        if wait_offline:
            log("sim_wait_offline", seconds=a.duration + wait_offline)
        for t in threads:
            t.join()
    except KeyboardInterrupt:
        stop.set()
    finally:
        if previous_offline is not None:
            api.call("PUT", "/v1/admin/config", {"alerts": {"offline_after_s": previous_offline}})

    failed = 0
    print()
    for d in devices:
        ok, summary = check(d, api)
        failed += 0 if ok else 1
        mark = ("PASS" if ok else "FAIL") if a.check else "    "
        print(f"{mark}  {d.scenario:<13} {d.device_id:<22} {summary}")
    return 1 if (a.check and failed) else 0


if __name__ == "__main__":
    raise SystemExit(main())
