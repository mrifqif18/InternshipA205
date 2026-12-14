#!/bin/bash
# Install the setup portal:  sudo ./install.sh
#   1. systemd service  jetson-setup-portal  (AP + web page at every boot)
#   2. captive-portal DNS rule for NetworkManager's access point
#   3. ~/.bashrc: "python3 .../main.py" -> launch_recorder.sh
# Undo everything with:  sudo ./uninstall.sh
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
    echo "Run with sudo: sudo $0" >&2
    exit 1
fi

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_USER="${SUDO_USER:-ronny}"
USER_HOME="$(getent passwd "$RUN_USER" | cut -d: -f6)"
BASHRC="$USER_HOME/.bashrc"
UNIT=/etc/systemd/system/jetson-setup-portal.service
DNS_CONF=/etc/NetworkManager/dnsmasq-shared.d/jetson-setup-portal.conf

chmod 755 "$HERE/portal.py" "$HERE/launch_recorder.sh" "$HERE/install.sh" "$HERE/uninstall.sh"

echo "[1/3] systemd service -> $UNIT"
sed "s|@PORTAL_DIR@|$HERE|g" "$HERE/jetson-setup-portal.service.in" > "$UNIT"
chmod 644 "$UNIT"
systemctl daemon-reload
systemctl enable jetson-setup-portal.service

echo "[2/3] captive DNS -> $DNS_CONF"
install -m 644 "$HERE/dnsmasq-captive.conf" "$DNS_CONF"

echo "[3/3] $BASHRC"
python3 - "$BASHRC" "$HERE/launch_recorder.sh" <<'PY'
import shutil, sys
path, launcher = sys.argv[1], sys.argv[2]
old = "python3 ~/main_ws/src/Moto-Lidar-package/main.py"
new = launcher + "  # setup portal; was: " + old
lines = open(path).read().split("\n")
if any(l.startswith(launcher) for l in lines):
    print("      already uses launch_recorder.sh")
    sys.exit(0)
hits = [i for i, l in enumerate(lines) if l.strip() == old]
if not hits:
    print("      WARNING: line '%s' not found; add this line yourself:\n      %s" % (old, launcher))
    sys.exit(0)
shutil.copy2(path, path + ".bak_setup_portal")
for i in hits:
    lines[i] = new
open(path, "w").write("\n".join(lines))
print("      replaced line %s (backup: %s.bak_setup_portal)" % (", ".join(str(i + 1) for i in hits), path))
PY
[ -e "$BASHRC.bak_setup_portal" ] && chown "$RUN_USER": "$BASHRC.bak_setup_portal"

echo "Done. The access point starts at the next boot (or now: sudo systemctl start jetson-setup-portal)."
