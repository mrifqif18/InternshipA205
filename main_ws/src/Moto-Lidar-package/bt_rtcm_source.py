# -*- coding: utf-8 -*-
"""
RTK corrections from an Android phone over Bluetooth.  Python 2.7 / 3
compatible (gps_publisher.py runs under ROS Melodic's Python 2).

The phone runs "Lefebure NTRIP Client", which downloads RTCM3 from the
caster over its own internet connection and sends it to a Bluetooth
GNSS receiver. The Jetson plays that receiver:

    caster --internet--> phone --Bluetooth SPP--> /dev/rfcomm0
                                                      |
                              this thread  <----------+
                                  |  RTCM3 (serial write)
                                  v
                               ZED-F9P
                                  |  GGA (position)
                                  v
    caster <--internet-- phone <--Bluetooth SPP-- this thread

/dev/rfcomm0 is created by "rfcomm watch" (bluetooth/rtk-bt-spp.service)
while the phone is connected, and disappears when it disconnects.

Same public API as NtripClient (start / stop / update_gga / snapshot),
so gps_publisher.py can use either one.
"""

from __future__ import print_function

import os
import threading
import time

import serial

from ntrip_client import normalize_gga


class BtRtcmSource(object):
    def __init__(
        self,
        device,
        write_func,
        gga_interval=1.0,
        reopen_delay=2.0,
        data_timeout=15.0,
        log_info=print,
        log_warn=print,
    ):
        self.device = device
        self.write_func = write_func
        self.gga_interval = float(gga_interval)
        self.reopen_delay = float(reopen_delay)
        self.data_timeout = float(data_timeout)
        self.log_info = log_info
        self.log_warn = log_warn

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._port = None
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
            name="bt-rtcm",
        )
        self._thread.daemon = True
        self._thread.start()

        self.log_info(
            "Bluetooth RTCM source started: waiting for phone on %s"
            % self.device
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
                "rtcm_source": "bluetooth",
                "rtcm_state": self.state,
                "rtcm_bytes": self.rtcm_bytes,
                "rtcm_age_s": age,
                "bt_connects": self.connects,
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

        # Log only real changes, so a phone that is away for a while
        # does not flood the log.
        if state == self._last_logged:
            return

        self._last_logged = state

        if warn:
            self.log_warn("BT-RTCM: %s" % state)
        else:
            self.log_info("BT-RTCM: %s" % state)

    def _close(self):
        port = self._port
        self._port = None

        if port is not None:
            try:
                port.close()
            except Exception:
                pass

    @staticmethod
    def _in_waiting(port):
        try:
            return port.in_waiting
        except AttributeError:
            # pyserial 2.x
            return port.inWaiting()

    def _run(self):
        while not self._stop.is_set():
            if not os.path.exists(self.device):
                self._set_state(
                    "waiting for phone to connect (%s not present)"
                    % self.device
                )
                self._stop.wait(1.0)
                continue

            try:
                self._session()
            except Exception as exc:
                if not self._stop.is_set():
                    self._set_state(
                        "Bluetooth link closed: %s"
                        % (str(exc) or type(exc).__name__),
                        warn=True,
                    )
            finally:
                self._close()

            self._stop.wait(self.reopen_delay)

        self._set_state("stopped")

    def _session(self):
        # pyserial opens the tty in raw mode (no echo, no line editing),
        # which binary RTCM3 needs. Baudrate is ignored by RFCOMM.
        port = serial.Serial(
            self.device,
            baudrate=115200,
            timeout=0.5,
        )
        self._port = port
        self.connects += 1

        self._set_state(
            "phone connected on %s, waiting for RTCM" % self.device
        )

        last_rx = time.time()
        last_gga_sent = 0.0
        receiving = False

        while not self._stop.is_set():
            if not os.path.exists(self.device):
                raise IOError("phone disconnected")

            now = time.time()

            # Position back to the phone; Lefebure forwards it to the
            # caster (VRS / Nearest mountpoints need it).
            if now - last_gga_sent >= self.gga_interval:
                gga = self._latest_gga()

                if gga:
                    port.write(gga.encode("ascii"))

                last_gga_sent = now

            # Wait up to 0.5 s for the first byte, then take whatever
            # else is already buffered (low latency, no busy loop).
            chunk = port.read(1)

            if chunk:
                waiting = self._in_waiting(port)

                if waiting:
                    chunk += port.read(waiting)

                last_rx = time.time()
                self._forward(chunk)

                if not receiving:
                    receiving = True
                    self._set_state("phone connected, receiving RTCM")

            elif time.time() - last_rx > self.data_timeout:
                receiving = False
                self._set_state(
                    "phone connected but no RTCM for %.0f s "
                    "(Lefebure not connected to caster, or no GPS fix "
                    "yet so no GGA for the VRS mountpoint)"
                    % self.data_timeout,
                    warn=True,
                )

    def _forward(self, data):
        try:
            self.write_func(data)
        except Exception as exc:
            self.write_errors += 1
            now = time.time()

            if now - self._last_write_warn > 10.0:
                self._last_write_warn = now
                self.log_warn(
                    "BT-RTCM: could not write RTCM to F9P serial port "
                    "(%d errors so far): %s" % (self.write_errors, exc)
                )
            return

        with self._lock:
            self.rtcm_bytes += len(data)
            self.last_rtcm_time = time.time()
