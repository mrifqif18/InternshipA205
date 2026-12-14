# -*- coding: utf-8 -*-
"""
Minimal NTRIP v1 client for the ZED-F9P.  Python 2.7 / 3 compatible
(gps_publisher.py runs under ROS Melodic's Python 2).

Runs as a background thread inside gps_publisher.py, because only that
process may own the F9P serial port:

    caster  --RTCM3-->  this thread  --serial write-->  ZED-F9P
    ZED-F9P --GGA---->  this thread  --------------->   caster

VRS / Nearest mountpoints need the receiver position (GGA), so the client
waits for a valid GPS fix before it connects and then re-sends GGA every
NTRIP_GGA_INTERVAL seconds.

The password is never written to any log.
"""

from __future__ import print_function

import base64
import socket
import threading
import time


GGA_QUALITY_NAMES = {
    0: "no fix",
    1: "GPS (autonomous)",
    2: "DGPS",
    4: "RTK FIXED",
    5: "RTK FLOAT",
    6: "dead reckoning",
}


class NtripRejected(Exception):
    """Caster refused login or mountpoint: retry slowly."""


def _nmea_checksum(body):
    value = 0
    for char in body:
        value ^= ord(char)
    return "%02X" % value


def normalize_gga(sentence):
    """
    Return '$GPGGA,...*CS\\r\\n' ready to send to the caster, or None when
    the sentence is not a GGA with a valid position.

    The F9P talks '$GNGGA'; some casters only accept '$GPGGA', so the
    talker ID is rewritten and the checksum recomputed.
    """
    if not sentence:
        return None

    if not isinstance(sentence, type(u"")):
        try:
            sentence = sentence.decode("ascii", "ignore")
        except Exception:
            return None

    text = sentence.strip()

    if not text.startswith("$"):
        return None

    if "*" in text:
        text = text[:text.index("*")]

    fields = text[1:].split(",")

    if len(fields) < 10 or not fields[0].endswith("GGA"):
        return None

    # Latitude / longitude present?
    if not fields[2] or not fields[4]:
        return None

    try:
        quality = int(fields[6] or 0)
    except ValueError:
        return None

    if quality <= 0:
        return None

    fields[0] = "GPGGA"
    body = ",".join(fields)

    return "$%s*%s\r\n" % (body, _nmea_checksum(body))


