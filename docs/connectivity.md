# Connectivity notes: the iPhone on a Telnyx eSIM

What the real device and the Telnyx API showed, not what a datasheet says. The device is an
iPhone running the agent under Pythonista ([iphone.md](iphone.md)). The Raspberry Pi path in
the README was not built, so its checklist is at the end, unfilled.

## Setup

| Item | Value |
|---|---|
| Device | iPhone 13 Pro, iOS 27.2.1, unlocked (Carrier Lock: "No SIM restrictions"). Pythonista 3.4 (Python 3.10) |
| Modem | Built in. Apple doesn't publish it; teardowns report a Qualcomm Snapdragon X60 |
| SIM | Telnyx eSIM, ICCID ending 8987, `sim_card_id` 66aa14c9-d8d0-4c55-b56b-5f08b2223199. Second line next to the phone's own SIM (dual SIM, one data line at a time) |
| SIM card group | Default group, data limit lowered from 200 MB to 50 MB |
| APN | Set by the eSIM profile. Telnyx's connectivity log shows the data sessions on `dc2-telnyx-internet-01.mnc210.mcc311.gprs`, plus sessions on an over-the-air management APN, `fr5-telnyx-ota-01.mnc210.mcc311.gprs`. The home network is MCC 311, MNC 210 |
| Network attach | Roaming in Mexico on Telcel (MCC 334, MNC 020), RAT E-UTRA (LTE). First attach 2026-12-04 18:17 UTC |
| Signal | Not readable: iOS has no public API for RSRP, RSRQ or SINR, so `rsrp_dbm` is null. Field Test Mode (`*3001#12345#` in the Phone app) shows them by hand |
| Interface | `pdp_ip0`, the cellular data interface |
| How the data path is pinned | The agent binds its socket to `pdp_ip0` with `IP_BOUND_IF`. That works inside the iOS sandbox even with Wi-Fi on, so only the agent's traffic uses the Telnyx line. For the demo, Wi-Fi and the phone's own line are turned off as well |

## Provisioning and activation, as done

1. **Account level.** A Trial account can use Edge Compute but not buy SIMs: the purchase
   failed with error 10038, "This feature is not permitted at this account level". Telnyx
   raised the level on request (2026-12-03).
2. **Buy the eSIM** with the API, not the portal:
   `scripts/telnyx-sim.sh esim-buy` (`POST /v2/actions/purchase/esims` with `{"amount": 1}`).
   It came back `registering`, then `enabled`, with `esim_installation_status: released`.
   The account was charged $2.51. The published prices are $0.70 for the eSIM and $2 a month
   while enabled, so the rest is most likely the prorated monthly fee.
3. **Cap the data:** `PATCH /v2/sim_card_groups/{id}` with
   `{"data_limit": {"amount": "50", "unit": "MB"}}`. Mexico is data zone 2, about $0.20/MB.
4. **Get the activation code** with the API:
   `scripts/telnyx-sim.sh esim-code <sim_card_id>` (`GET /v2/sim_cards/{id}/activation_code`).
   It returns `LPA:1$smdpplus.net$<24-character matching ID>`. It works once.
5. **Install it:** make a QR code on the laptop (`uvx segno --scale 10 -o esim.png 'LPA:1$…'`),
   scan it with the iPhone Camera, tap "Cellular Plan". Telnyx then showed
   `esim_installation_status: installed`.
6. **Phone settings,** on the new line: Data Roaming on, Low Data Mode on. Cellular Data set
   to the Telnyx line, Allow Cellular Data Switching off, Data Roaming off on the phone's own
   line.
