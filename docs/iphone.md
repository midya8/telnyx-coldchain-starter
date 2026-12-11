# iPhone fallback

The brief accepts "a smartphone with a Telnyx eSIM running a script" only if hardware is
truly blocked, because it shows less of the job. This is that fallback. It runs the same
agent as the Raspberry Pi, with the same outbox, signing, retries, clock correction and
downlink. Only the drivers differ (`device/coldchain/ios.py`).

By default the phone reports its own real signals: its **GPS fix** and its **peak
acceleration** between readings. That makes it a shipment tracker: where the goods are, and
whether they were dropped. A Bluetooth thermometer is optional (`--thermometer`).

## What it shows, and what it doesn't

| | Raspberry Pi + SIM7600 | iPhone + Telnyx eSIM |
|---|---|---|
| Real signal | DS18B20 temperature probe on 1-Wire | GPS fix (`lat`, `lon`, `pos_acc_m`) and peak acceleration (`accel_peak_g`). Optional Xiaomi LYWSD03MMC Bluetooth thermometer |
| Alerts | `too_warm`, `too_cold`, `sensor_fault` | A `shock` event when the peak reaches 2.5 g (`shock_g`). The temperature alerts too, with the thermometer. Without it, readings carry no `temp_c`, so no temperature alert runs |
| Radio metrics | RAT, RSRP, RSRQ, SINR, cell ID | RAT only: iOS has no public API for signal metrics, so `rsrp_dbm` is null |
| Cellular only | `SO_BINDTODEVICE` to `wwan0` | `IP_BOUND_IF` to `pdp_ip0`, plus Wi-Fi off for the demo |
| Runtime | systemd service with watchdog, survives reboots | Pythonista in the foreground, screen on, plugged in. iOS suspends it in the background |
| Benchmark harness | Yes | No (needs Linux interface counters) |
| Modem bring-up evidence | AT commands, `mmcli` | Settings screens only |

## What you need

- An iPhone XS/XR or later that is **unlocked**. Settings > General > About > Carrier Lock
  should say "No SIM restrictions".
- A **Telnyx eSIM**. Buy it through the API (`POST /v2/actions/purchase/esims` with
  `{"amount": 1}`) or in the portal. A Trial account can't buy one.
  - It costs $0.70, then $2 a month while it's enabled. The first month is prorated.
  - Data is billed by country zone. Mexico is in zone 2, at about $0.20/MB for the first
    100 MB. The US and Canada are cheaper.
- **Pythonista 3** from the App Store ($9.99). Its last update was April 2023 (Python 3.10),
  so check that it opens and runs a script on your iOS version first.
- Optional: a **Xiaomi Mijia LYWSD03MMC** thermometer on its stock firmware, for temperature.

## Keep the cost down

- **Cap the data.** Each SIM card group has a data limit. Set it with
  `PATCH /v2/sim_card_groups/{id}` and `{"data_limit": {"amount": "50", "unit": "MB"}}`, or in
  the portal.
  When the SIM reaches it, its status becomes `data_limit_exceeded` and data stops. The
  dashboard's diagnose button reports that.
- **The agent itself is small.** It uses about 1 KB per reading over a kept-alive
  connection, or 3–4 MB a day at the default 30 s interval.
- **The rest of the phone is the risk.** Whatever line is selected for cellular data carries
  all of the phone's traffic. Turn on Low Data Mode for the Telnyx line.
- **While testing, leave Wi-Fi on.** The agent binds to `pdp_ip0`, so its traffic still goes
  over the Telnyx line while everything else on the phone uses Wi-Fi. Turn Wi-Fi off for the
  demo, to show it runs on cellular alone.

## Phone setup