class NtripClient(object):
    def __init__(
        self,
        host,
        port,
        mountpoint,
        user,
        password,
        write_func,
        gga_interval=10.0,
        reconnect_delay=5.0,
        rejected_retry_delay=60.0,
        data_timeout=15.0,
        log_info=print,
        log_warn=print,
        user_agent="NTRIP JetsonRecorder/1.0",
    ):
        self.host = host
        self.port = int(port)
        self.mountpoint = mountpoint.lstrip("/")
        self.user = user
        self.password = password
        self.write_func = write_func
        self.gga_interval = float(gga_interval)
        self.reconnect_delay = float(reconnect_delay)
        self.rejected_retry_delay = float(rejected_retry_delay)
        self.data_timeout = float(data_timeout)
        self.log_info = log_info
        self.log_warn = log_warn
        self.user_agent = user_agent

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._sock = None
        self._gga = None

        self.state = "idle"
        self._last_logged = None
        self.rtcm_bytes = 0
        self.last_rtcm_time = None
        self.connects = 0
        self.write_errors = 0
        self._last_write_warn = 0.0

    # --------------------------------------------------------
    # Public API (called from the gps_publisher main thread)
    # --------------------------------------------------------

    def start(self):
        if self._thread is not None:
            return

        self._thread = threading.Thread(
            target=self._run,
            name="ntrip",
        )
        self._thread.daemon = True
        self._thread.start()

        self.log_info(
            "NTRIP client started: %s:%d/%s (user %s)"
            % (self.host, self.port, self.mountpoint, self.user)
        )

    def stop(self):
        self._stop.set()
        self._close()

        if self._thread is not None:
            self._thread.join(3.0)
            self._thread = None

    def update_gga(self, sentence):
        gga = normalize_gga(sentence)

        if gga is not None:
            with self._lock:
                self._gga = gga

    def snapshot(self):
        with self._lock:
            age = None

            if self.last_rtcm_time is not None:
                age = round(time.time() - self.last_rtcm_time, 1)

            return {
                "ntrip_state": self.state,
                "ntrip_mountpoint": self.mountpoint,
                "ntrip_rtcm_bytes": self.rtcm_bytes,
                "ntrip_rtcm_age_s": age,
            }

    # --------------------------------------------------------
    # Internals
    # --------------------------------------------------------

    def _latest_gga(self):
        with self._lock:
            return self._gga

    def _set_state(self, state, warn=False):
        with self._lock:
            self.state = state

        # Log only real changes, so a missing internet connection
        # does not flood the log every few seconds.
        if state == self._last_logged:
            return

        self._last_logged = state

        if warn:
            self.log_warn("NTRIP: %s" % state)
        else:
            self.log_info("NTRIP: %s" % state)

    def _close(self):
        sock = self._sock
        self._sock = None

        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass

    def _run(self):
        while not self._stop.is_set():
            gga = self._latest_gga()

            if gga is None:
                self._set_state("waiting for GPS fix before connecting")
                self._stop.wait(1.0)
                continue

            delay = self.reconnect_delay

            try:
                self._session(gga)
            except NtripRejected as exc:
                self._set_state("REJECTED: %s" % exc, warn=True)
                delay = self.rejected_retry_delay
            except Exception as exc:
                if not self._stop.is_set():
                    self._set_state(
                        "connection error: %s"
                        % (str(exc) or type(exc).__name__),
                        warn=True,
                    )
            finally:
                self._close()

            self._stop.wait(delay)

        self._set_state("stopped")

    def _session(self, gga):
        with self._lock:
            self.state = "connecting"

        sock = socket.create_connection(
            (self.host, self.port),
            timeout=10.0,
        )
        self._sock = sock

        credentials = "%s:%s" % (self.user, self.password)
        auth = base64.b64encode(
            credentials.encode("utf-8")
        ).decode("ascii")

        request = (
            "GET /%s HTTP/1.0\r\n"
            "User-Agent: %s\r\n"
            "Accept: */*\r\n"
            "Authorization: Basic %s\r\n"
            "Connection: close\r\n"
            "\r\n"
        ) % (self.mountpoint, self.user_agent, auth)

        sock.sendall(request.encode("ascii"))

        leftover = self._read_response_header(sock)

        sock.sendall(gga.encode("ascii"))
        last_gga_sent = time.time()

        self.connects += 1
        self._set_state("connected to %s, receiving RTCM" % self.mountpoint)

        last_rx = time.time()

        if leftover:
            self._forward(leftover)

        sock.settimeout(1.0)

        while not self._stop.is_set():
            now = time.time()

            if now - last_gga_sent >= self.gga_interval:
                latest = self._latest_gga()

                if latest:
                    sock.sendall(latest.encode("ascii"))

                last_gga_sent = now

            try:
                chunk = sock.recv(4096)
            except socket.timeout:
                chunk = None

            if chunk is not None and len(chunk) == 0:
                raise IOError("caster closed the connection")

            if chunk:
                last_rx = time.time()
                self._forward(chunk)

            elif time.time() - last_rx > self.data_timeout:
                raise IOError(
                    "no RTCM data for %.0f s" % self.data_timeout
                )

    def _read_response_header(self, sock):
        """Check the caster reply; return any RTCM bytes after it."""
        buf = b""
        deadline = time.time() + 10.0

        while b"\r\n" not in buf:
            if time.time() > deadline:
                raise IOError("no reply from caster")

            chunk = sock.recv(1024)

            if not chunk:
                raise IOError("caster closed connection during login")

            buf += chunk

        line, rest = buf.split(b"\r\n", 1)
        status = line.decode("ascii", "replace").strip()

        # NTRIP v1 success.
        if status.startswith("ICY 200"):
            return rest

        # NTRIP v2 / HTTP success: skip the remaining header lines.
        if status.startswith("HTTP/") and " 200" in status:
            while b"\r\n\r\n" not in buf:
                if time.time() > deadline:
                    raise IOError("incomplete reply header from caster")

                chunk = sock.recv(1024)

                if not chunk:
                    raise IOError("caster closed connection during login")

                buf += chunk

            return buf.split(b"\r\n\r\n", 1)[1]

        if " 401" in status or "Unauthorized" in status:
            raise NtripRejected(
                "login refused (401), check NTRIP_USER / NTRIP_PASSWORD "
                "and that the account is active"
            )

        if status.startswith("SOURCETABLE"):
            raise NtripRejected(
                "mountpoint '%s' not on caster (got source table), "
                "check NTRIP_MOUNTPOINT" % self.mountpoint
            )

        raise IOError("unexpected caster reply: %r" % status[:80])

    def _forward(self, data):
        try:
            self.write_func(data)
        except Exception as exc:
            self.write_errors += 1
            now = time.time()

            if now - self._last_write_warn > 10.0:
                self._last_write_warn = now
                self.log_warn(
                    "NTRIP: could not write RTCM to F9P serial port "
                    "(%d errors so far): %s" % (self.write_errors, exc)
                )
            return

        with self._lock:
            self.rtcm_bytes += len(data)
            self.last_rtcm_time = time.time()

