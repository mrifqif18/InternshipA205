#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Pure serial/NMEA ZED-F9P reader. No ROS dependency."""
from __future__ import print_function

import calendar
import glob
import sys
import time
from datetime import datetime

import serial


class ZEDF9PReader(object):
    def __init__(self, port="auto", baudrate=38400, timeout=1.0,
                 reconnect_delay=2.0, debug=False):
        self.requested_port = port
        self.baudrate = int(baudrate)
        self.timeout = float(timeout)
        self.reconnect_delay = float(reconnect_delay)
        self.debug = bool(debug)
        self.ser = None
        self.connected_port = None
        self.latest = {
            "pc_rx_time": None,
            "gps_epoch_utc": None,
            "gps_datetime_utc": None,
            "latitude": None,
            "longitude": None,
            "altitude_m": None,
            "speed_mps": None,
            "course_deg": None,
            "fix_quality": 0,
            "satellites": 0,
            "hdop": None,
            "rmc_valid": False,
            "raw_sentence": None,
            "message_type": None,
            "port": None,
        }

    def candidate_ports(self):
        if self.requested_port != "auto":
            return [self.requested_port]
        ports = []
        for pattern in ("/dev/ttyACM*"):
            ports.extend(sorted(glob.glob(pattern)))
        return ports

    def connect(self):
        if self.ser is not None:
            return True
        for port in self.candidate_ports():
            try:
                self.ser = serial.Serial(port=port, baudrate=self.baudrate,
                                         timeout=self.timeout)
                try:
                    self.ser.reset_input_buffer()
                except Exception:
                    pass
                self.connected_port = port
                self.latest["port"] = port
                print("[F9P] Connected: {} @ {}".format(port, self.baudrate))
                return True
            except Exception as exc:
                if self.debug:
                    print("[F9P] Cannot open {}: {}".format(port, exc))
        self.ser = None
        self.connected_port = None
        return False

    def close(self):
        if self.ser is not None:
            try:
                self.ser.close()
            except Exception:
                pass
        self.ser = None
        self.connected_port = None

    @staticmethod
    def checksum_ok(sentence):
        if not sentence or not sentence.startswith("$"):
            return False
        if "*" not in sentence:
            return True
        try:
            payload, supplied = sentence[1:].split("*", 1)
            expected = int(supplied[:2], 16)
        except Exception:
            return False
        value = 0
        for char in payload:
            value ^= ord(char)
        return value == expected

    @staticmethod
    def safe_float(value):
        try:
            return float(value)
        except Exception:
            return None

    @staticmethod
    def safe_int(value):
        try:
            return int(value)
        except Exception:
            return 0

    @staticmethod
    def parse_coordinate(value, hemisphere):
        if not value:
            return None
        raw = float(value)
        degrees = int(raw / 100.0)
        minutes = raw - degrees * 100.0
        decimal = degrees + minutes / 60.0
        if hemisphere in ("S", "W"):
            decimal = -decimal
        return decimal

    @staticmethod
    def parse_rmc_datetime(time_field, date_field):
        if not time_field or not date_field:
            return None, None
        try:
            hour = int(time_field[0:2])
            minute = int(time_field[2:4])
            second_float = float(time_field[4:])
            second = int(second_float)
            microsecond = int(round((second_float - second) * 1000000.0))
            if microsecond >= 1000000:
                second += 1
                microsecond -= 1000000
            day = int(date_field[0:2])
            month = int(date_field[2:4])
            year = 2000 + int(date_field[4:6])
            dt = datetime(year, month, day, hour, minute, second, microsecond)
            epoch = calendar.timegm(dt.utctimetuple()) + microsecond / 1000000.0
            return dt, epoch
        except Exception:
            return None, None

    def parse_sentence(self, sentence):
        if not self.checksum_ok(sentence):
            return None
        fields = sentence.split("*", 1)[0].split(",")
        if not fields:
            return None
        msg_type = fields[0][-3:]
        update = {
            "pc_rx_time": time.time(),
            "raw_sentence": sentence,
            "message_type": msg_type,
            "port": self.connected_port,
        }

        if msg_type == "RMC" and len(fields) >= 10:
            try:
                update["latitude"] = self.parse_coordinate(fields[3], fields[4])
                update["longitude"] = self.parse_coordinate(fields[5], fields[6])
            except Exception:
                pass
            speed_knots = self.safe_float(fields[7])
            course_deg = self.safe_float(fields[8])
            if speed_knots is not None:
                update["speed_mps"] = speed_knots * 0.514444
            if course_deg is not None:
                update["course_deg"] = course_deg
            update["rmc_valid"] = (fields[2] == "A")
            dt, epoch = self.parse_rmc_datetime(fields[1], fields[9])
            if dt is not None:
                update["gps_datetime_utc"] = dt
                update["gps_epoch_utc"] = epoch

        elif msg_type == "GGA" and len(fields) >= 10:
            try:
                update["latitude"] = self.parse_coordinate(fields[2], fields[3])
                update["longitude"] = self.parse_coordinate(fields[4], fields[5])
            except Exception:
                pass
            update["fix_quality"] = self.safe_int(fields[6])
            update["satellites"] = self.safe_int(fields[7])
            update["hdop"] = self.safe_float(fields[8])
            update["altitude_m"] = self.safe_float(fields[9])

        for key, value in update.items():
            if value is not None:
                self.latest[key] = value
        return dict(self.latest)

    def read_once(self):
        if self.ser is None and not self.connect():
            time.sleep(self.reconnect_delay)
            return None
        try:
            raw = self.ser.readline()
            if not raw:
                return None
            if not isinstance(raw, str):
                raw = raw.decode("ascii", errors="ignore")
            sentence = raw.strip()
            if not sentence:
                return None
            if self.debug:
                print("[F9P RAW] {}".format(sentence))
            return self.parse_sentence(sentence)
        except Exception as exc:
            print("[F9P] Serial/read error: {}".format(exc))
            self.close()
            time.sleep(self.reconnect_delay)
            return None


def debug_main():
    port = sys.argv[1] if len(sys.argv) > 1 else "auto"
    gps = ZEDF9PReader(port=port, baudrate=38400)
    print("ZED-F9P serial debug - Ctrl+C to exit")
    try:
        while True:
            data = gps.read_once()
            if not data or data.get("message_type") not in ("RMC", "GGA"):
                continue
            dt = data.get("gps_datetime_utc")
            dt_text = dt.strftime("%Y-%m-%d %H:%M:%S") if dt else "-"
            print("PORT={} TYPE={} FIX={} SAT={} LAT={} LON={} ALT={} GPS_UTC={}".format(
                data.get("port") or "-", data.get("message_type") or "-",
                data.get("fix_quality", 0), data.get("satellites", 0),
                data.get("latitude"), data.get("longitude"),
                data.get("altitude_m"), dt_text))
    except KeyboardInterrupt:
        pass
    finally:
        gps.close()


if __name__ == "__main__":
    debug_main()
