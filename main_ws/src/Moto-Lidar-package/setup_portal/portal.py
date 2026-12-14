#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Jetson setup portal  (Python 3.6+, standard library only)

Runs at boot as jetson-setup-portal.service (root) and:

  1. scans for Wi-Fi networks while wlan0 is still a normal client,
  2. switches wlan0 to ACCESS POINT mode (SSID/password: portal_config.json),
  3. serves a small web page for a phone at http://10.42.0.1
        page 1  NTRIP caster: host/IP, port, mountpoint, user, password
        page 2  Wi-Fi network the Jetson should join
  4. saves the NTRIP settings to ../ntrip_secrets.py (chmod 600, git-ignored),
  5. switches wlan0 back to CLIENT mode and joins the chosen network,
  6. writes /run/jetson-setup/ready; launch_recorder.sh waits for that file
     and then starts main.py (GPS + RTK + recorder).

If joining the network fails, the access point comes back and the page shows
the error. Wi-Fi passwords are stored by NetworkManager (root-only). Nothing in
ROS / catkin is touched.

Test without touching the network:
    python3 portal.py --dry-run --bind 127.0.0.1 --port 8765 \
        --state-dir /tmp/js --secrets-path /tmp/js/ntrip_secrets.py
"""

from __future__ import print_function

import argparse
import ast
import html
import json
import logging
import os
import re
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler
from http.server import HTTPServer
from urllib.parse import parse_qs
from urllib.parse import urlparse

try:
    import pwd
except ImportError:  # Windows: dry-run tests only
    pwd = None


HERE = os.path.dirname(os.path.abspath(__file__))
PACKAGE_DIR = os.path.dirname(HERE)

DEFAULT_CONFIG = {
    "interface": "wlan0",
    "ap_connection": "jetson-setup-ap",
    "ap_ssid": "Jetson-Setup",
    "ap_password": "jetsonsetup",
    "ap_channel": 6,
    "portal_ip": "10.42.0.1",
    "http_port": 80,
    "connect_timeout_seconds": 45,
    # 0 = wait for the phone forever. N > 0 = if nobody opens the page for
    # N seconds, leave AP mode and continue with the saved settings.
    "auto_continue_seconds": 0,
    "run_user": "ronny",
    "state_dir": "/run/jetson-setup",
    "secrets_path": "../ntrip_secrets.py",
    "config_py_path": "../config.py",
}

NTRIP_KEYS = (
    "NTRIP_HOST",
    "NTRIP_PORT",
    "NTRIP_MOUNTPOINT",
    "NTRIP_USER",
    "NTRIP_PASSWORD",
)

MOUNTPOINT_SUGGESTIONS = (
    "vrs-rtcm3",
    "Nearest-rtcm3",
    "max-rtcm3",
    "imax-rtcm3",
)

HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
MOUNT_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
UUID_RE = re.compile(r"\(([0-9a-fA-F-]{36})\)")

log = logging.getLogger("setup-portal")


# ============================================================
# Helpers
# ============================================================

def load_config(path):
    cfg = dict(DEFAULT_CONFIG)

    if os.path.exists(path):
        with open(path) as f:
            cfg.update(json.load(f))

    for key in ("secrets_path", "config_py_path", "state_dir"):
        if not os.path.isabs(cfg[key]):
            cfg[key] = os.path.normpath(os.path.join(HERE, cfg[key]))

    return cfg


def printable_ascii(text):
    return all(32 <= ord(ch) < 127 for ch in text)


def valid_psk(text):
    if len(text) == 64 and re.match(r"^[0-9A-Fa-f]{64}$", text):
        return True
    return 8 <= len(text) <= 63 and printable_ascii(text)


def esc(value):
    return html.escape(str(value), quote=True)


def read_literals(path, names):
    """Top-level NAME = <literal> assignments of a Python file.

    Parsed with ast, never executed.
    """
    found = {}

    try:
        with open(path, "rb") as f:
            tree = ast.parse(f.read().decode("utf-8"), path)
    except (OSError, IOError, SyntaxError, ValueError):
        return found

    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id in names
        ):
            try:
                found[node.targets[0].id] = ast.literal_eval(node.value)
            except ValueError:
                pass

    return found


def atomic_write(path, text, mode, owner=None):
    """Write a file so readers never see a half-written version."""
    folder = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".tmp_")

    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())

        os.chmod(tmp, mode)

        if owner and pwd is not None and os.geteuid() == 0:
            try:
                info = pwd.getpwnam(owner)
                os.chown(tmp, info.pw_uid, info.pw_gid)
            except KeyError:
                log.warning("User %s not found; %s stays root-owned.", owner, path)

        os.replace(tmp, path)
    except Exception:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def split_terse(line):
    """Split one line of `nmcli -t` output (':' separated, '\\' escapes)."""
    fields = []
    current = []
    escaped = False

    for ch in line:
        if escaped:
            current.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == ":":
            fields.append("".join(current))
            current = []
        else:
            current.append(ch)

    fields.append("".join(current))
    return fields


def tcp_reachable(host, port, timeout=4.0):
    try:
        sock = socket.create_connection((host, int(port)), timeout=timeout)
        sock.close()
        return True
    except (OSError, ValueError):
        return False


def friendly_nm_error(text):
    low = (text or "").lower()

    if "secrets were required" in low or "802-1x" in low or "psk" in low:
        return "Wrong Wi-Fi password?"
    if "no network with ssid" in low:
        return "Network not found (out of range or hidden?)."
    if "timeout" in low or "timed out" in low:
        return "Timed out while connecting."
    if not low.strip():
        return "Unknown error."

    return text.strip().splitlines()[-1][:200]


# ============================================================
# NTRIP settings file (../ntrip_secrets.py)
# ============================================================

SECRETS_TEMPLATE = '''# -*- coding: utf-8 -*-
"""NTRIP account for config.py. PRIVATE: git-ignored, never commit.

