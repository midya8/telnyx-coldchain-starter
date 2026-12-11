# Hardware

> **Not built.** This is the Raspberry Pi build the kit was written for. Its drivers are
> unit-tested and the agent runs against the simulator, but it was never assembled: the
> device that ran on a Telnyx SIM for this repo is an iPhone ([iphone.md](iphone.md)).

## Parts (reference build)

| Part | Example part number | Why this one |
|---|---|---|
| Raspberry Pi 4 Model B (2 GB or more), or Pi 5 | Raspberry Pi 4 Model B, 2 GB | Linux, Python, SSH: fast to debug. Runs the agent with headroom |
| Power supply | Official Raspberry Pi 15 W USB-C (Pi 4) / 27 W (Pi 5) | The modem draws bursts of current on transmit; weak supplies cause resets |
| microSD card, 16 GB+ | any A1-rated card | Raspberry Pi OS Lite 64-bit (Bookworm) |
| LTE modem HAT | Waveshare **SIM7600G-H 4G HAT (B)** | Global LTE Cat-4 module, nano SIM slot, antennas included, USB to the Pi. SIMCom AT commands (`AT+CPSI?`) are parsed by `coldchain/modem.py` |
| Temperature probe | DS18B20 waterproof probe, e.g. **Adafruit 381** | Real physical signal, goes inside the fridge on a cable; kit includes the 4.7 kΩ resistor |
| Telnyx IoT SIM | Portal > Wireless > SIM Cards (triple-cut) | Data-only, APN `data00.telnyx` |

LTE-M / NB-IoT alternative (closer to a production cold-chain tracker, and lets the
benchmark compare radio technologies): **Waveshare SIM7080G Cat-M/NB-IoT HAT**. Same AT
parser (`+CPSI: LTE CAT-M1,...`).

## Wiring

DS18B20 probe (three wires) to the Pi's 40-pin header. The modem HAT passes the header
through, so wire to the pins on top of the HAT.

```
 DS18B20 red    ── pin 1  (3.3 V) ──┐
                                    4.7 kΩ
 DS18B20 yellow ── pin 7  (GPIO4) ──┘   (data, pulled up to 3.3 V)
 DS18B20 black  ── pin 6  (GND)
```

Enable 1-Wire: `dtoverlay=w1-gpio` in `/boot/firmware/config.txt` (`scripts/install-pi.sh`
does this), reboot, then `ls /sys/bus/w1/devices/` shows `28-xxxxxxxxxxxx`.

Modem: SIM in the HAT's slot (contacts down), both LTE antennas on (MAIN and AUX/DIV),
USB cable from the HAT to the Pi. `lsusb` should list the SIMCom module.

## SIM or eSIM?

A Telnyx eSIM installs only on hardware with an eSIM chip (eUICC) and a way to load a
profile from the activation code. The SIM7600 HAT has a plain SIM slot, so use a physical
Telnyx SIM, or a removable eSIM card loaded with the activation code (for example with
`lpac` and a USB card reader). The activation code works once: load it onto the card you
will demo with. Telnyx's [manual eSIM activation guide](https://support.telnyx.com/en/articles/10067533-manual-esim-activation-guide)
covers modems that do have an eUICC.

A phone with a Telnyx eSIM running a script is accepted as a fallback only. For an iPhone,
see [iphone.md](iphone.md).
