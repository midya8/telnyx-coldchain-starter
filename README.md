# Cold-chain monitor on a Telnyx IoT SIM + Telnyx Edge Compute

A starter kit for getting a real sensor online over cellular and into a backend that
handles everything a cellular device does wrong: retries, out-of-order bursts after a
dead zone, broken probes, drifting clocks, wiped storage, and SIMs that get suspended or
run out of data.

The use case is the cold chain: a shipment of vaccines has to stay at 2-8 °C, and you want
to know where it is and whether it was dropped. The device that actually ran for this repo
is an **iPhone with a Telnyx eSIM**, reporting its GPS fix and its peak acceleration (a
shock event at 2.5 g) over cellular to an Edge Function. The same agent code also drives a
**Raspberry Pi with an LTE HAT and a DS18B20 temperature probe**; that path is written and
tested against the simulator, but was never run on hardware. Each device's state lives in
its own Stateful Actor; device registry, thresholds and SIM status live in KV.

```mermaid
flowchart LR
  subgraph Device["iPhone + Telnyx eSIM (Pythonista), or Raspberry Pi + LTE HAT"]
    P[GPS fix, motion peak,<br/>or DS18B20 probe] --> A[coldchain agent]
    M[radio: RAT, and RSRP/SINR on a modem] --> A
    A <--> O[(SQLite outbox<br/>seq assigned at capture)]
  end
  A -- "HTTPS POST /v1/telemetry<br/>HMAC-signed batch" --> F
  subgraph Edge["Telnyx Edge Compute"]
    F[Edge Function<br/>auth, validation, routing] -- "ingest(batch)" --> D["Device actor (one per device)<br/>dedupe, alerts, offline alarm"]
    F <--> K[(KV: registry, config,<br/>SIM status cache)]
    F -- "env.TELNYX" --> W[Wireless API:<br/>SIM status, usage]
  end
  F --> UI["/ dashboard · /v1/fleet · /metrics · /v1/devices/:id/diagnose"]
```

## Status

| Part | State |
|---|---|
| Backend: function, Device actor, KV, diagnosis, dashboard | Built. 94 tests, plus every simulator scenario passing against the real actor runtime (`telnyx-edge dev`) |
| Device agent, outbox, signing, modem and probe drivers | Built. 70 tests, incl. TLS byte counting against a real TLS server and the benchmark run end to end with stand-ins for the iPhone |
| Simulator (10 misbehaviour scenarios) | Built, passing |
| Benchmark harness, observer, report | Built, dry-run validated, and runnable on the iPhone (`bench_iphone.py`). **No results yet: the iPhone run is next** |
| Deployed on Telnyx Edge Compute | Live at <https://coldchain-ingest-791b84bf-5.telnyxcompute.com> since 2026-12-02. All 11 simulator scenarios pass against it |
| Real device on a real SIM | **iPhone 13 Pro on a Telnyx eSIM** ([docs/iphone.md](docs/iphone.md)), running since 2026-12-04, roaming on Telcel LTE in Mexico: readings with GPS and motion accepted, offline detection seen live. The shock test on the phone is still to do. Connectivity notes and what broke: [docs/connectivity.md](docs/connectivity.md) |
| Raspberry Pi + LTE HAT + probe | Code, installer and docs written; drivers unit-tested and the whole agent run against the simulator. **Never run on hardware** |

## Try the cloud side without hardware (5 minutes)

