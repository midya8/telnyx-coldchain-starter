#!/usr/bin/env bash
# Install the coldchain agent on a Raspberry Pi (Raspberry Pi OS Bookworm, 64-bit).
# Run on the Pi from a checkout of this repository:  sudo scripts/install-pi.sh
#
# Does: 1-Wire for the DS18B20 probe, ModemManager for the cellular modem, a coldchain
# system user, a venv in /opt/coldchain, and the systemd unit. It does not touch Wi-Fi:
# turn Wi-Fi off yourself once the cellular connection works (README, step 4).
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 1; }
REPO="$(cd "$(dirname "$0")/.." && pwd)"

echo "== packages"
apt-get update -qq
apt-get install -y -qq python3-venv modemmanager network-manager jq >/dev/null

echo "== 1-Wire on GPIO4 (DS18B20)"
CFG=/boot/firmware/config.txt
[[ -f $CFG ]] || CFG=/boot/config.txt
if ! grep -q '^dtoverlay=w1-gpio' "$CFG"; then
  echo 'dtoverlay=w1-gpio' >> "$CFG"
  echo "added dtoverlay=w1-gpio to $CFG: reboot needed before the probe appears in /sys/bus/w1/devices"
fi

echo "== user, directories, venv"
id coldchain >/dev/null 2>&1 || useradd --system --home /var/lib/coldchain --shell /usr/sbin/nologin coldchain
usermod -aG dialout coldchain
install -d -o root -g coldchain -m 0750 /etc/coldchain
install -d -o coldchain -g coldchain -m 0750 /var/lib/coldchain
python3 -m venv /opt/coldchain/venv
/opt/coldchain/venv/bin/pip install -q "$REPO/device[modem]"

echo "== systemd"
install -m 0644 "$REPO/device/systemd/coldchain-agent.service" /etc/systemd/system/coldchain-agent.service
systemctl daemon-reload
systemctl enable coldchain-agent >/dev/null

cat <<EOF

Installed. Remaining steps (README, "Device setup"):
  1. Put agent.toml and device.key from coldchain-provision in /etc/coldchain/:
       sudo install -o root -g coldchain -m 0640 agent.toml /etc/coldchain/
       sudo install -o coldchain -g coldchain -m 0600 device.key /etc/coldchain/
  2. Create the cellular connection (APN data00.telnyx):
       sudo nmcli connection add type gsm ifname '*' con-name telnyx apn data00.telnyx
  3. Smoke test, then start:
       sudo -u coldchain /opt/coldchain/venv/bin/coldchain-agent --config /etc/coldchain/agent.toml --once
       sudo systemctl start coldchain-agent && journalctl -u coldchain-agent -f
EOF
