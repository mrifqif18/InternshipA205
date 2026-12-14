# -*- coding: utf-8 -*-
"""Central configuration. Python 2.7/3 compatible."""

# ============================================================
# GPIO - physical BOARD numbering
# ============================================================

# Wireless relay dry-contact input.
RELAY_INPUT_PIN = 7

# 3-channel relay inputs that switch the 12 V pilot lamps.
LED_READY_PIN = 40
LED_RECORD_PIN = 16
LED_SAVE_PIN = 22

# Your input circuit:
# 3.3 V -> 1 kOhm -> BOARD 7 -> relay NO -> relay COM -> GND
# Therefore relay ON = GPIO LOW.
RELAY_ON_IS_LOW = True

# Most Arduino/ESP relay modules are LOW-triggered.
# Change to False if your 3-channel output relay is active HIGH.
PILOT_RELAY_ACTIVE_LOW = True

DEBOUNCE_SECONDS = 0.30
POLL_INTERVAL = 0.05


# ============================================================
# ZED-F9P
# ============================================================

# Persistent udev alias created for the F9P.
GPS_PORT = "/dev/ttyGPS"

GPS_BAUDRATE = 38400
GPS_SERIAL_TIMEOUT = 1.0
GPS_RECONNECT_DELAY = 2.0

GPS_FRAME_ID = "gps_link"

GPS_FIX_TOPIC = "/gps/fix"
GPS_TIME_TOPIC = "/gps/time_ref"
GPS_RAW_TOPIC = "/gps/nmea_raw"

# gps_publisher.py writes its current health here.
GPS_STATUS_FILE = "/tmp/zed_f9p_status.json"

# A fix/time older than this is considered unavailable.
GPS_DATA_MAX_AGE_SECONDS = 5.0

# If True, a toggle START command is rejected unless GPS position
# and GPS UTC time are both currently valid.
# False = recording is allowed without GPS fix. The bag is then named
# rosbag_<N>.bag (counter) instead of the GPS-time filename, because
# the Jetson Nano clock (no RTC battery) may be wrong offline.
REQUIRE_GPS_TO_START = False

# GPS UTC -> WIB for rosbag filename.
GPS_FILENAME_TIMEZONE_OFFSET_HOURS = 7

# For the bag FILENAME only: a GNSS UTC time sample up to this old is
# still used (current time = sample + elapsed seconds).
GPS_TIME_NAMING_MAX_AGE_SECONDS = 600.0

# ROS Melodic on Ubuntu 18.04 normally uses Python 2 rospy.
GPS_PYTHON = "/usr/bin/python"

# Retry GPS publisher if it exits.
GPS_RESTART_INTERVAL = 3.0
GPS_STARTUP_DELAY = 1.0


# ============================================================
# ROS / LIVOX
# ============================================================

ROS_SETUP_FILES = [
    "/opt/ros/melodic/setup.bash",
    "~/livox_ws/devel/setup.bash",
    "~/catkin_ws/devel/setup.bash",
]

LIVOX_CMD = "roslaunch livox_ros_driver livox_lidar.launch"

# Keeps your requested recording method.
# Optional: "rosbag record -a --buffsize=1024" gives rosbag 1 GB RAM
# buffer so short disk stalls do not drop LiDAR messages.
ROSBAG_CMD_BASE = "rosbag record -a"

ROS_MASTER_TIMEOUT = 10.0
LIVOX_STARTUP_DELAY = 2.0

ROSBAG_SIGINT_TIMEOUT = 30.0
DRIVER_SIGINT_TIMEOUT = 10.0


# ============================================================
# STORAGE  (V5: record DIRECTLY to USB, local fallback)
# ============================================================

# Fallback only: used when no usable USB is present at START.
# Bags recorded here are copied to USB later in the background.
LOCAL_BAG_DIR = "~/rosbags"

LOG_DIR = "~/jetson_recorder/logs"

# Local fallback START is rejected when local free space is below this.
# Livox Avia needs roughly 20-30 GB per hour of recording.
LOCAL_FREE_SPACE_MARGIN_MB = 2048

# Folder created on the flash drive.
USB_BAG_SUBDIR = "rosbags"

# USB counts as "available" (READY lamp only) only if it has at least
# this much free space. Otherwise READY + WARNING and local fallback.
USB_MIN_FREE_RECORD_MB = 2048

# How often (s) the USB is checked for the idle lamps and, while
# recording, whether the stick is still present / has space.
USB_CHECK_INTERVAL = 1.0