1. Install the eSIM:
   - Get its activation code from the API. The code works until the eSIM is installed.

     ```bash
     curl -s https://api.telnyx.com/v2/sim_cards/<sim_card_id>/activation_code \
       -H "Authorization: Bearer $TELNYX_API_KEY"
     ```

     It looks like `LPA:1$<SM-DP+ address>$<matching ID>`.
   - Turn it into a QR code on the laptop. Keep the single quotes, because of the `$` signs:
     `uvx segno --scale 10 -o esim.png 'LPA:1$…'`. Open `esim.png`, scan it with the iPhone
     Camera and tap "Cellular Plan". Delete `esim.png` afterwards.
   - Or type it in on the iPhone: Settings > Cellular > Add eSIM > Use QR Code > Enter Details
     Manually. The SM-DP+ address is the middle part; the matching ID is the activation code.
   - Label the line "Telnyx". See also
     [Telnyx's eSIM guide](https://support.telnyx.com/en/articles/8117401-how-to-setup-a-telnyx-esim-via-qr-code).
2. Settings > Cellular > Telnyx:
   - Turn on Data Roaming.
   - Turn on Low Data Mode.
   - Check that Cellular Data Network > APN is `data00.telnyx`.
3. Settings > Cellular > Cellular Data:
   - Pick Telnyx.
   - Turn off Allow Cellular Data Switching.

   When you're abroad, keep Data Roaming off on your own line. That way your carrier can't
   start a daily roaming charge.
4. For the demo, turn Wi-Fi off in Settings > Wi-Fi. The Control Center button only
   disconnects until tomorrow.

## Provision and copy

On the laptop:

```bash
bws run -- coldchain-provision --platform iphone \
  --url https://coldchain-ingest-791b84bf-5.telnyxcompute.com \
  --device-id iphone-01 --sim-card-id <sim_card_id>
```

Add `--thermometer` to read a LYWSD03MMC as well.

This registers the device with its SIM and writes
`provisioned/iphone-01/coldchain-iphone-iphone-01.zip`. The zip contains the agent code,
`agent.json`, the device key and `run_iphone.py`.

1. AirDrop the zip to the phone and tap it in Files to unzip it.
2. Open the `coldchain-iphone` folder in Pythonista. Either use the sidebar's
   External Files > Open…, or move the folder into Pythonista's own folder with Files.
3. Open `run_iphone.py` and tap Run. When iOS asks, allow Location ("While Using the App"),
   and Bluetooth if you use the thermometer.
4. Delete the zip from the laptop and from the phone's Downloads: it holds the device key.

Run the `run_iphone.py` inside the folder. A copy opened on its own stops with a message
saying so: it needs the `coldchain` folder and `agent.json` next to it.

**Updating the code on the phone.** After changing the agent, rebuild the zip with the same
config and key, with no server call:

```bash
uv run coldchain-provision --platform iphone --device-id iphone-01 --out ../provisioned --repack
```

Replace the `coldchain-iphone` folder on the phone with the new one. The outbox goes with the
old folder, so the backend sees a new `seq_epoch` and handles it like a reflash.

## What you should see

The Pythonista console prints these JSON lines, in order:

- `iface` with `present: true`, then `gps_start` and `motion_start`. On the first run
  `gps_start` says `authorized: false`, because iOS asks for Location after it starts
- `start`, `gps_fix` with the fix's accuracy
- every 30 s, `capture` (with `lat`, `lon`, `pos_acc_m`, `accel_peak_g` and `rat`), then
  `sent` with `status: 200`
- with the thermometer, `ble_scan`, `ble_found`, `ble_connected`, `ble_subscribed` and
  `ble_value` come first

**Dashboard.** The device's card shows:
- the latest peak in g;
- a map link to the last fix, with its accuracy;
- a sparkline of peak g, with the shock threshold as a dashed line.

**Shock test.** Drop the phone onto a bed. Within one reading, a `shock` event appears in the
card's list. Readings taken with no coverage wait in the outbox and go out, oldest first,
when the phone is back on the network; a shock among them is recorded at the time it
happened. (Only a reading that arrives out of order is marked "reported late".)

**Privacy.** Coordinates are rounded to 4 decimals, about 11 m. Before you show the dashboard
from somewhere you'd rather not pinpoint, such as home, set `"decimals": 3` (about 110 m)
under `signals` in `agent.json`.

If several thermometers are in range, copy the uuid from `ble_found` into `agent.json`
under `sensor.peripheral_uuid`.

## Benchmark on the phone

The bundle also carries `bench_iphone.py` and the plan, `bench-plan.json`. The method, the
laptop side and how to publish the results are in [BENCHMARK.md](../BENCHMARK.md). In short:
start the SIM observer on the laptop, plug the phone in, leave Wi-Fi on (Wi-Fi Assist off),
stop `run_iphone.py`, then run `bench_iphone.py` and pick the quick check (about 4 minutes)
or the full run (about 90 minutes). Don't switch apps or lock the screen until it prints
`bench_saved`.

## Tested so far, and still to check

Tested so far:
- **Unit tests** use stand-ins for Pythonista's modules (`device/tests/test_ios.py`) and
  also run under Python 3.10.
- **Live run from the laptop, 2026-12-03.** The bundle's own code ran on the laptop against
  the deployed backend, with stand-ins for `location` and `motion`. The position, the motion
  and a 3.08 g shock event all arrived, and no temperature alert fired.
- **First run on the phone, 2026-12-04.** iPhone 13 Pro on iOS 27.2.1 with Pythonista 3.4.
  The Telnyx eSIM was roaming on Telcel LTE in Mexico (MCC 334, MNC 020), with Wi-Fi still on.
  - The agent bound to `pdp_ip0`. The first reading came back `status: 200`, with a 3.1 s
    round trip on a new TLS connection, 1,154 bytes sent and 5,876 received.
  - The second reading carried a GPS fix (±6.8 m) and a motion peak. The backend counted no
    gaps, duplicates or rejections.
  - So: Pythonista 3.4 runs on iOS 27, and `location` returns the expected keys.
    `IP_BOUND_IF` works in the iOS sandbox with Wi-Fi on. `dataServiceIdentifier` gives the
    data line's RAT (LTE, matching Telnyx's EUTRA), and TLS verifies against the live function.

What went wrong on the first run on the phone:
- Pythonista ran a loose copy of the runner, `run_iphone.py (1)`, outside its folder, and
  stopped with `ModuleNotFoundError: No module named 'coldchain'`. Run the copy inside the
  `coldchain-iphone` folder.
- The first reading had no position, because Location was allowed only after the agent
  started. The next reading had one.
- Switching to another app pauses the agent, because iOS suspends Pythonista in the
  background. The backend marked the phone offline 76 s after its last POST.

Still to check on the phone:

1. The benchmark: whether `getifaddrs()` gives real byte counters for `pdp_ip0` inside the
   iOS sandbox. The quick check answers it: counters that stay at zero mean no interface layer.
2. `motion` catches a short knock: a drop onto a bed should give a peak of 2.5 g or more.
   The agent samples at 50 Hz and keeps the peak.
3. With the thermometer, the LYWSD03MMC notifies over `cb` on stock firmware. The payload
   layout (int16 in 0.01 °C, then humidity %, then battery mV) comes from community tools,
   not Xiaomi.
