# Benchmark: what does one reading cost on a Telnyx SIM?

> **Status: method and harness ready for the iPhone, no results yet.** The device is an
> iPhone 13 Pro on a Telnyx eSIM ([docs/iphone.md](docs/iphone.md)); the Raspberry Pi plan
> stays in the repo for anyone with the hardware. The numbers below come only from the real
> device on the Telnyx SIM. Nothing in this file is estimated except the clearly labelled
> predictions, which were written down *before* measuring so the results can prove them wrong.

## The question

*How many bytes per reading, and how many dollars per device per month, does it cost to
report a temperature over a Telnyx SIM, and how much do the connection strategy (full TLS
handshake per report, TLS session resumption, keep-alive) and batching change it?*

A developer sizing a fleet asks exactly this: "If I report every 30 s, what does that cost
per device?" The honest answer depends less on the 100-byte payload than on everything
around it (TLS, HTTP, TCP/IP), and that is what this measures.

## What is measured, at three layers

| Layer | Source | Includes | Excludes |
|---|---|---|---|
| **app** | `coldchain/httpclient.py`: TLS runs through `ssl.MemoryBIO`, so every TLS record in and out is counted, handshake separately | payload, HTTP headers, TLS records and handshake | TCP/IP headers, TCP handshake and teardown, DNS, retransmissions |
| **iface** | The cellular interface's counters before and after each phase, minus the background rate measured while idle: `/sys/class/net/<iface>/statistics/{tx,rx}_bytes` on Linux, `getifaddrs()` for `pdp_ip0` on iOS (32-bit counters, wrap handled) | every IP byte on the cellular link | anything the carrier counts differently |
| **SIM** | Telnyx Wireless API `current_billing_period_consumed_data`, polled from *another machine* by `coldchain-bench-observe` | what Telnyx bills | — this is the ground truth for cost |

The gaps between layers are results too: iface − app is TCP/IP overhead; SIM − iface is
carrier accounting (rounding, per-session minimums, if any).

Also recorded per request: RTT (device-side, no clock sync needed), capture-to-ingest
latency (server receive time − device capture time, needs NTP), new connection or reused,
TLS resumed or not. Per phase: RAT, RSRP / SINR distribution, serving cell.

## Method

**Plan:** [`bench/config/bytes-per-reading-iphone.toml`](bench/config/bytes-per-reading-iphone.toml)
on the iPhone, [`bench/config/bytes-per-reading.toml`](bench/config/bytes-per-reading.toml)
on a Pi. Four phases, identical except for the variable under test. The iPhone plan is
shorter (15-minute phases, 10 minutes of silence between them, about 90 minutes in all)
because Pythonista has to stay on screen for the whole run:

| Phase | Connection | Readings per POST | Interval | Duration (iPhone / Pi) | Readings (iPhone / Pi) |
|---|---|---|---|---|---|
| fresh-tls | new TCP + full TLS handshake each report | 1 | 10 s | 15 / 30 min | 90 / 180 |
| tls-resumption | new TCP, TLS session resumed | 1 | 10 s | 15 / 30 min | 90 / 180 |
| keepalive | one connection reused | 1 | 10 s | 15 / 30 min | 90 / 180 |
| keepalive-batch6 | one connection reused | 6 | 10 s | 15 / 30 min | 90 / 180 |

Every reading is a real one: on the iPhone, its GPS fix and motion peak, with the RAT.

**Controls**

- Same device, SIM, antenna position, firmware, payload schema and real readings in every
  phase. Phases run back to back on the same day; the radio context of each phase is
  recorded so a phase on a different RAT or a much weaker signal is visible, not hidden.
- The harness is the only thing sending telemetry: on a Pi the agent service is stopped, on
  the iPhone the normal runner isn't running. The socket is pinned to the cellular interface
  (`SO_BINDTODEVICE` to `wwan0` on a Pi, `IP_BOUND_IF` to `pdp_ip0` on iOS).
- **On the iPhone, Wi-Fi stays on, on purpose.** Everything else on the phone then uses
  Wi-Fi, so the SIM's billed usage is the harness's traffic plus whatever iOS still sends
  over cellular, which the silent periods measure. With Wi-Fi off, the whole phone's
  traffic would be billed to the SIM and swamp a few KB per reading. Wi-Fi Assist is turned
  off, so iOS doesn't move traffic to cellular when Wi-Fi is weak, and Low Data Mode is on.
- Silence after each phase (15 minutes on a Pi, 10 on the iPhone): the SIM's billed counter is attributed from the
  readings just before a phase and just after its silence. The silence also measures the
  OS's own background traffic on the interface (NTP, DNS, ModemManager), which is
  subtracted from the iface numbers.
- The SIM is polled from a laptop on Wi-Fi, never over the SIM being measured.
- DNS answers are cached by the client for 300 s, as the real agent does, so lookups are a
  small, constant share of every phase.

**Sample size:** 90 readings per phase on the iPhone (180 on a Pi). Per-request bytes are near-deterministic, so the
spread mostly comes from retransmissions and TLS ticket traffic; latency is noisier, which
is why percentiles are reported, not means.