Written by setup_portal/portal.py on {stamp}.
"""

NTRIP_HOST = {host}
NTRIP_PORT = {port}
NTRIP_MOUNTPOINT = {mountpoint}
NTRIP_USER = {user}
NTRIP_PASSWORD = {password}
'''


def load_ntrip(cfg):
    """Current values: config.py defaults, overridden by ntrip_secrets.py."""
    values = read_literals(cfg["config_py_path"], NTRIP_KEYS)
    values.update(read_literals(cfg["secrets_path"], NTRIP_KEYS))
    return values


def save_ntrip(cfg, ntrip):
    text = SECRETS_TEMPLATE.format(
        stamp=time.strftime("%Y-%m-%d %H:%M:%S"),
        host=repr(ntrip["host"]),
        port=repr(int(ntrip["port"])),
        mountpoint=repr(ntrip["mountpoint"]),
        user=repr(ntrip["user"]),
        password=repr(ntrip["password"]),
    )
    atomic_write(cfg["secrets_path"], text, 0o600, owner=cfg["run_user"])
    log.info(
        "NTRIP settings saved to %s (%s:%s/%s, user %s).",
        cfg["secrets_path"],
        ntrip["host"],
        ntrip["port"],
        ntrip["mountpoint"],
        ntrip["user"],
    )


def validate_ntrip(form, saved):
    errors = []

    host = form.get("host", "").strip()
    port_text = form.get("port", "").strip()
    mountpoint = form.get("mountpoint", "").strip()
    user = form.get("user", "").strip()
    password = form.get("password", "")

    if not HOST_RE.match(host):
        errors.append("Caster address: enter a hostname or IP (e.g. nrtk.big.go.id).")

    port = 0
    try:
        port = int(port_text)
    except ValueError:
        pass
    if not 1 <= port <= 65535:
        errors.append("Port must be a number from 1 to 65535.")

    if not MOUNT_RE.match(mountpoint):
        errors.append("Mountpoint: letters, digits, '.', '_' or '-' only.")

    if not user or len(user) > 128 or ":" in user or not printable_ascii(user):
        errors.append("Username: 1-128 plain characters, no ':'.")

    if not password:
        password = saved.get("NTRIP_PASSWORD", "")
        if not password:
            errors.append("Enter the NTRIP password.")
    elif len(password) > 128 or not printable_ascii(password):
        errors.append("Password: up to 128 plain (ASCII) characters.")

    values = {
        "host": host,
        "port": port or port_text,
        "mountpoint": mountpoint,
        "user": user,
        "password": password,
    }
    return values, errors


# ============================================================
# NetworkManager control (nmcli)
# ============================================================

class Network(object):
    def __init__(self, cfg):
        self.cfg = cfg
        self.iface = cfg["interface"]

    def nmcli(self, args, timeout=60, secrets=()):
        cmd = ["nmcli"] + list(args)
        shown = " ".join("***" if a in secrets and a else a for a in cmd)
        log.info("$ %s", shown)

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
            )
        except OSError as exc:
            return 127, "", str(exc)

        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            out, err = proc.communicate()
            return 124, out, "timed out"

        if proc.returncode:
            log.warning("nmcli exit %s: %s", proc.returncode, (err or out).strip())

        return proc.returncode, out, err

    def wait_ready(self, timeout=90):
        """Wait for NetworkManager and the Wi-Fi dongle to be present."""
        deadline = time.monotonic() + timeout

        while time.monotonic() < deadline:
            rc, out, _ = self.nmcli(["-t", "-f", "DEVICE,TYPE", "device"], timeout=10)
            if rc == 0:
                for line in out.splitlines():
                    fields = split_terse(line)
                    if fields[0] == self.iface and fields[1:2] == ["wifi"]:
                        return True
            time.sleep(3)

        return False

    def scan(self):
        self.nmcli(["device", "wifi", "rescan", "ifname", self.iface], timeout=20)
        time.sleep(5)

        rc, out, _ = self.nmcli(
            [
                "-t",
                "-f",
                "IN-USE,SSID,SIGNAL,SECURITY",
                "device",
                "wifi",
                "list",
                "ifname",
                self.iface,
            ],
            timeout=30,
        )

        networks = {}

        for line in out.splitlines():
            fields = split_terse(line)
            if len(fields) < 4:
                continue

            in_use = fields[0].strip() == "*"
            ssid = fields[1]
            signal = int(fields[2]) if fields[2].isdigit() else 0
            security = fields[3].strip()
            if security == "--":
                security = ""

            if not ssid or ssid == self.cfg["ap_ssid"]:
                continue

            known = networks.get(ssid)
            if known is None or signal > known["signal"]:
                networks[ssid] = {
                    "ssid": ssid,
                    "signal": signal,
                    "security": security,
                    "in_use": in_use or bool(known and known["in_use"]),
                }
            elif in_use:
                known["in_use"] = True

        result = sorted(networks.values(), key=lambda n: -n["signal"])
        log.info("Scan found %d network(s): %s", len(result), ", ".join(n["ssid"] for n in result))
        return result

    def saved_profiles(self):
        """{ssid: [uuid, ...]} for saved Wi-Fi client profiles."""
        profiles = {}
        rc, out, _ = self.nmcli(["-t", "-f", "UUID,TYPE", "connection", "show"], timeout=15)

        for line in out.splitlines():
            fields = split_terse(line)
            if len(fields) < 2 or fields[1] != "802-11-wireless":
                continue

            uuid = fields[0]
            rc, detail, _ = self.nmcli(
                [
                    "-t",
                    "-f",
                    "802-11-wireless.ssid,802-11-wireless.mode",
                    "connection",
                    "show",
                    uuid,
                ],
                timeout=15,
            )

            props = {}
            for row in detail.splitlines():
                key, _, value = row.partition(":")
                props[key] = value.replace("\\:", ":").replace("\\\\", "\\")

            ssid = props.get("802-11-wireless.ssid", "")
            if ssid and props.get("802-11-wireless.mode", "infrastructure") != "ap":
                profiles.setdefault(ssid, []).append(uuid)

        return profiles

    def ensure_ap_profile(self):
        c = self.cfg
        name = c["ap_connection"]

        rc, out, _ = self.nmcli(["-t", "-f", "NAME", "connection", "show"], timeout=15)
        if name in [split_terse(l)[0] for l in out.splitlines()]:
            self.nmcli(["connection", "delete", "id", name], timeout=20)

        rc, _, _ = self.nmcli(
            [
                "connection", "add",
                "type", "wifi",
                "ifname", self.iface,
                "con-name", name,
                "autoconnect", "no",
                "ssid", c["ap_ssid"],
                "802-11-wireless.mode", "ap",
                "802-11-wireless.band", "bg",
                "802-11-wireless.channel", str(c["ap_channel"]),
                "ipv4.method", "shared",
                "ipv4.addresses", c["portal_ip"] + "/24",
                "ipv6.method", "ignore",
                "wifi-sec.key-mgmt", "wpa-psk",
                "wifi-sec.psk", c["ap_password"],
                "wifi-sec.proto", "rsn",
                "wifi-sec.pairwise", "ccmp",
                "wifi-sec.group", "ccmp",
            ],
            timeout=20,
            secrets=(c["ap_password"],),
        )
        return rc == 0

    def ap_up(self):
        rc, _, _ = self.nmcli(
            ["--wait", "30", "connection", "up", "id", self.cfg["ap_connection"]],
            timeout=45,
        )
        return rc == 0

    def ap_down(self):
        self.nmcli(["connection", "down", "id", self.cfg["ap_connection"]], timeout=30)

    def connect(self, ssid, password, hidden, saved_uuids):
        """Join a network. Returns (ok, error_text)."""
        wait = str(self.cfg["connect_timeout_seconds"])
        limit = self.cfg["connect_timeout_seconds"] + 20
        error = ""

        if not password and saved_uuids:
            for uuid in saved_uuids:
                rc, out, err = self.nmcli(
                    ["--wait", wait, "connection", "up", "uuid", uuid, "ifname", self.iface],
                    timeout=limit,
                )
                if rc == 0:
                    return True, ""
                error = err or out
            return False, friendly_nm_error(error)

        args = [
            "connection", "add",
            "type", "wifi",
            "ifname", self.iface,
            "con-name", ssid,
            "autoconnect", "yes",
            "ssid", ssid,
        ]
        if hidden:
            args += ["802-11-wireless.hidden", "yes"]
        if password:
            args += ["wifi-sec.key-mgmt", "wpa-psk", "wifi-sec.psk", password]

        rc, out, err = self.nmcli(args, timeout=20, secrets=(password,))
        match = UUID_RE.search(out)
        if rc or not match:
            return False, friendly_nm_error(err or out)

        new_uuid = match.group(1)
        rc, out, err = self.nmcli(
            ["--wait", wait, "connection", "up", "uuid", new_uuid, "ifname", self.iface],
            timeout=limit,
        )

        if rc == 0:
            # The new profile works: drop older profiles for this SSID.
            for old in saved_uuids:
                self.nmcli(["connection", "delete", "uuid", old], timeout=20)
            return True, ""

        self.nmcli(["connection", "delete", "uuid", new_uuid], timeout=20)
        return False, friendly_nm_error(err or out)

    def status(self):
        """(connected, connection_name, ipv4) of the Wi-Fi interface."""
        rc, out, _ = self.nmcli(
            [
                "-t",
                "-f",
                "GENERAL.STATE,GENERAL.CONNECTION,IP4.ADDRESS",
                "device",
                "show",
                self.iface,
            ],
            timeout=15,
        )

        state, name, ip = "", "", ""
        for line in out.splitlines():
            key, _, value = line.partition(":")
            if key == "GENERAL.STATE":
                state = value
            elif key == "GENERAL.CONNECTION":
                name = value
            elif key.startswith("IP4.ADDRESS") and not ip:
                ip = value.split("/")[0]

        return state.startswith("100"), name, ip


class FakeNetwork(object):
    """--dry-run: simulates NetworkManager, never touches the network."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.joined = ""

    def wait_ready(self, timeout=90):
        return True

    def scan(self):
        return [
            {"ssid": "AdminLabA205", "signal": 78, "security": "WPA1 WPA2", "in_use": True},
            {"ssid": "Phone Hotspot", "signal": 64, "security": "WPA2", "in_use": False},
            {"ssid": "Cafe <Free> Wi-Fi", "signal": 31, "security": "", "in_use": False},
            {"ssid": "Old Router", "signal": 22, "security": "WEP", "in_use": False},
        ]

    def saved_profiles(self):
        return {"AdminLabA205": ["00000000-0000-0000-0000-000000000000"]}

    def ensure_ap_profile(self):
        log.info("[dry-run] would create AP profile %s", self.cfg["ap_ssid"])
        return True

    def ap_up(self):
        log.info("[dry-run] would start access point")
        return True

    def ap_down(self):
        log.info("[dry-run] would stop access point")

    def connect(self, ssid, password, hidden, saved_uuids):
        time.sleep(1)
        if password == "wrongpass":
            return False, friendly_nm_error("Secrets were required, but not provided")
        self.joined = ssid
        return True, ""

    def status(self):
        return True, self.joined, "192.0.2.10"