Needs Docker, Node 20+, [uv](https://docs.astral.sh/uv/).

```bash
scripts/install-telnyx-edge.sh            # pinned CLI, checksum-verified, into ~/.local/bin
(cd edge && npm ci)
scripts/dev-up.sh                         # function + actors + Dapr + Postgres in Docker (first run pulls ~1 GB)
```

Expected: `coldchain-ingest is up: http://127.0.0.1:8787  (dashboard read token: dev-read-token)`

```bash
cd device && uv sync
uv run coldchain-sim --scenario all --check --offline-after 15 --duration 40 --interval 2
```

Expected (one line per simulated device):

```
PASS  steady        sim-steady-01          acc=20 late=0 dup=0 rej=0 gaps=0 lost=0 delivery=1 alert=ok ...
PASS  retry         sim-retry-01           acc=20 late=0 dup=3 rej=0 gaps=0 lost=0 delivery=1 ... responses_lost=3
PASS  reorder       sim-reorder-01         acc=28 late=3 dup=1 rej=0 gaps=0 lost=0 delivery=1 ...
PASS  silent        sim-silent-01          acc=4 ... conn=offline queue=0 diagnose=device_app_silent
...
```

Open <http://127.0.0.1:8787/> and paste `dev-read-token` for the live dashboard.
The dev stack uses throwaway credentials from `edge/dev/compose.override.yaml` and mock SIMs.

The same run works against a deployment: set `COLDCHAIN_URL` to the function URL and
`COLDCHAIN_ADMIN_TOKEN` / `COLDCHAIN_READ_TOKEN` from your secret manager. There, `silent`
diagnoses as `device_silent`, because simulated SIM ids can't be looked up in the Wireless API.
On macOS with a python.org build of Python, HTTPS fails with `CERTIFICATE_VERIFY_FAILED`
until you run its "Install Certificates" command or set `SSL_CERT_FILE=/etc/ssl/cert.pem`.

## Hardware

**What ran: an iPhone.** The brief accepts a phone with a Telnyx eSIM when hardware is
blocked, and says it shows less of the job. It is what this repo was run on.

| Part | Example | Notes |
|---|---|---|
| iPhone XS/XR or later, unlocked | iPhone 13 Pro, iOS 27.2.1 | Settings > General > About > Carrier Lock: "No SIM restrictions" |
| Telnyx eSIM | `scripts/telnyx-sim.sh esim-buy` | $0.70, then $2/month while enabled, plus data by zone. Needs an account level above Trial |
| Pythonista 3 | App Store, $9.99 | Runs the agent (Python 3.10). Must stay on screen |
| Optional thermometer | Xiaomi LYWSD03MMC, stock firmware | Adds `temp_c` over Bluetooth (`--thermometer`); not tested on the phone |

**Written for, not built: a Raspberry Pi.** Full list, wiring and alternatives:
[docs/hardware.md](docs/hardware.md).

| Part | Example | Notes |
|---|---|---|
| Raspberry Pi 4 Model B (2 GB+) or Pi 5 | raspberrypi.com | Raspberry Pi OS Lite 64-bit (Bookworm) |
| LTE modem HAT | Waveshare SIM7600G-H 4G HAT (B) | Global LTE Cat-4, nano SIM slot. Telnyx has a [tutorial](https://developers.telnyx.com/docs/v2/wireless/wireless/tutorial/sim7600_a_rasp_pui_hat/) for this module family. For LTE-M / NB-IoT: Waveshare SIM7080G HAT |
| Temperature probe | DS18B20 waterproof, e.g. Adafruit 381 | Includes the 4.7 kΩ pull-up |
| Telnyx IoT SIM | Physical SIM, ordered from the Telnyx portal | The HAT takes a nano SIM (see docs/hardware.md on eSIM) |

Wiring (DS18B20 to the Pi header, through the HAT's pass-through pins): red to 3.3 V (pin 1),
black to GND (pin 6), yellow to GPIO4 (pin 7), 4.7 kΩ between yellow and 3.3 V.

## Zero to a reading on an iPhone (about 15 minutes with the phone, the eSIM and Pythonista)

The full guide, with what each setting is for: [docs/iphone.md](docs/iphone.md).

**1. Cloud (laptop).** Authenticate the CLI with a Telnyx API key, then one script does
the function registration, KV namespace, secrets, Telnyx API binding and ship:

```bash
telnyx-edge auth api-key set "$TELNYX_API_KEY"
scripts/setup-telnyx.sh                    # or: --bws-project <id> to keep generated secrets in Bitwarden
curl -fsS https://<your function host>/health/readiness
```

Expected: `ship` ends with `Func 'coldchain-ingest' is now deployed!` and its URL; the health check prints `ok`.

**2. eSIM (laptop, then phone).** Buy it, cap its data so a runaway device cannot burn
credit, and turn its activation code into a QR code:

```bash
export TELNYX_API_KEY=...                  # or prefix each command with `bws run --`
scripts/telnyx-sim.sh esim-buy                              # note the id
scripts/telnyx-sim.sh group-create coldchain-lab 50         # 50 MB cap; note the group id
scripts/telnyx-sim.sh group-assign <sim_card_id> <group_id>
scripts/telnyx-sim.sh esim-code <sim_card_id>               # LPA:1$...: works once
uvx segno --scale 10 -o esim.png 'LPA:1$...'                # single quotes: the code has $ signs
```

Scan `esim.png` with the iPhone Camera and tap "Cellular Plan". Then, on the phone: the new
line's Data Roaming on (if you're abroad) and Low Data Mode on; Cellular Data set to the new
line; Allow Cellular Data Switching off.

Expected: `scripts/telnyx-sim.sh status <sim_card_id>` shows `"status": "enabled"` and
`"esim": "installed"`; once the phone is on a network, `live_data_session` and `network`.

**3. Register the device (laptop).** Issues its key and writes the Pythonista bundle:

```bash
cd device
COLDCHAIN_ADMIN_TOKEN=... uv run coldchain-provision --platform iphone --url https://<host> \
  --device-id iphone-01 --sim-card-id <sim_card_id> --out ../provisioned
```

Expected: `registered iphone-01 (kid 1.1, sim <id>)`, then
`wrote ../provisioned/iphone-01/coldchain-iphone-iphone-01.zip (0600: it holds the device key)`.

**4. Phone.** AirDrop the zip to the phone, tap it in Files to unzip it, and move the whole
`coldchain-iphone` folder to On My iPhone > Pythonista 3. In Pythonista, open
`coldchain-iphone/run_iphone.py`, tap Run, and allow Location.

Expected, in Pythonista's console (from the real first run):

```
{"event":"iface","name":"pdp_ip0","present":true}
{"event":"gps_start","authorized":false}
{"event":"motion_start","rate_hz":50}
{"event":"start","device_id":"iphone-01","kid":"1.1","interval_s":30.0,...}
{"event":"capture","seq":0,"accel_peak_g":0.0,"rsrp_dbm":null,"rat":"LTE","queue":1}
{"event":"sent","seqs":[0,0],"n":1,"status":200,"rtt_ms":3065,...,"result":{"accepted":1,...},"alert":"ok","queue":0}
```

Then the dashboard at `https://<host>/` shows the phone, its last fix on a map link, and its
motion. Drop it onto a bed and a `shock` event appears. Keep Pythonista on screen: iOS pauses
it in the background, and the backend marks the phone offline after 75 s.

What did not work the first time is in [docs/connectivity.md](docs/connectivity.md).

## Raspberry Pi path (written and simulator-tested, not run on hardware)

**1. Cloud** and **SIM** as above, with a physical SIM in a group with a data limit.

**2. Register the device (laptop).** Issues its key and writes its config:

```bash
cd device
COLDCHAIN_ADMIN_TOKEN=... uv run coldchain-provision --url https://<host> \
  --device-id cc-fridge-01 --sim-card-id <sim_card_id> --out ../provisioned
scp ../provisioned/cc-fridge-01/{agent.toml,device.key} pi@<pi>:
```

Expected: `registered cc-fridge-01 (kid 1.1, sim <id>)`. The key file is 0600 and never printed.

**3. Device (on the Pi).** Wire the probe, insert the SIM, attach the antennas, then:

```bash
git clone <this repo> && cd telnyx-coldchain-starter
sudo scripts/install-pi.sh && sudo reboot          # enables 1-Wire on GPIO4
ls /sys/bus/w1/devices/                            # expect: 28-xxxxxxxxxxxx
sudo nmcli connection add type gsm ifname '*' con-name telnyx apn data00.telnyx
mmcli -m any | grep -E 'state|access tech|signal'  # expect: state connected, access tech lte
sudo nmcli radio wifi off                          # telemetry must use the cellular path
sudo install -o root -g coldchain -m 0640 ~/agent.toml /etc/coldchain/
sudo install -o coldchain -g coldchain -m 0600 ~/device.key /etc/coldchain/
```

**4. First reading.**

```bash
sudo -u coldchain /opt/coldchain/venv/bin/coldchain-agent --config /etc/coldchain/agent.toml --once
```

Expected (from the agent's tests, not a real Pi):

```
{"event":"capture","seq":0,"temp_c":4.62,"rsrp_dbm":-97.0,"rat":"LTE","queue":1}
{"event":"sent","seqs":[0,0],"n":1,"status":200,"rtt_ms":...,"result":{"accepted":1,...},"alert":"ok","queue":0}
```

Then `sudo systemctl start coldchain-agent` and watch it: `journalctl -u coldchain-agent -f`,
`telnyx-edge logs coldchain-ingest --tail`, and the dashboard at `https://<host>/`.
[docs/connectivity.md](docs/connectivity.md) ends with the evidence to capture on a Pi.

## Telemetry schema

[schema/telemetry.v1.schema.json](schema/telemetry.v1.schema.json). One POST carries a batch:

| Field | Type | Notes |
|---|---|---|
| `v` | `1` | schema version |
| `device_id` | string | `^[a-z0-9][a-z0-9-]{2,62}$`, must match the `X-Device-Id` header |
| `seq_epoch` | int | random per device store; changes only when the store is wiped (reflash) |
| `sent_at` | int, ms | device clock at transmission; separates clock skew from queueing delay |
| `boot_id`, `fw`, `queue_depth`, `cmd_acks` | optional | agent restarts, version, backlog after this batch, applied commands |
| `readings[]` | 1-200 | each: `seq` (monotonic, assigned at capture), `ts` (ms, device clock at capture), `temp_c` (°C, null if the probe failed, absent on a device without a probe), **`rsrp_dbm`** (null if not on LTE), optional `rsrq_db`, `sinr_db`, `rssi_dbm`, `rat`, `cell_id`, `lat` + `lon` + `pos_acc_m` (GPS fix), `accel_peak_g` (peak acceleration since the previous reading: a shock event at 2.5 g) |

The envelope must be valid or the request gets 400. Each reading is then checked on its own:
a reading with an impossible value is rejected alone, so it can never block the queue.

**Auth.** Per-device HMAC-SHA256 over `CC1\n<device_id>\n<kid>\n<timestamp>\n<sha256(body)>`,
with a key derived on the server from a master secret, so the server stores no per-device
secrets. Rotation keeps two keys valid until the device uses the new one. Details:
[docs/security.md](docs/security.md).

## Why Function vs Actor vs KV

| State or job | Where | Why |
|---|---|---|
| Auth, validation, routing, fan-out reads | Edge Function | Stateless per request; scales out freely |
| Per-device dedupe window, rolling window, alert streak, offline timer | `Device` actor, one per `device_id` | Read-modify-write on every batch. One instance per name and one call at a time, so a retry racing its original cannot double-count. KV is last-writer-wins and would race |
| Offline detection | the same actor's alarm | Every batch pushes the alarm out; if it fires, the device really went quiet. No polling, no cron |
| Registry (device → `sim_card_id`, accepted key ids) | KV | Read on every request, written rarely, shared by all function instances |
| Thresholds and feature flags | KV `config/*` | Changed with no redeploy (`PUT /v1/admin/config`), picked up within `KV_CACHE_TTL_S` |
| SIM status from the Wireless API | KV, 60 s TTL | Caps Wireless API calls however often the dashboard polls |

More in [docs/architecture.md](docs/architecture.md), including what changes at 10,000 devices.

## Observability: is it the device, the ingest, or the SIM?

- **Logs:** one structured JSON line per ingest call (`device_id`, seq range, accepted /
  late / duplicate / stale / rejected counts, latency, ingest lag, clock skew, queue depth),
  per rejection, per alert and connectivity transition. `telnyx-edge logs coldchain-ingest --tail`.
- **Signals beyond logs:** `/v1/fleet` (readings/min, duplicate rate, ingest lag p50/p95/p99,
  stalest devices), `/metrics` (Prometheus), the dashboard at `/`.
- **Diagnosis:** `GET /v1/devices/<id>/diagnose` answers "why is this device quiet?":

| Verdict | Meaning | Signal that decides it |
|---|---|---|
| `sim_blocked` / `sim_out_of_data` | (c) SIM disabled, in standby, or over its limit | Wireless API status and usage vs limit |
| `ingest_suspect` | (b) our side is partly broken (actors, KV) | every device and the canary went quiet at once |
| `device_offline_network` | (a) device off, out of coverage, modem down | SIM has no live data session |
| `device_app_silent` | (a) agent crashed or hung | SIM has a live data session, agent not posting |
| `device_rejected` | talking, but refused (bad clock, wrong key) | recent auth rejections for this device |

If the function is down entirely, nothing inside it can say so: the canary (a simulated
device posting from another network) sees its own POSTs fail within one interval. At a 20 s
reporting interval and `offline_after_s = 45`, each case shows within a minute.
Runbook: [docs/observability.md](docs/observability.md).

## Repository layout

```
edge/                     Telnyx Edge Compute project (telnyx.toml: function + Device actor)
  src/index.ts            routes: ingest, reads, admin
  src/device-actor.ts     the actor (thin: load, apply, persist, alarm)
  src/core/               pure logic: validation, auth, seq tracking, alerts, diagnosis, state
  test/                   vitest: unit + end-to-end through a strict in-process runtime fake
device/                   Python (stdlib only on the device)
  coldchain/agent.py      the agent: capture -> outbox -> signed batches, backoff, clock fix
  coldchain/ios.py        iPhone drivers (GPS, motion, RAT, Bluetooth) and the Pythonista entry points
  coldchain/httpclient.py HTTP/1.1 over ssl.MemoryBIO: counts every TLS byte
  coldchain/simulate.py   virtual misbehaving devices
  coldchain/bench/        benchmark harness, SIM usage observer, report
schema/                   telemetry JSON Schema + cross-language signing vectors
bench/                    benchmark plan and raw data
docs/                     architecture, security, observability, hardware, connectivity, dev log
scripts/                  install CLI, local stack, Telnyx setup, SIM helper, Pi installer
```

## Tests and CI

```bash
(cd edge && npm test)          # 94 tests: unit + function+actor end to end
(cd device && uv run pytest)   # 70 tests: signing vectors, outbox, parsers, TLS byte counting, agent, iPhone drivers, benchmark
```

CI (`.github/workflows/ci.yml`) runs both, checks the generated binding types match
`telnyx.toml`, and boots the real local runtime in Docker to run every simulator scenario
with `--check`.

## Benchmark

**Question:** how many bytes, and how much money per device per month, does one reading
cost over a Telnyx SIM, and how much do TLS session resumption, keep-alive and batching
change it? It runs on the iPhone (`bench_iphone.py` in the bundle) with the SIM's billed
usage polled from the laptop. Method, harness and raw data: [BENCHMARK.md](BENCHMARK.md).

## Building with Telnyx inference (OpenCode)

The repo carries `.opencode/opencode.json` with the `@telnyx/opencode` plugin, so OpenCode
uses Telnyx-hosted models here:

```bash
opencode auth login --provider telnyx --method "API Key"     # or: bws run -- opencode ... (TELNYX_API_KEY)
opencode run --model 'telnyx/zai-org/GLM-5.2' 'Summarize edge/src/core/diagnose.ts'
```

[AGENTS.md](AGENTS.md) tells coding agents how to build and test this repo. A real change in
this repo, the iPhone runner's "outside its folder" message, was made by OpenCode on
GLM-5.2; the prompt, and how Kimi-K2.6 did on the same task, are in
[docs/opencode.md](docs/opencode.md).

## License

MIT, see [LICENSE](LICENSE).