**Reproduce it** against your own deployment.

**On an iPhone** (the published run): `coldchain-provision --platform iphone` puts the plan
in the bundle as `bench-plan.json`, next to `bench_iphone.py`.

1. On the laptop, start the observer first and leave it running:
   `bws run -- coldchain-bench-observe --sim-card-id <id> --out bench/out/iphone-sim_usage.csv`
2. On the phone: plug it in, Wi-Fi on, Wi-Fi Assist off, Low Data Mode on. Stop
   `run_iphone.py` if it's running. Open `bench_iphone.py` in Pythonista, tap Run, and pick
   the quick check (about 5 minutes) or the full run (about 90 minutes). Don't switch apps or
   lock the screen: iOS pauses Pythonista, and the phase would come out short.
3. When the console prints `bench_saved`, AirDrop the run folder from
   `coldchain-iphone/bench-out/` to the laptop, put it under `bench/data/`, and copy the
   observer's CSV into it as `sim_usage.csv`.
4. `coldchain-bench-report --run bench/data/<run id> --price-per-mb 0.20 --sim-fee 2.00`
   (0.20 is roughly Telnyx's zone 2 rate, where Mexico is; use your zone's).

**On a Raspberry Pi** (the same harness, not run on hardware for this repo):

```bash
# on the device
sudo systemctl stop coldchain-agent
coldchain-bench --plan bench/config/bytes-per-reading.toml --agent-config /etc/coldchain/agent.toml
# on a laptop, for the whole run (start it first)
bws run -- coldchain-bench-observe --sim-card-id <id> --out bench/out/<run id>/sim_usage.csv
# afterwards, with the run directory copied next to sim_usage.csv
coldchain-bench-report --run bench/out/<run id> --price-per-mb <your zone's rate> --sim-fee 2.00
```

`--quick` shortens every phase to 60 s for a dry run of the whole pipeline. The raw data of
the published run (`requests.jsonl`, `phases.jsonl`, `sim_usage.csv`, `environment.json`)
goes in `bench/data/<run id>/` with its `REPORT.md`.

## Predictions (written before measuring)

From protocol sizes, not measurements. The point is to check them.

1. **Fresh TLS costs several KB per reading**, dominated by the server's certificate
   chain in the handshake. The payload (~110 bytes) is noise.
2. **Session resumption cuts most of that** (no certificate), but each report still pays
   TCP setup and a short handshake.
3. **Keep-alive is cheapest per report** (only TLS record and HTTP header overhead per
   request), *as long as the connection survives*. At longer intervals, carrier NAT and
   server idle timeouts will close it, and keep-alive quietly turns into fresh or resumed.
   The interval at which that happens is a result worth measuring separately.
4. **Batching 6 readings divides the per-request overhead by about 6.** At this payload size,
   HTTP headers on both sides are a large share of a keep-alive request.
5. **Billed usage will be higher than app bytes** by the TCP/IP overhead. If the gap is far
   larger than the interface counters explain, Telnyx's accounting has a granularity or
   minimum that developers should know about.

## Results

*Pending: the iPhone run.* This section will hold the tables from
`REPORT.md` (bytes per reading at each layer, latency p50/p95/p99, monthly MB and cost at
30 s / 1 min / 5 min / 15 min), the chart, and a link to the raw data. Unflattering numbers
get published with the rest, along with what we would do about them.

## What could make these numbers wrong

- **Billing counter granularity and delay.** If the SIM counter updates in coarse steps or
  late, phase attribution is off. The observer logs every change; the report shows the
  smallest step seen, and the run-wide total is cross-checked against the sum of phases.
- **Background traffic.** Anything else on the interface during a phase (OS updates, an SSH
  session) inflates iface and SIM numbers. Mitigated by stopping services, measuring the
  idle rate and subtracting it, and running the device headless with Wi-Fi off.
- **Radio conditions change between phases.** Retransmissions on a weak signal add bytes.
  The RSRP/SINR per phase is in the report; a phase with a very different median is re-run.
- **One device, one location, one carrier, one RAT.** Results describe this setup: an
  iPhone roaming on LTE. LTE-M vs Cat-4, a module on a Pi, and other locations are separate
  runs (the harness takes the same plan).
- **iOS itself.** iOS may still send some traffic over cellular with Wi-Fi on; the silent
  periods measure it, and a phase whose iface or SIM numbers jump without matching app bytes
  is visible in the report. Whether `getifaddrs()` gives real counters for `pdp_ip0` inside
  the iOS sandbox is checked by the quick run: if they stay at zero, the iface layer is
  reported as missing rather than guessed. A phase paused by iOS (screen locked, app
  switched) shows fewer readings than its duration allows.
- **Roaming.** Traffic from a Telnyx SIM roaming in Mexico goes back to Telnyx's core before
  reaching the internet, which adds latency. Bytes don't depend on it.
- **Clock skew** affects capture-to-ingest latency only, not bytes or RTT. The run records
  whether NTP was synchronised.
- **Certificate chain size** depends on the TLS endpoint. A different domain or CA changes
  the fresh-TLS number; the handshake bytes are reported separately so this is visible.