# ============================================================
# Portal state machine
# ============================================================

class Portal(object):
    def __init__(self, cfg, net, dry_run=False):
        self.cfg = cfg
        self.net = net
        self.dry_run = dry_run
        self.lock = threading.Lock()
        self.done = threading.Event()

        self.networks = []
        self.saved = {}
        self.pending_ntrip = None
        self.phase = "starting"
        self.message = ""
        self.error = ""
        self.last_activity = time.monotonic()

        port = int(cfg["http_port"])
        self.portal_url = "http://%s%s/" % (
            cfg["portal_ip"],
            "" if port == 80 else ":%d" % port,
        )

    # ---------------- state files ----------------

    def prepare_state_dir(self):
        folder = self.cfg["state_dir"]
        if not os.path.isdir(folder):
            os.makedirs(folder)
        os.chmod(folder, 0o755)

        ready = os.path.join(folder, "ready")
        if os.path.exists(ready):
            os.remove(ready)

    def set_phase(self, phase, message):
        self.phase = phase
        self.message = message
        log.info("[%s] %s", phase, message)

        state = {
            "phase": phase,
            "message": message,
            "error": self.error,
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        try:
            atomic_write(
                os.path.join(self.cfg["state_dir"], "state.json"),
                json.dumps(state, indent=2) + "\n",
                0o644,
            )
        except Exception:
            log.exception("Could not write state.json")

    def mark_ready(self, message):
        self.set_phase("ready", message)
        try:
            atomic_write(
                os.path.join(self.cfg["state_dir"], "ready"),
                message + "\n",
                0o644,
            )
        except Exception:
            log.exception("Could not write ready marker")
        self.done.set()

    def touch(self):
        self.last_activity = time.monotonic()

    # ---------------- access point ----------------

    def start_ap(self):
        for attempt in range(1, 4):
            if self.net.ap_up():
                self.touch()
                self.set_phase(
                    "ap",
                    "Waiting for setup: connect your phone to Wi-Fi '%s' "
                    "(password: %s) and open %s"
                    % (self.cfg["ap_ssid"], self.cfg["ap_password"], self.portal_url),
                )
                return True
            log.warning("Access point did not start (attempt %d/3).", attempt)
            time.sleep(5)

        self.rejoin_saved_wifi()
        self.mark_ready(
            "Access point could not start; continuing with saved Wi-Fi and NTRIP settings."
        )
        return False

    def check_auto_continue(self):
        limit = int(self.cfg["auto_continue_seconds"])
        if (
            limit <= 0
            or self.phase != "ap"
            or self.pending_ntrip is not None
            or time.monotonic() - self.last_activity < limit
        ):
            return

        self.set_phase("connecting", "No setup within %d s: using saved settings." % limit)
        connected, name, ip = self.rejoin_saved_wifi()

        if connected:
            self.mark_ready("Auto-continued with saved Wi-Fi '%s' (%s)." % (name, ip))
        else:
            self.mark_ready("Auto-continued; no saved Wi-Fi in range (recorder runs without RTK).")

    def rejoin_saved_wifi(self):
        """Leave AP mode and get back onto a saved network.

        NetworkManager usually reconnects by itself; if it has not within
        20 s, saved networks seen in the startup scan are tried in turn
        (the one in use at startup first).
        """
        self.net.ap_down()

        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            connected, name, ip = self.net.status()
            if connected:
                return connected, name, ip
            time.sleep(2)

        for item in sorted(self.networks, key=lambda n: (not n["in_use"], -n["signal"])):
            uuids = self.saved.get(item["ssid"])
            if not uuids:
                continue
            ok, _ = self.net.connect(item["ssid"], "", False, uuids)
            if ok:
                return self.net.status()

        return False, "", ""

    # ---------------- setup steps ----------------

    def validate_wifi(self, form):
        choice = form.get("ssid", "")
        hidden = choice == "__other__"
        ssid = form.get("ssid_other", "").strip() if hidden else choice
        password = form.get("wifi_password", "")
        errors = []

        network = None
        for item in self.networks:
            if item["ssid"] == ssid:
                network = item
                break

        if network is not None:
            security = network["security"]
        else:
            security = "WPA2" if password else ""

        saved_uuids = self.saved.get(ssid, [])

        if not ssid:
            errors.append("Choose a Wi-Fi network.")
        elif len(ssid.encode("utf-8")) > 32:
            errors.append("Network name is longer than 32 bytes.")
        elif "WEP" in security:
            errors.append("WEP networks are not supported.")
        elif "802.1X" in security:
            errors.append("Enterprise (802.1X) networks are not supported.")
        elif security and "WPA" not in security.replace("WPA3", ""):
            errors.append("This network's security (%s) is not supported." % security)
        elif not security:
            password = ""  # open network
        elif not password and not saved_uuids:
            errors.append("Enter the Wi-Fi password.")
        elif password and not valid_psk(password):
            errors.append("Wi-Fi password must be 8-63 characters.")

        wifi = {
            "ssid": ssid,
            "password": password,
            "hidden": hidden,
            "saved_uuids": saved_uuids,
        }
        return wifi, errors

    def apply_setup(self, ntrip, wifi):
        try:
            save_ntrip(self.cfg, ntrip)
        except Exception as exc:
            log.exception("Saving NTRIP settings failed")
            self.error = "Could not save NTRIP settings: %s" % exc
            self.set_phase("ap", self.message)
            return

        ssid = wifi["ssid"]
        self.error = ""
        self.set_phase("connecting", "Switching to client mode, joining Wi-Fi '%s' ..." % ssid)

        time.sleep(3)  # let the phone receive the "switching" page first
        self.net.ap_down()
        ok, error = self.net.connect(
            ssid,
            wifi["password"],
            wifi["hidden"],
            wifi["saved_uuids"],
        )

        if ok:
            connected, name, ip = self.net.status()
            if self.dry_run:
                caster = "not checked (dry-run)"
            else:
                caster = "reachable" if tcp_reachable(ntrip["host"], ntrip["port"]) else "NOT reachable yet"
            self.mark_ready(
                "Connected to Wi-Fi '%s' (IP %s). NTRIP caster %s:%s %s. "
                "Starting GPS + RTK recorder."
                % (ssid, ip or "pending", ntrip["host"], ntrip["port"], caster)
            )
            return

        self.error = "Could not join '%s': %s Try again." % (ssid, error)
        log.warning(self.error)
        with self.lock:
            self.saved = self.net.saved_profiles()
        self.start_ap()

    # ---------------- main ----------------

    def run(self, bind):
        self.prepare_state_dir()
        self.set_phase("starting", "Starting Wi-Fi setup portal ...")

        if not self.net.wait_ready():
            self.mark_ready("Wi-Fi adapter %s not found; starting recorder without setup." % self.cfg["interface"])
            return 0

        self.networks = self.net.scan()
        self.saved = self.net.saved_profiles()

        server = PortalServer((bind, int(self.cfg["http_port"])), Handler)
        server.app = self
        thread = threading.Thread(target=server.serve_forever, name="http")
        thread.daemon = True
        thread.start()
        log.info("Web page listening on %s:%s", bind, self.cfg["http_port"])

        try:
            if self.net.ensure_ap_profile():
                self.start_ap()
            else:
                self.mark_ready("Could not create the access point profile; continuing with saved settings.")

            while not self.done.wait(1.0):
                self.check_auto_continue()

            time.sleep(1)  # let the last page finish sending
        finally:
            server.shutdown()
            server.server_close()
            if not self.done.is_set():
                log.info("Interrupted: giving %s back to NetworkManager.", self.cfg["interface"])
                self.net.ap_down()

        return 0


# ============================================================
# Web pages
# ============================================================

CSS = """
body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;margin:0;background:#f4f5f7;color:#1d1f23}
main{max-width:420px;margin:0 auto;padding:20px 18px 40px}
h1{font-size:1.3rem;margin:.1em 0 .2em}
.step{color:#6b7280;font-size:.8rem;text-transform:uppercase;letter-spacing:.05em}
p{line-height:1.45}
label{display:block;margin:14px 0 5px;font-weight:600;font-size:.9rem}
input[type=text],input[type=password],input[type=number]{width:100%;box-sizing:border-box;padding:11px;font-size:1rem;border:1px solid #c8ccd2;border-radius:8px;background:#fff}
.show{display:flex;gap:6px;align-items:center;font-weight:400;font-size:.85rem;margin-top:8px}
button{width:100%;margin-top:22px;padding:13px;font-size:1rem;font-weight:600;border:0;border-radius:8px;background:#1f6feb;color:#fff}
.err{background:#fde8e8;color:#9b1c1c;padding:10px 12px;border-radius:8px;margin:12px 0}
.box{background:#fff;border:1px solid #d9dce1;border-radius:8px;padding:10px 12px;font-size:.9rem;margin:10px 0}
.net{display:flex;align-items:center;gap:10px;background:#fff;border:1px solid #d9dce1;border-radius:8px;padding:11px;margin:7px 0;font-weight:400}
.meta{color:#6b7280;font-size:.78rem;margin-left:auto;text-align:right}
.hint{color:#6b7280;font-size:.82rem}
a{color:#1f6feb}
"""


def page(title, body):
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>%s</title><style>%s</style></head><body><main>%s</main></body></html>"
        % (esc(title), CSS, body)
    )


