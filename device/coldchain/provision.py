"""coldchain-provision: register a device and write its agent config and key file.

Run this on your laptop (it needs the admin token, which never goes on a device):

    bws run -- coldchain-provision --url https://coldchain-ingest-XXXX.telnyxcompute.com \\
        --device-id cc-fridge-01 --sim-card-id <telnyx sim_card_id> --out provisioned/

then copy provisioned/cc-fridge-01/{agent.toml,device.key} to /etc/coldchain/ on the device.
The device key is written to a 0600 file and never printed.

iPhone fallback (docs/iphone.md): add --platform iphone. That writes a Pythonista bundle,
provisioned/<device_id>/coldchain-iphone-<device_id>.zip, with the agent code, agent.json,
the device key and run_iphone.py: AirDrop it to the phone, unzip, open in Pythonista, Run.
It also carries bench_iphone.py and bench-plan.json for the benchmark (BENCHMARK.md).
After a code change, --repack rebuilds the zip with the same config and key.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

TEMPLATE = """# coldchain agent config for {device_id}, written by coldchain-provision.
[device]
device_id = "{device_id}"
kid = "{kid}"
key_file = "/etc/coldchain/device.key"   # 64 hex chars, mode 0600, owned by the coldchain user

[server]
url = "{url}"
mode = "{mode}"            # keepalive | resume | fresh (see BENCHMARK.md for what each costs)
timeout_s = 20
bind_interface = "{iface}"  # only send over this interface (the cellular modem); "" to disable

[sampling]
interval_s = {interval}
batch_max = 50

[sensor]
type = "ds18b20"

[modem]
type = "{modem}"          # mmcli (ModemManager) | at (serial AT port) | none
{modem_extra}
[storage]
path = "/var/lib/coldchain/outbox.sqlite3"
max_rows = 20000
"""


# What runs on the phone: the agent without the simulator, provisioning or benchmark code.
IPHONE_MODULES = (
    "__init__.py",
    "agent.py",
    "httpclient.py",
    "ios.py",
    "modem.py",
    "outbox.py",
    "protocol.py",
    "sensors.py",
)

# The benchmark harness also runs on the phone (BENCHMARK.md); its report and observer don't.
IPHONE_BENCH_MODULES = ("bench/__init__.py", "bench/harness.py")
IPHONE_BENCH_PLAN = Path(__file__).resolve().parents[2] / "bench" / "config" / "bytes-per-reading-iphone.toml"

_RUNNER = '''"""{doc}"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if not os.path.exists(os.path.join(HERE, "coldchain", "__init__.py")):
    raise SystemExit(
        "this copy of {name} is outside its coldchain-iphone folder: "
        "open the {name} that sits inside the coldchain-iphone folder, "
        "next to agent.json and the coldchain folder."
    )
sys.path.insert(0, HERE)
# Pythonista keeps modules loaded between runs: always run the code in this folder.
for _name in [m for m in sys.modules if m == "coldchain" or m.startswith("coldchain.")]:
    del sys.modules[_name]

from coldchain.ios import {func}  # noqa: E402

