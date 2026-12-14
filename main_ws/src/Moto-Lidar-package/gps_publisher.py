#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Direct ZED-F9P serial acquisition + ROS publisher  (+ NTRIP RTK).

Publishes:
    /gps/fix       sensor_msgs/NavSatFix
    /gps/time_ref  sensor_msgs/TimeReference
    /gps/nmea_raw  std_msgs/String

Also writes:
    /tmp/zed_f9p_status.json

The status file lets the Python 3 controller check GPS readiness without
opening the same serial port a second time.

NTRIP (config.NTRIP_ENABLED): a background thread downloads RTCM3
corrections from the caster and writes them to the SAME serial port the
reader uses (only one process can own the port). The latest GGA is sent
back to the caster, which VRS / Nearest mountpoints need.
"""

from __future__ import print_function

import json
import os
import sys
import time

import rospy
from sensor_msgs.msg import NavSatFix
from sensor_msgs.msg import NavSatStatus
from sensor_msgs.msg import TimeReference
from std_msgs.msg import String

THIS_DIR = os.path.dirname(
    os.path.abspath(__file__)
)

if THIS_DIR not in sys.path:
    sys.path.insert(0, THIS_DIR)

import config
from gps_reader import ZEDF9PReader
from ntrip_client import GGA_QUALITY_NAMES
from ntrip_client import NtripClient
from bt_rtcm_source import BtRtcmSource


def cfg(name, default):
    return getattr(config, name, default)


def finite_or_nan(value):
    if value is None:
        return float("nan")

    try:
        return float(value)
    except Exception:
        return float("nan")


def write_status(status):
    """
    Atomic status-file update so main.py never reads half-written JSON.
    """
    path = config.GPS_STATUS_FILE
    temp = path + ".tmp"

    try:
        with open(temp, "w") as handle:
            json.dump(
                status,
                handle,
                sort_keys=True,
            )

        os.rename(temp, path)

    except Exception as exc:
        rospy.logwarn_throttle(
            5.0,
            "Could not write GPS status file: %s",
            exc,
        )


# ============================================================
# Serial write access for RTCM
# ============================================================

# Attribute names ZEDF9PReader may use for its pyserial object.
SERIAL_ATTR_NAMES = (
    "serial",
    "ser",
    "_serial",
    "_ser",
    "serial_port",
    "_serial_port",
    "port_handle",
    "_port_handle",
    "handle",
    "_handle",
    "conn",
    "_conn",
    "device",
    "_device",
)


def make_serial_writer(reader):
    """
    Return write(data) that sends bytes to the F9P through the reader's
    own (already open) serial port. Looked up on every call because the
    reader re-opens the port after a disconnect.
    """

    def write(data):
        method = getattr(reader, "write", None)

        if callable(method):
            method(data)
            return

        for name in SERIAL_ATTR_NAMES:
            handle = getattr(reader, name, None)

            if (
                handle is not None
                and hasattr(handle, "write")
                and hasattr(handle, "read")
            ):
                handle.write(data)
                return

        raise IOError(
            "serial port not open, or ZEDF9PReader keeps it under an "
            "unknown name (attributes: %s)"
            % ", ".join(sorted(vars(reader).keys()))
        )

    return write


def start_ntrip(reader):
    if not cfg("NTRIP_ENABLED", False):
        rospy.loginfo("NTRIP disabled (config.NTRIP_ENABLED).")
        return None

    client = NtripClient(
        host=config.NTRIP_HOST,
        port=config.NTRIP_PORT,
        mountpoint=config.NTRIP_MOUNTPOINT,
        user=config.NTRIP_USER,
        password=config.NTRIP_PASSWORD,
        write_func=make_serial_writer(reader),
        gga_interval=cfg("NTRIP_GGA_INTERVAL", 10.0),
        reconnect_delay=cfg("NTRIP_RECONNECT_DELAY", 5.0),
        rejected_retry_delay=cfg("NTRIP_REJECTED_RETRY_DELAY", 60.0),
        data_timeout=cfg("NTRIP_DATA_TIMEOUT", 15.0),
        log_info=rospy.loginfo,
        log_warn=rospy.logwarn,
    )
    client.start()
    return client


def start_corrections(reader):
    """
    Start the RTK correction source selected by config.RTCM_SOURCE:
      "bluetooth" - phone (Lefebure NTRIP Client) over /dev/rfcomm0
      "ntrip"     - Jetson connects to the caster itself
      "off"       - no RTK
    Without RTCM_SOURCE in config.py the old NTRIP_ENABLED switch is used.
    """
    source = cfg(
        "RTCM_SOURCE",
        "ntrip" if cfg("NTRIP_ENABLED", False) else "off",
    )

    if source == "bluetooth":
        client = BtRtcmSource(
            device=cfg("BT_RFCOMM_DEVICE", "/dev/rfcomm0"),
            write_func=make_serial_writer(reader),
            gga_interval=cfg("BT_GGA_INTERVAL", 1.0),
            reopen_delay=cfg("BT_REOPEN_DELAY", 2.0),
            data_timeout=cfg("BT_DATA_TIMEOUT", 15.0),
            log_info=rospy.loginfo,
            log_warn=rospy.logwarn,
        )
        client.start()
        return client

    if source == "ntrip":
        return start_ntrip(reader)

    rospy.loginfo(
        "RTK corrections disabled (RTCM_SOURCE=%s).",
        source,
    )
    return None


def navsat_status_for(fix_quality):
    if fix_quality in (4, 5):
        # RTK fixed / float (ground-based augmentation).
        return NavSatStatus.STATUS_GBAS_FIX

    if fix_quality == 2:
        return NavSatStatus.STATUS_SBAS_FIX

    if fix_quality > 0:
        return NavSatStatus.STATUS_FIX

    return NavSatStatus.STATUS_NO_FIX


def main():
    rospy.init_node(
        "zed_f9p_direct_publisher"
    )

    fix_pub = rospy.Publisher(
        config.GPS_FIX_TOPIC,
        NavSatFix,
        queue_size=20,
    )

    time_pub = rospy.Publisher(
        config.GPS_TIME_TOPIC,
        TimeReference,
        queue_size=20,
    )

    raw_pub = rospy.Publisher(
        config.GPS_RAW_TOPIC,
        String,
        queue_size=100,
    )

    reader = ZEDF9PReader(
        port=config.GPS_PORT,
        baudrate=config.GPS_BAUDRATE,
        timeout=config.GPS_SERIAL_TIMEOUT,
        reconnect_delay=(
            config.GPS_RECONNECT_DELAY
        ),
        debug=False,
    )

    status = {
        "port": None,
        "fix_valid": False,
        "fix_quality": 0,
        "fix_type": GGA_QUALITY_NAMES[0],
        "satellites": 0,
        "latitude": None,
        "longitude": None,
        "altitude_m": None,
        "gps_epoch_utc": None,
        "last_fix_pc_time": None,
        "last_time_pc_time": None,
    }

    rospy.loginfo(
        "ZED-F9P publisher: port=%s baud=%s",
        config.GPS_PORT,
        config.GPS_BAUDRATE,
    )

    ntrip = start_corrections(reader)
    last_logged_quality = None

    try:
        while not rospy.is_shutdown():
            data = reader.read_once()

            if not data:
                continue

            status["port"] = data.get(
                "port"
            )

            raw_sentence = data.get(
                "raw_sentence"
            )

            if raw_sentence:
                raw_pub.publish(
                    String(
                        data=raw_sentence
                    )
                )

            msg_type = data.get(
                "message_type"
            )

            # RMC gives full UTC date + time.
            if msg_type == "RMC":
                gps_epoch = data.get(
                    "gps_epoch_utc"
                )

                if gps_epoch is not None:
                    status[
                        "gps_epoch_utc"
                    ] = float(gps_epoch)

                    status[
                        "last_time_pc_time"
                    ] = time.time()

                    time_msg = (
                        TimeReference()
                    )
                    time_msg.header.stamp = (
                        rospy.Time.now()
                    )
                    time_msg.header.frame_id = (
                        config.GPS_FRAME_ID
                    )
                    time_msg.time_ref = (
                        rospy.Time.from_sec(
                            float(gps_epoch)
                        )
                    )
                    time_msg.source = (
                        "ZED-F9P NMEA RMC UTC"
                    )

                    time_pub.publish(
                        time_msg
                    )

            # GGA gives fix quality, satellites and altitude.
            elif msg_type == "GGA":
                fix_quality = int(
                    data.get(
                        "fix_quality",
                        0,
                    )
                    or 0
                )

                # Position for the NTRIP caster (VRS / Nearest).
                if ntrip is not None and raw_sentence:
                    ntrip.update_gga(raw_sentence)

                if fix_quality != last_logged_quality:
                    rospy.loginfo(
                        "GNSS fix type: %s (GGA quality %d)",
                        GGA_QUALITY_NAMES.get(
                            fix_quality,
                            "unknown",
                        ),
                        fix_quality,
                    )
                    last_logged_quality = fix_quality

                status[
                    "fix_quality"
                ] = fix_quality
                status[
                    "fix_type"
                ] = GGA_QUALITY_NAMES.get(
                    fix_quality,
                    "unknown",
                )
                status[
                    "fix_valid"
                ] = fix_quality > 0
                status[
                    "satellites"
                ] = int(
                    data.get(
                        "satellites",
                        0,
                    )
                    or 0
                )
                status[
                    "latitude"
                ] = data.get(
                    "latitude"
                )
                status[
                    "longitude"
                ] = data.get(
                    "longitude"
                )
                status[
                    "altitude_m"
                ] = data.get(
                    "altitude_m"
                )
                status[
                    "last_fix_pc_time"
                ] = time.time()

                fix_msg = NavSatFix()
                fix_msg.header.stamp = (
                    rospy.Time.now()
                )
                fix_msg.header.frame_id = (
                    config.GPS_FRAME_ID
                )

                fix_msg.status.status = (
                    navsat_status_for(
                        fix_quality
                    )
                )

                fix_msg.status.service = (
                    NavSatStatus.SERVICE_GPS
                )

                fix_msg.latitude = (
                    finite_or_nan(
                        data.get("latitude")
                    )
                )
                fix_msg.longitude = (
                    finite_or_nan(
                        data.get("longitude")
                    )
                )
                fix_msg.altitude = (
                    finite_or_nan(
                        data.get("altitude_m")
                    )
                )

                # NMEA GGA provides HDOP, not a true XYZ covariance.
                fix_msg.position_covariance = (
                    [0.0] * 9
                )
                fix_msg.position_covariance_type = (
                    NavSatFix
                    .COVARIANCE_TYPE_UNKNOWN
                )

                fix_pub.publish(
                    fix_msg
                )

            if msg_type in (
                "GGA",
                "RMC",
            ):
                if ntrip is not None:
                    status.update(
                        ntrip.snapshot()
                    )

                write_status(status)

    finally:
        if ntrip is not None:
            ntrip.stop()

        reader.close()

        # Leave a clear unavailable status during clean shutdown.
        status["fix_valid"] = False
        status["last_fix_pc_time"] = None
        status["last_time_pc_time"] = None
        write_status(status)


if __name__ == "__main__":
    main()

