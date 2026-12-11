# Demo script (25 minutes)

The device is an iPhone on a Telnyx eSIM, running the agent in Pythonista
([docs/iphone.md](docs/iphone.md)). It reports its GPS fix and its peak acceleration; a peak
of 2.5 g or more is a shock event.

**Setup before the call**

- Phone plugged into the laptop and mirrored on screen (QuickTime Player > New Movie
  Recording > pick the iPhone as the camera), so the Pythonista console is visible.
- On the phone: Wi-Fi off, the phone's own line off (Settings > Cellular > that line > Turn
  On This Line), so the Telnyx line is the only way out. Low Data Mode on.
- `run_iphone.py` running in Pythonista, on screen. Report every 10 s instead of 30:
  `POST /v1/admin/devices/iphone-01/commands {"type":"set_interval","interval_s":10}`
  (the phone applies it at its next check-in).
- A cushion within reach for the drop test.

| Window | Command |
|---|---|
| Dashboard | `https://<host>/` (read token pasted) |
| Ingest logs | `telnyx-edge logs coldchain-ingest --tail` |
| Phone | the mirrored screen: Pythonista's console |
| Laptop shell | repo root, tokens loaded with `bws run --`, the SIM id at hand |

## 1. Live demo (8-10 min)

1. **It is real and it is cellular (1 min).** On the phone: Wi-Fi off, one line on. In the
   console: `capture ... "rat":"LTE","lat":...,"accel_peak_g":...` then `sent ... status 200`.
   In the ingest logs, the same seq arriving. From the network side,
   `scripts/telnyx-sim.sh status <sim>`: `live_data_session` connected, the network's
   MCC-MNC, and the data used so far.
2. **State change: drop it (2 min).** Drop the phone onto the cushion. The next reading
   carries `accel_peak_g` above 2.5, and the device card lists a `shock` event with the
   position it happened at. Pick it up and walk: the fix and its map link move.
