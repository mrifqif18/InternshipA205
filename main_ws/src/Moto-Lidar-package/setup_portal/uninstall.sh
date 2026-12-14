#!/bin/bash
# Remove the setup portal and restore the old autostart:  sudo ./uninstall.sh
set -uo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "Run with sudo: sudo $0" >&2
    exit 1
fi

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_USER="${SUDO_USER:-ronny}"
USER_HOME="$(getent passwd "$RUN_USER" | cut -d: -f6)"
BASHRC="$USER_HOME/.bashrc"

systemctl disable --now jetson-setup-portal.service 2>/dev/null
rm -f /etc/systemd/system/jetson-setup-portal.service
systemctl daemon-reload
rm -f /etc/NetworkManager/dnsmasq-shared.d/jetson-setup-portal.conf
nmcli connection delete id jetson-setup-ap 2>/dev/null

python3 - "$BASHRC" "$HERE/launch_recorder.sh" <<'PY'
import sys
path, launcher = sys.argv[1], sys.argv[2]
old = "python3 ~/main_ws/src/Moto-Lidar-package/main.py"
lines = open(path).read().split("\n")
lines = [old if l.startswith(launcher) else l for l in lines]
open(path, "w").write("\n".join(lines))
print("~/.bashrc autostart restored to: " + old)
PY

echo "Setup portal removed. Saved Wi-Fi networks and ntrip_secrets.py are kept."