# While recording: below this free space the bag is saved cleanly.
RECORDING_MIN_FREE_MB = 300

# FAT32 sticks cannot hold files > 4 GB: rosbag splits at this size.
# (exFAT / ext4 sticks: one file per recording, no split.)
ROSBAG_FAT32_SPLIT_MB = 3800

# ERROR (WARNING lamp only) is shown this long after a failure.
ERROR_LAMP_HOLD_SECONDS = 5.0

# A fallback bag is copied only if USB free >= bag size + this margin.
USB_FREE_SPACE_MARGIN_MB = 100

# ------------------------------------------------------------
# Background copy of LOCAL fallback bags to USB
# ------------------------------------------------------------

# Re-read the copy from the USB device and compare SHA-256 before
# deleting the local bag. Slower (~2x copy time) but safest.
COPY_VERIFY_SHA256 = True

# True  = delete local bag after a verified copy.
# False = move it to LOCAL_BAG_DIR/copied/ instead (manual cleanup).
DELETE_LOCAL_AFTER_COPY = True

# Copy block size and how often the copier checks for a USB stick.
COPY_CHUNK_MB = 4
COPY_POLL_INTERVAL = 3.0
# ============================================================
# NTRIP  (RTK corrections from BIG InaCORS -> ZED-F9P)
# Account credentials are NOT stored here: they live in
# ntrip_secrets.py (git-ignored, chmod 600). To set up a new machine,
# copy ntrip_secrets.example.py to ntrip_secrets.py and fill it in.
# ============================================================

# False = GPS works exactly as before (no RTK).
NTRIP_ENABLED = True

NTRIP_HOST = "nrtk.big.go.id"
NTRIP_PORT = 2001

# Mountpoints on this caster (all need GGA from the receiver,
# gps_publisher.py sends it automatically):
#   vrs-rtcm3      VRS, GPS+GLO+GAL+BDS+QZSS   (recommended)
#   Nearest-rtcm3  nearest single CORS base, all constellations
#   max-rtcm3      MAX network, GPS+GLO only
#   imax-rtcm3     i-MAX network
NTRIP_MOUNTPOINT = "vrs-rtcm3"

# Loaded from ntrip_secrets.py so the password never enters git.
try:
    from ntrip_secrets import NTRIP_USER, NTRIP_PASSWORD
except ImportError:
    NTRIP_USER = ""
    NTRIP_PASSWORD = ""

# Caster address saved by the phone setup page (setup_portal/) overrides
# the defaults above. Without those entries nothing changes.
try:
    import ntrip_secrets as _ntrip_secrets
    NTRIP_HOST = getattr(_ntrip_secrets, "NTRIP_HOST", NTRIP_HOST)
    NTRIP_PORT = int(getattr(_ntrip_secrets, "NTRIP_PORT", NTRIP_PORT))
    NTRIP_MOUNTPOINT = getattr(_ntrip_secrets, "NTRIP_MOUNTPOINT", NTRIP_MOUNTPOINT)
    del _ntrip_secrets
except ImportError:
    pass

# Send the current position (GGA) to the caster this often (s).
NTRIP_GGA_INTERVAL = 10.0

# Reconnect delay after a network error (no internet, timeout ...).
NTRIP_RECONNECT_DELAY = 5.0

# Slower retry when the caster refuses login or the mountpoint.
NTRIP_REJECTED_RETRY_DELAY = 60.0

# Reconnect when no RTCM byte arrives for this long (s).
NTRIP_DATA_TIMEOUT = 15.0


# ============================================================
# RTK CORRECTION SOURCE
# ============================================================

# "bluetooth" = phone running Lefebure NTRIP Client sends RTCM over
#               Bluetooth (see bluetooth/README.md). NTRIP account
#               settings are then edited in the phone app.
# "ntrip"     = Jetson connects to the caster itself (NTRIP_* above).
# "off"       = no RTK.
# This setting replaces NTRIP_ENABLED.
RTCM_SOURCE = "ntrip"

# Serial device created by rtk-bt-spp.service while the phone is connected.
BT_RFCOMM_DEVICE = "/dev/rfcomm0"

# Send the current position (GGA) back to the phone this often (s).
BT_GGA_INTERVAL = 1.0

# Wait this long before re-opening the device after the link drops (s).
BT_REOPEN_DELAY = 2.0

# Warn when the phone is connected but no RTCM arrives for this long (s).
BT_DATA_TIMEOUT = 15.0