3. **Dead zone and reconnect burst (2 min).** Airplane mode on (a repeatable stand-in for a
   basement or a truck's cargo hold). The console keeps capturing, sends fail and back off,
   the queue grows. Drop the phone once more while it's offline. After 75 s the dashboard
   marks the phone offline (the actor's alarm, no polling). Airplane mode off: one burst
   drains the backlog, the transition records how long it was silent, `gaps open` stays 0,
   and the offline shock shows up at the time it happened, not the time it arrived. (A
   reading that arrives *out of order* is marked "reported late"; a backlog arrives in order.)
4. **SIM health vs device health (2 min).** `scripts/telnyx-sim.sh standby <sim>`: the phone
   goes quiet; click diagnose: `SIM_BLOCKED: SIM is in standby`. `scripts/telnyx-sim.sh enable
   <sim>` (the phone can take a minute to reattach). Then stop the script in Pythonista:
   diagnose says `DEVICE_APP_SILENT`: the SIM still has a live data session, but the agent
   isn't posting. Same symptom on the dashboard, different cause, and the system tells them
   apart.
5. **Edge Compute in action (1 min).** `telnyx-edge actors instances Device` (one per
   device), `GET /v1/devices/iphone-01` before and after (seq, totals, transitions, last
   fix), and a KV change with no redeploy:
   `PUT /v1/admin/config {"alerts":{"shock_g":1.5}}`. A gentler knock is now a shock.
   Put it back to 2.5 afterwards.
6. **The simulator (1 min, optional).** `coldchain-sim --scenario retry,reorder,malformed --check`
   against the live URL: duplicates, late readings and rejected values, no gaps.

## 2. Walkthrough and decisions (7-10 min)

- **Device choice, honestly:** the brief's phone fallback. The kit's Raspberry Pi path (LTE
  HAT, DS18B20 probe, radio metrics from the modem) is written and simulator-tested but was
  never on hardware. The same agent runs both: only the drivers differ. What the phone can't
  show: RSRP/SINR (iOS has no API for them) and running unattended (iOS pauses Pythonista in
  the background).
- **Use case and schema:** cold-chain shipments; GPS fix and motion peak on the phone,
  temperature on the Pi design; `seq` assigned at capture and persisted, `seq_epoch` for
  reflashes, `sent_at` to separate clock skew from queueing.
- **Auth:** derived per-device HMAC keys; rotation with two kids; replay window plus dedupe
  (docs/security.md).
- **Function vs Actor vs KV:** the table in the README. The one-line version: anything that
  is read-modify-write per device goes in that device's actor; shared, read-mostly config
  goes in KV; the function stays stateless.
- **Messy behaviour:** duplicates, out-of-order, bursts, bad values, skew, reflash: each
  has a test and a simulator scenario (docs/architecture.md table).
- **Benchmark:** the question, the three byte layers (app / interface / billed), the iPhone
  result table, and the biggest threat to validity (billing-counter granularity and lag, and
  iOS's own cellular traffic; how the silent periods and the run-wide reconciliation check it).
- **Hardest bug:** dev-log entry 3. Unit tests green; real actor runtime 500 on every
  ingest; the structured `unhandled` log line had the runtime's `CodecError: cannot encode
  circular reference at .window[2]`; cause: `latest` aliased an entry of `window`; fix plus
  making the test fake as strict as production, proven by putting the bug back and watching
  8 tests fail.
- **A field failure, found from evidence:** no bars on the eSIM indoors. The Wireless API's
  connectivity log had zero entries, so the phone had never reached a network, and the
  phone's own SIM had no service either: coverage, not the eSIM. Outside, it attached to
  Telcel within minutes (docs/connectivity.md).
- **OpenCode:** `.opencode/opencode.json` with `@telnyx/opencode`; the key comes from the
  environment (`bws run --`). The runner's "outside its folder" message was made by OpenCode
  on Telnyx's GLM-5.2; the same task on Kimi-K2.6 timed out (docs/dev-log.md).

## 3. Q&A prep

**"What happens at 10,000 devices?"** Ingest is fine: one actor per device, each seeing one
call every 30 s; the function scales out. Keys are derived, so no secret store grows. What
breaks is `/v1/fleet`, which fans out to every actor: move to aggregation on write (sharded
metrics actors) or OTLP log export into a metrics backend. Wireless API: switch from
polling to SIM usage notifications. Cost: 10,000 × the per-device monthly number from the
benchmark.

**"Reporting every 5 s instead of every 60 s: cost and battery?"** Bytes scale with the
number of requests, not the payload: 12x the requests is roughly 12x the data at the same
per-request cost (benchmark table), and worse if the connection does not stay open. Batching
keeps the 5 s resolution and sends once a minute: most of the overhead is amortised away.
Battery: the modem's radio-on time dominates. With every 5 s the radio never sleeps; with
60 s (or batching) it can drop to idle/PSM between sends. On a mains-powered fridge
monitor, data cost matters more than battery; on a battery tracker, batching plus LTE-M
PSM is the answer.

**"A developer on Reddit says your delivery numbers don't match theirs."** Ask for their
setup (device, module, firmware, RAT, location, interval, connection mode) and raw data;
ours is published with the harness, so they can run the same plan against their own
deployment. Compare like with like (keep-alive vs fresh changes everything). If they found
something we missed, say so publicly, re-run, and update the post with the correction.

**"Why a phone?"** Travel during the challenge week, and the brief allows it. The device
code is the same agent a Pi would run; the Pi path's gaps are listed in the README rather
than hidden.

**Others worth having ready:** why HTTPS and not MQTT (Telnyx SIMs are data-only, HTTPS goes
straight to Edge Functions, no broker; MQTT bridged to HTTPS is a measured follow-up);
what if the device clock is wrong (401 with server time, self-corrects, skew recorded);
what if KV is down (registry reads fail → 500, device retries; cached entries keep working
for 15 s).