7. **Register the device and copy the bundle:**
   `coldchain-provision --platform iphone --device-id iphone-01 --sim-card-id <id>`, then the
   zip to the phone (AirDrop, or a private Google Drive file when the laptop wasn't nearby).

## Evidence

The first readings, from Pythonista's console (2026-12-04, Wi-Fi on):

```
{"event":"iface","name":"pdp_ip0","present":true}
{"event":"gps_start","authorized":false}
{"event":"motion_start","rate_hz":50}
{"event":"start","device_id":"iphone-01","kid":"1.1","interval_s":30.0,"mode":"keepalive",...}
{"event":"capture","seq":0,"accel_peak_g":0.0,"rsrp_dbm":null,"rat":"LTE","queue":1}
{"event":"sent","seqs":[0,0],"n":1,"status":200,"rtt_ms":3065,"tx":1154,"rx":5876,"new_conn":true,
 "resumed":false,"result":{"accepted":1,"late":0,"duplicate":0,"stale":0,"rejected":0},"alert":"ok","queue":0}
```

The backend's view a minute later (`GET /v1/devices/iphone-01`): two readings accepted, the
second with a GPS fix (±6.8 m) and a 0.23 g motion peak, no gaps, duplicates or rejections,
and the SIM's live data session from the Wireless API.

The network side (`scripts/telnyx-sim.sh sessions <sim_card_id>`, the Wireless API's
connectivity log):

| start (UTC) | RAT | network | APN |
|---|---|---|---|
| 2026-12-04 18:17:24 | EUTRA | 334-020 | dc2-telnyx-internet-01 |
| 2026-12-04 18:18:29 | EUTRA | 334-020 | fr5-telnyx-ota-01 |
| ... 12 sessions created in 10 minutes, alternating between the two ... | | | |
| 2026-12-04 18:26:48 | EUTRA | 334-020 | fr5-telnyx-ota-01 |

## What didn't work the first time

| What | Symptom | Signal that found it | Fix |
|---|---|---|---|
| Account level | eSIM purchase refused | API error 10038, "not permitted at this account level" | Asked Telnyx to raise the level |
| Portal navigation | No "Wireless" menu to find the eSIM's QR code | Couldn't find it in the portal | Activation code from the API, QR code made locally (`esim-code`) |
| No coverage indoors | No bars on the Telnyx line; manual network selection listed no networks | Telnyx's connectivity log had **zero** entries, so the phone never reached a network; the phone's own SIM had no service either | Not the eSIM: moved to coverage, and it attached to Telcel within minutes |
| Loose copy of the runner | `ModuleNotFoundError: No module named 'coldchain'` | The editor tab said `run_iphone.py (1)`: a copy imported on its own, outside its folder | Run the copy inside `coldchain-iphone`. The runner now says so instead of a bare import error |
| Location permission | First reading had no position | `gps_start` logged `authorized: false`: iOS asks after the agent starts | None needed: the next reading had a fix |
| App in the background | Readings stopped | No POST for 76 s: the backend marked the phone offline | iOS suspends Pythonista when it isn't on screen. Keep it in front, screen on, plugged in |

Open question: right after the first attach, the connectivity log shows 12 data sessions
created in 10 minutes, alternating between the internet APN and the over-the-air
management APN. It looks like the eSIM profile being updated over the air after its first
attach, but that is a guess, not something Telnyx's logs say.

## Not built: Raspberry Pi checklist

For anyone building the Pi path (README), capture the same evidence:

```bash
lsusb                                    # modem enumerated
mmcli -L && mmcli -m any                 # state, access tech, signal, operator
mmcli -m any --signal-setup=10 && mmcli -m any --signal-get
nmcli connection show telnyx && ip -br addr
sudo -u coldchain /opt/coldchain/venv/bin/coldchain-agent --config /etc/coldchain/agent.toml --once
scripts/telnyx-sim.sh status <sim_card_id>     # (laptop) status, session, usage
scripts/telnyx-sim.sh sessions <sim_card_id>   # (laptop) RAT, network and APN from the network side
```

Things to verify there: ModemManager may need a polkit rule before the `coldchain` service
user can read signal metrics; `AT+CPSI?` units (tenths vs whole dB) for the firmware; and
which interface name the data connection gets, so `bind_interface` and the benchmark's
`iface` match.