def error_block(errors):
    if not errors:
        return ""
    return "".join("<div class='err'>%s</div>" % esc(e) for e in errors)


def show_password_toggle(field_id):
    return (
        "<label class='show'><input type='checkbox' "
        "onclick=\"document.getElementById('%s').type=this.checked?'text':'password'\">"
        "Show password</label>" % field_id
    )


def page_ntrip(values, saved_password, errors):
    options = "".join("<option value='%s'>" % esc(m) for m in MOUNTPOINT_SUGGESTIONS)
    placeholder = "leave blank to keep saved password" if saved_password else ""

    body = (
        "<div class='step'>Step 1 of 2</div><h1>NTRIP caster</h1>"
        "<p class='hint'>RTK corrections from BIG (InaCORS).</p>"
        + error_block(errors)
        + "<form method='post' action='/ntrip' autocomplete='off'>"
        "<label for='host'>Caster IP or hostname</label>"
        "<input type='text' id='host' name='host' required autocapitalize='off' value='%s'>"
        "<label for='port'>Port</label>"
        "<input type='number' id='port' name='port' required min='1' max='65535' inputmode='numeric' value='%s'>"
        "<label for='mountpoint'>Mountpoint</label>"
        "<input type='text' id='mountpoint' name='mountpoint' list='mounts' required autocapitalize='off' value='%s'>"
        "<datalist id='mounts'>%s</datalist>"
        "<label for='user'>Username</label>"
        "<input type='text' id='user' name='user' required autocapitalize='off' value='%s'>"
        "<label for='pw'>Password</label>"
        "<input type='password' id='pw' name='password' placeholder='%s'>"
        "%s"
        "<button type='submit'>Next: choose Wi-Fi</button></form>"
        % (
            esc(values.get("host", "")),
            esc(values.get("port", "")),
            esc(values.get("mountpoint", "")),
            options,
            esc(values.get("user", "")),
            esc(placeholder),
            show_password_toggle("pw"),
        )
    )
    return page("Jetson setup: NTRIP", body)