{func}({args})
'''
IPHONE_RUNNER = _RUNNER.format(
    doc="coldchain on iPhone: open this file in Pythonista and tap Run (docs/iphone.md).",
    name="run_iphone.py",
    func="run",
    args='os.path.join(HERE, "agent.json")',
)
IPHONE_BENCH_RUNNER = _RUNNER.format(
    doc="coldchain benchmark on iPhone: stop run_iphone.py, then open this file and tap Run (BENCHMARK.md).",
    name="bench_iphone.py",
    func="bench",
    args='os.path.join(HERE, "agent.json"), os.path.join(HERE, "bench-plan.json")',
)


def iphone_config(
    device_id: str, kid: str, url: str, mode: str, iface: str, interval: int, thermometer: bool = False
) -> dict:
    """The phone's own GPS and accelerometer are its real signals. With thermometer=True it also
    reads a Xiaomi LYWSD03MMC over Bluetooth; without one its readings carry no temp_c."""
    # peripheral_uuid pins one thermometer when several are in range (ble_found logs it)
    sensor = {"type": "lywsd03mmc", "name": "LYWSD03MMC", "peripheral_uuid": None} if thermometer else {"type": "none"}
    return {
        "device": {"device_id": device_id, "kid": kid, "key_file": "device.key"},
        "server": {"url": url, "mode": mode, "timeout_s": 20, "bind_interface": iface},
        "sampling": {"interval_s": interval, "batch_max": 50},
        "sensor": sensor,
        # decimals: 4 is about 11 m. Lower it to 3 (about 110 m) before showing the dashboard
        # from somewhere you'd rather not pinpoint, such as home.
        "signals": [{"type": "ios_location", "decimals": 4}, {"type": "ios_motion", "rate_hz": 50}],
        "modem": {"type": "ios"},
        "storage": {"path": "outbox.sqlite3", "max_rows": 20000},
    }


def write_iphone_bundle(
    out: Path, device_id: str, config: dict, device_key_hex: str, bench_plan: Path | None = IPHONE_BENCH_PLAN
) -> Path:
    """out/coldchain-iphone/ (the folder Pythonista opens) and out/coldchain-iphone-<id>.zip.
    With a benchmark plan, also bench_iphone.py and the plan as bench-plan.json."""
    folder = out / "coldchain-iphone"
    if folder.exists():
        shutil.rmtree(folder)
    (folder / "coldchain").mkdir(parents=True)
    pkg = Path(__file__).resolve().parent
    for name in IPHONE_MODULES:
        shutil.copy2(pkg / name, folder / "coldchain" / name)
    (folder / "agent.json").write_text(json.dumps(config, indent=2) + "\n")
    (folder / "run_iphone.py").write_text(IPHONE_RUNNER)
    if bench_plan is not None and bench_plan.exists():
        import tomllib  # noqa: PLC0415 (provisioning runs on the laptop: Python 3.11+)

        (folder / "coldchain" / "bench").mkdir()
        for name in IPHONE_BENCH_MODULES:
            shutil.copy2(pkg / name, folder / "coldchain" / name)
        plan = tomllib.loads(bench_plan.read_text())
        (folder / "bench-plan.json").write_text(json.dumps(plan, indent=2) + "\n")
        (folder / "bench_iphone.py").write_text(IPHONE_BENCH_RUNNER)
    fd = os.open(folder / "device.key", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(device_key_hex + "\n")
    zip_path = out / f"coldchain-iphone-{device_id}.zip"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        for p in sorted(folder.rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts:
                z.write(p, p.relative_to(out))
    os.chmod(zip_path, 0o600)  # it carries the device key
    return zip_path


def repack_iphone(out: Path, device_id: str) -> int:
    """Ship new agent code to a phone that is already provisioned: same agent.json and key."""
    folder = out / "coldchain-iphone"
    try:
        config = json.loads((folder / "agent.json").read_text())
        key_hex = (folder / "device.key").read_text().strip()
    except OSError as e:
        raise SystemExit(f"nothing to repack in {folder}: {e}") from e
    zip_path = write_iphone_bundle(out, device_id, config, key_hex)
    print(f"repacked {zip_path} with the current code (same config and key; 0600)")
    print("next: replace the coldchain-iphone folder on the phone with the one in this zip")
    return 0


def call(url: str, method: str, path: str, token: str, body: dict | None = None) -> tuple[int, dict]:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url.rstrip("/") + path, data=data, method=method)
    req.add_header("authorization", f"Bearer {token}")
    req.add_header("content-type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", help="ingest function base URL (not needed with --repack)")
    ap.add_argument("--device-id", required=True)
    ap.add_argument("--sim-card-id", help="Telnyx sim_card_id (UUID) of the SIM in this device")
    ap.add_argument("--label", default=None)
    ap.add_argument("--out", default="provisioned", help="directory to write <device_id>/agent.toml and device.key")
    ap.add_argument("--rotate", action="store_true", help="device already registered: issue a new key")
    ap.add_argument("--mode", default="keepalive", choices=["keepalive", "resume", "fresh"])
    ap.add_argument("--interval", type=int, default=30)
    ap.add_argument("--platform", default="pi", choices=["pi", "iphone"], help="pi (default) or the iPhone fallback")
    ap.add_argument("--iface", default=None, help="cellular interface (default: wwan0 on pi, pdp_ip0 on iphone)")
    ap.add_argument("--thermometer", action="store_true", help="iphone only: also read a LYWSD03MMC over Bluetooth")
    ap.add_argument("--modem", default="mmcli", choices=["mmcli", "at", "none"], help="pi only")
    ap.add_argument("--modem-port", default="/dev/ttyUSB2")
    ap.add_argument(
        "--repack",
        action="store_true",
        help="iphone only: rebuild the bundle with the current code, same config and key, no server call",
    )
    a = ap.parse_args(argv)
    if a.iface is None:
        a.iface = "pdp_ip0" if a.platform == "iphone" else "wwan0"

    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{2,62}", a.device_id):
        raise SystemExit("device id must match ^[a-z0-9][a-z0-9-]{2,62}$")
    if a.repack:
        return repack_iphone(Path(a.out) / a.device_id, a.device_id)
    if not a.url:
        raise SystemExit("--url is required")
    token = os.environ.get("COLDCHAIN_ADMIN_TOKEN")
    if not token:
        raise SystemExit("COLDCHAIN_ADMIN_TOKEN is not set (run under `bws run --`)")

    body = {k: v for k, v in {"sim_card_id": a.sim_card_id, "label": a.label}.items() if v}
    status, res = call(a.url, "PUT", f"/v1/admin/devices/{a.device_id}", token, body)
    if status == 200 and not a.rotate:
        raise SystemExit(f"{a.device_id} is already registered (registry updated). Use --rotate to issue a new key.")
    if status == 200:
        status, res = call(a.url, "POST", f"/v1/admin/devices/{a.device_id}/rotate-key", token)
    if status not in (200, 201) or "credentials" not in res:
        raise SystemExit(f"registration failed: HTTP {status} {res}")
    cred = res["credentials"]

    out = Path(a.out) / a.device_id
    out.mkdir(parents=True, exist_ok=True)
    print(f"registered {a.device_id} (kid {cred['kid']}, sim {res['registry'].get('sim_card_id')})")
    if a.platform == "iphone":
        cfg = iphone_config(a.device_id, cred["kid"], a.url, a.mode, a.iface, a.interval, a.thermometer)
        zip_path = write_iphone_bundle(out, a.device_id, cfg, cred["device_key"])
        print(f"wrote {zip_path} (0600: it holds the device key)")
        print("next: AirDrop the zip to the iPhone, unzip it in Files, open coldchain-iphone/run_iphone.py")
        print("in Pythonista and tap Run. Then delete the zip from the Mac and the phone's Downloads.")
        return 0
    key_path = out / "device.key"
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(cred["device_key"] + "\n")
    modem_extra = f'port = "{a.modem_port}"\n' if a.modem == "at" else ""
    (out / "agent.toml").write_text(
        TEMPLATE.format(
            device_id=a.device_id,
            kid=cred["kid"],
            url=a.url,
            mode=a.mode,
            iface=a.iface,
            interval=a.interval,
            modem=a.modem,
            modem_extra=modem_extra,
        )
    )
    print(f"wrote {out / 'agent.toml'} and {key_path} (0600)")
    print(
        "next: scp both to the device, then: sudo install -o coldchain -m 600 device.key /etc/coldchain/ "
        "&& sudo install -m 644 agent.toml /etc/coldchain/ && sudo systemctl restart coldchain-agent"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