def page_wifi(portal, errors, chosen=""):
    ntrip = portal.pending_ntrip
    rows = []
    preselect = chosen

    if not preselect:
        for item in portal.networks:
            if item["in_use"]:
                preselect = item["ssid"]

    for item in portal.networks:
        tags = []
        if item["security"]:
            tags.append("&#128274; " + esc(item["security"]))
        else:
            tags.append("open")
        if item["ssid"] in portal.saved:
            tags.append("saved")
        rows.append(
            "<label class='net'><input type='radio' name='ssid' value='%s'%s>"
            "<span>%s</span><span class='meta'>%d%%<br>%s</span></label>"
            % (
                esc(item["ssid"]),
                " checked" if item["ssid"] == preselect else "",
                esc(item["ssid"]),
                item["signal"],
                " &middot; ".join(tags),
            )
        )

    if not rows:
        rows.append("<p class='hint'>No networks were found at startup.</p>")

    rows.append(
        "<label class='net'><input type='radio' name='ssid' value='__other__'%s>"
        "<span>Other / hidden network:</span></label>"
        "<input type='text' name='ssid_other' placeholder='Network name (SSID)' autocapitalize='off'>"
        % (" checked" if preselect and preselect not in [n["ssid"] for n in portal.networks] else "")
    )

    body = (
        "<div class='step'>Step 2 of 2</div><h1>Wi-Fi for the Jetson</h1>"
        "<div class='box'>NTRIP: <b>%s:%s/%s</b> &middot; user <b>%s</b> "
        "&middot; <a href='/'>edit</a></div>"
        % (
            esc(ntrip["host"]),
            esc(ntrip["port"]),
            esc(ntrip["mountpoint"]),
            esc(ntrip["user"]),
        )
        + error_block(errors)
        + "<form method='post' action='/wifi' autocomplete='off'>"
        + "".join(rows)
        + "<label for='wpw'>Wi-Fi password</label>"
        "<input type='password' id='wpw' name='wifi_password' placeholder='blank for saved or open networks'>"
        + show_password_toggle("wpw")
        + "<p class='hint'>The list is from the scan at startup. A phone hotspot that "
        "was turned on later can be typed in under &ldquo;Other&rdquo;.</p>"
        "<button type='submit'>Finish setup and connect</button></form>"
    )
    return page("Jetson setup: Wi-Fi", body)


def page_switching(portal, ssid):
    body = (
        "<h1>Connecting&hellip;</h1>"
        "<p>The Jetson is leaving setup mode and joining <b>%s</b>. "
        "Your phone will now lose the <b>%s</b> connection; that is expected.</p>"
        "<p>When it is connected, the GPS + RTK recorder starts automatically.</p>"
        "<p class='hint'>If the connection fails, <b>%s</b> comes back within about "
        "a minute. Reconnect to it and open <b>%s</b> to see the error and try again.</p>"
        % (
            esc(ssid),
            esc(portal.cfg["ap_ssid"]),
            esc(portal.cfg["ap_ssid"]),
            esc(portal.portal_url),
        )
    )
    return page("Jetson setup: connecting", body)


def page_busy(portal):
    body = (
        "<h1>Please wait</h1><p>%s</p><p><a href='/'>Reload</a></p>"
        % esc(portal.message)
    )
    return page("Jetson setup", body)


# ============================================================
# HTTP server
# ============================================================

class PortalServer(socketserver.ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class Handler(BaseHTTPRequestHandler):
    server_version = "JetsonSetup/1.0"

    def log_message(self, fmt, *args):
        log.debug("http %s %s", self.client_address[0], fmt % args)

    @property
    def app(self):
        return self.server.app

    # ---------------- responses ----------------

    def send_body(self, status, content_type, body):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def send_html(self, body, status=200):
        self.send_body(status, "text/html; charset=utf-8", body)

    def redirect(self, location, status=303):
        self.send_response(status)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def read_form(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(min(length, 16384)).decode("utf-8", "replace")
        return {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}

    def is_portal_host(self):
        host = (self.headers.get("Host") or "").split(":")[0].strip().lower()
        return host in ("", self.app.cfg["portal_ip"], "localhost", "127.0.0.1")

    # ---------------- routes ----------------

    def do_GET(self):
        app = self.app
        app.touch()
        path = urlparse(self.path).path

        # Captive portal: phones probe http://<some-site>/... on join.
        # Answer every foreign host with a redirect to the setup page so the
        # phone shows "Sign in to network".
        if not self.is_portal_host():
            self.redirect(app.portal_url, status=302)
            return

        if path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return

        if path == "/status":
            state = {
                "phase": app.phase,
                "message": app.message,
                "error": app.error,
                "networks": [n["ssid"] for n in app.networks],
            }
            self.send_body(200, "application/json", json.dumps(state, indent=2))
            return

        if app.phase in ("connecting", "ready"):
            self.send_html(page_busy(app))
            return

        if path == "/":
            values = load_ntrip(app.cfg)
            form_values = {
                "host": values.get("NTRIP_HOST", ""),
                "port": values.get("NTRIP_PORT", ""),
                "mountpoint": values.get("NTRIP_MOUNTPOINT", "vrs-rtcm3"),
                "user": values.get("NTRIP_USER", ""),
            }
            if app.pending_ntrip:
                form_values.update(app.pending_ntrip)
            errors = [app.error] if app.error else []
            self.send_html(page_ntrip(form_values, bool(values.get("NTRIP_PASSWORD")), errors))
            return

        if path == "/wifi":
            if app.pending_ntrip is None:
                self.redirect("/")
                return
            errors = [app.error] if app.error else []
            self.send_html(page_wifi(app, errors))
            return

        self.redirect("/", status=302)

    def do_POST(self):
        app = self.app
        app.touch()
        path = urlparse(self.path).path
        form = self.read_form()

        if app.phase in ("connecting", "ready"):
            self.send_html(page_busy(app))
            return

        if path == "/ntrip":
            saved = load_ntrip(app.cfg)
            if app.pending_ntrip:
                saved["NTRIP_PASSWORD"] = app.pending_ntrip["password"]
            values, errors = validate_ntrip(form, saved)
            if errors:
                self.send_html(page_ntrip(values, bool(saved.get("NTRIP_PASSWORD")), errors), status=400)
                return
            with app.lock:
                app.pending_ntrip = values
                app.error = ""
            self.redirect("/wifi")
            return

        if path == "/wifi":
            if app.pending_ntrip is None:
                self.redirect("/")
                return
            with app.lock:
                wifi, errors = app.validate_wifi(form)
            if errors:
                self.send_html(page_wifi(app, errors, chosen=form.get("ssid", "")), status=400)
                return

            ntrip = dict(app.pending_ntrip)
            app.phase = "connecting"
            self.send_html(page_switching(app, wifi["ssid"]))
            worker = threading.Thread(
                target=app.apply_setup,
                args=(ntrip, wifi),
                name="apply",
            )
            worker.daemon = True
            worker.start()
            return

        self.send_body(404, "text/plain", "not found")


# ============================================================
# Entry point
# ============================================================

def main(argv=None):
    parser = argparse.ArgumentParser(description="Jetson Wi-Fi + NTRIP setup portal")
    parser.add_argument("--config", default=os.path.join(HERE, "portal_config.json"))
    parser.add_argument("--dry-run", action="store_true", help="simulate Wi-Fi; never touch NetworkManager")
    parser.add_argument("--bind", default="0.0.0.0")
    parser.add_argument("--port", type=int, help="override http_port")
    parser.add_argument("--auto-continue", type=int, help="override auto_continue_seconds")
    parser.add_argument("--state-dir", help="override state_dir")
    parser.add_argument("--secrets-path", help="override secrets_path")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        stream=sys.stdout,
    )

    cfg = load_config(args.config)
    if args.port:
        cfg["http_port"] = args.port
    if args.auto_continue is not None:
        cfg["auto_continue_seconds"] = args.auto_continue
    if args.state_dir:
        cfg["state_dir"] = os.path.abspath(args.state_dir)
    if args.secrets_path:
        cfg["secrets_path"] = os.path.abspath(args.secrets_path)

    def on_sigterm(signum, frame):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, on_sigterm)

    net = FakeNetwork(cfg) if args.dry_run else Network(cfg)
    portal = Portal(cfg, net, dry_run=args.dry_run)
    return portal.run(args.bind)


if __name__ == "__main__":
    sys.exit(main())
