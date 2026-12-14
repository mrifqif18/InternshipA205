#!/usr/bin/env python3
"""
Jetson Nano Livox Avia + ZED-F9P toggle recorder.  (V5: DIRECT TO USB)

Lamp states  (lamps: READY, RECORD, SAVE/WARNING)
-----------
IDLE + GPS fix + USB available (records DIRECTLY to USB):
    READY lamp only

IDLE + GPS no fix and/or USB NOT available:
    READY + WARNING lamps
    (recording still allowed; without USB it goes to local storage,
     without GPS fix the bag is named rosbag_<N>.bag)

RECORDING:
    RECORD lamp only

SAVING (rosbag finalizing) / COPYING fallback bags to USB:
    RECORD + READY lamps   -> do NOT pull the USB stick

ERROR (start failed, save failed, USB pulled while recording ...):
    WARNING lamp only, held for ERROR_LAMP_HOLD_SECONDS

USB is checked every USB_CHECK_INTERVAL seconds while IDLE, so the
lamps follow the stick being plugged in / pulled out.

Storage behavior
----------------
- At START the USB is re-checked (mounted, writable, write test,
  enough free space). If OK, rosbag records DIRECTLY to USB.
- If not, rosbag records to ~/rosbags (fallback). Those bags are
  copied to USB automatically in the background later (verified),
  then deleted locally.
- FAT32 sticks: rosbag splits files below the 4 GB limit.
- If the USB is pulled during a USB recording, recording is stopped
  and the ERROR lamp is shown.
- If free space runs low during recording, the bag is saved cleanly.

GPS is optional (REQUIRE_GPS_TO_START). GPS state is logged.

Toggle behavior
---------------
Fresh relay ON event #1 -> START
Relay OFF               -> re-arm only
Fresh relay ON event #2 -> STOP/SAVE
"""

import getpass
import json
import logging
import os
import pwd
import re
import shlex
import signal
import sys
import time
from pathlib import Path

import config
from bag_copier import BagCopier
from gpio_manager import GPIOManager
from gps_status import GPSStatus
from process_manager import ProcessManager
from storage_manager import StorageManager
from storage_manager import free_mb


PROJECT_DIR = Path(
    __file__
).resolve().parent


def cfg(name, default):
    return getattr(config, name, default)


# ============================================================
# USER / PATHS
# ============================================================

def actual_user():
    return (
        os.environ.get(
            "SUDO_USER"
        )
        or os.environ.get(
            "USER"
        )
        or getpass.getuser()
    )


RUN_USER = actual_user()

try:
    USER_HOME = Path(
        pwd.getpwnam(
            RUN_USER
        ).pw_dir
    )
except Exception:
    USER_HOME = Path.home()


def expand_user(value):
    value = str(value)

    if value == "~":
        return USER_HOME

    if value.startswith("~/"):
        return (
            USER_HOME
            / value[2:]
        )

    return Path(
        os.path.expandvars(
            value
        )
    ).expanduser()


LOCAL_BAG_DIR = expand_user(
    config.LOCAL_BAG_DIR
)
LOG_ROOT_DIR = expand_user(
    config.LOG_DIR
)


def read_boot_id():
    """Return Linux boot ID. It changes once per system boot."""
    try:
        return Path(
            "/proc/sys/kernel/random/boot_id"
        ).read_text().strip()
    except Exception:
        return None


def highest_run_number(root_dir):
    highest = 0

    try:
        for item in root_dir.iterdir():
            if not item.is_dir():
                continue

            name = item.name

            if not name.startswith("run_"):
                continue

            try:
                number = int(
                    name.split("_", 1)[1]
                )
            except Exception:
                continue

            highest = max(
                highest,
                number,
            )
    except Exception:
        pass

    return highest


def update_latest_link(root_dir, run_dir):
    """Make logs/latest point to the current boot folder."""
    latest = root_dir / "latest"

    try:
        if latest.is_symlink() or latest.exists():
            if latest.is_dir() and not latest.is_symlink():
                return
            latest.unlink()

        latest.symlink_to(
            run_dir.name,
            target_is_directory=True,
        )
    except Exception:
        pass


def write_run_metadata(run_dir, boot_id, is_new_boot):
    """Store useful boot/session information for troubleshooting."""
    metadata_path = (
        run_dir / "run_info.json"
    )

    existing = {}

    if metadata_path.exists():
        try:
            existing = json.loads(
                metadata_path.read_text()
            )
        except Exception:
            existing = {}

    starts = existing.get(
        "main_start_times",
        [],
    )

    starts.append(
        time.strftime(
            "%Y-%m-%d %H:%M:%S %z"
        )
    )

    metadata = {
        "run_folder": run_dir.name,
        "boot_id": boot_id,
        "hostname": os.uname().nodename,
        "user": RUN_USER,
        "created_for_new_boot": bool(
            is_new_boot
        ),
        "main_start_times": starts,
    }

    try:
        metadata_path.write_text(
            json.dumps(
                metadata,
                indent=2,
                sort_keys=True,
            )
            + "\n"
        )
    except Exception:
        pass


def get_boot_log_dir(root_dir):
    """
    Return one incremented folder per Jetson OS boot.

    If main.py restarts during the SAME OS boot, it reuses that boot's
    folder instead of creating another one.
    """
    root_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    boot_id = read_boot_id()
    state_file = (
        root_dir / ".current_boot.json"
    )

    if boot_id and state_file.exists():
        try:
            state = json.loads(
                state_file.read_text()
            )

            if state.get("boot_id") == boot_id:
                folder_name = state.get(
                    "run_folder"
                )

                if folder_name:
                    run_dir = (
                        root_dir / folder_name
                    )

                    if run_dir.is_dir():
                        update_latest_link(
                            root_dir,
                            run_dir,
                        )
                        write_run_metadata(
                            run_dir,
                            boot_id,
                            False,
                        )
                        return run_dir
        except Exception:
            pass

    run_number = (
        highest_run_number(root_dir)
        + 1
    )

    while True:
        run_dir = (
            root_dir
            / "run_{:04d}".format(
                run_number
            )
        )

        try:
            run_dir.mkdir(
                parents=False,
                exist_ok=False,
            )
            break
        except FileExistsError:
            run_number += 1

    if boot_id:
        try:
            state_file.write_text(
                json.dumps(
                    {
                        "boot_id": boot_id,
                        "run_folder": run_dir.name,
                    },
                    indent=2,
                    sort_keys=True,
                )
                + "\n"
            )
        except Exception:
            pass

    update_latest_link(
        root_dir,
        run_dir,
    )
    write_run_metadata(
        run_dir,
        boot_id,
        True,
    )

    return run_dir


LOCAL_BAG_DIR.mkdir(
    parents=True,
    exist_ok=True,
)

LOG_DIR = get_boot_log_dir(
    LOG_ROOT_DIR
)


logging.basicConfig(
    level=logging.INFO,
    format=(
        "%(asctime)s | "
        "%(levelname)s | "
        "%(threadName)s | "
        "%(message)s"
    ),
    handlers=[
        logging.FileHandler(
            str(
                LOG_DIR
                / "controller.log"
            )
        ),
        logging.StreamHandler(
            sys.stdout
        ),
    ],
)

log = logging.getLogger(
    "jetson-recorder"
)


# ============================================================
# CONTROLLER
# ============================================================

class RecorderController:
    def __init__(self):
        self.gpio = GPIOManager()

        self.process = ProcessManager(
            user_home=USER_HOME,
            log_dir=LOG_DIR,
            project_dir=PROJECT_DIR,
        )

        self.storage = StorageManager(
            run_user=RUN_USER,
            local_bag_dir=(
                LOCAL_BAG_DIR
            ),
        )

        # Copies LOCAL fallback bags to USB in the background.
        self.copier = BagCopier(
            self.storage
        )

        self.gps_status = GPSStatus()

        self.state = "IDLE"
        self.shutdown_requested = False

        self.roscore_proc = None
        self.owns_roscore = False

        # GPS is intentionally persistent.
        self.gps_proc = None
        self.last_gps_restart_attempt = 0.0
        self.last_gps_ready = None

        # Livox + rosbag only run during recording.
        self.livox_proc = None
        self.rosbag_proc = None

        # Current recording.
        self.rec = None
        self.rec_started = 0.0

        # USB polling.
        self.usb_check_interval = float(
            cfg("USB_CHECK_INTERVAL", 1.0)
        )
        self.next_usb_check = 0.0
        self.usb_available = False
        self.usb_reason = "not checked"

        # Lamps.
        self.error_until = 0.0
        self.last_idle_mode = None

    # --------------------------------------------------------
    # Persistent ROS + GPS infrastructure
    # --------------------------------------------------------

    def ensure_ros_master(self):
        if self.process.ros_master_available():
            if (
                self.roscore_proc is None
                and not self.owns_roscore
            ):
                log.info(
                    "Using existing ROS master."
                )
            return True

        if (
            self.roscore_proc is not None
            and self.roscore_proc.poll()
            is not None
        ):
            self.roscore_proc = None
            self.owns_roscore = False

        try:
            self.roscore_proc = (
                self.process.start(
                    "roscore",
                    "roscore",
                )
            )
            self.owns_roscore = True

            if not self.process.wait_for_master(
                config.ROS_MASTER_TIMEOUT
            ):
                raise RuntimeError(
                    "ROS master did not start."
                )

            return True

        except Exception:
            log.exception(
                "Could not start ROS master."
            )
            return False

    def ensure_gps_publisher(self):
        if (
            self.gps_proc is not None
            and self.gps_proc.poll()
            is None
        ):
            return True

        now = time.monotonic()

        if (
            now
            - self.last_gps_restart_attempt
            < config.GPS_RESTART_INTERVAL
        ):
            return False

        self.last_gps_restart_attempt = now

        if not self.ensure_ros_master():
            return False

        try:
            self.gps_proc = (
                self.process.start(
                    "gps",
                    self.process
                    .gps_publisher_command(),
                )
            )

            time.sleep(
                config.GPS_STARTUP_DELAY
            )

            if self.gps_proc.poll() is not None:
                log.error(
                    "GPS publisher exited during startup."
                )
                self.gps_proc = None
                return False

            log.info(
                "GPS publisher running continuously."
            )
            return True

        except Exception:
            log.exception(
                "Could not start GPS publisher."
            )
            self.gps_proc = None
            return False

    def gps_is_ready(self):
        if (
            self.gps_proc is None
            or self.gps_proc.poll()
            is not None
        ):
            return False

        return self.gps_status.is_ready()

    def log_gps_changes(self):
        ready = self.gps_is_ready()

        if ready != self.last_gps_ready:
            log.info(
                "GPS %s.",
                "fix available" if ready else "NOT available",
            )
            self.last_gps_ready = ready

    # --------------------------------------------------------
    # Lamps
    # --------------------------------------------------------

    def show_ready_warning(self):
        """READY + WARNING(SAVE) lamps, RECORD off."""
        method = getattr(
            self.gpio,
            "show_ready_warning",
            None,
        )

        if callable(method):
            method()
            return

        # GPIOManager has no such combo: drive the pins directly.
        # GPIOManager.setup() already configured BOARD mode + outputs.
        try:
            import Jetson.GPIO as GPIO

            on = (
                GPIO.LOW
                if config.PILOT_RELAY_ACTIVE_LOW
                else GPIO.HIGH
            )
            off = (
                GPIO.HIGH
                if on == GPIO.LOW
                else GPIO.LOW
            )

            GPIO.output(config.LED_READY_PIN, on)
            GPIO.output(config.LED_RECORD_PIN, off)
            GPIO.output(config.LED_SAVE_PIN, on)

        except Exception:
            log.exception(
                "Could not drive READY+WARNING lamps; "
                "showing WARNING only."
            )
            self.gpio.show_error()

    def flag_error(self):
        """WARNING lamp only, held for a few seconds."""
        self.gpio.show_error()
        self.error_until = (
            time.monotonic()
            + float(cfg("ERROR_LAMP_HOLD_SECONDS", 5.0))
        )
        self.last_idle_mode = "error"

    def refresh_usb_status(self, force=False):
        now = time.monotonic()

        if not force and now < self.next_usb_check:
            return

        self.next_usb_check = now + self.usb_check_interval

        folder, reason = (
            self.storage.usb_ready_for_recording(
                quiet=True
            )
        )

        available = folder is not None

        if (
            available != self.usb_available
            or reason != self.usb_reason
        ):
            if available:
                log.info(
                    "USB available: %s (free %.0f MB) "
                    "-> next recording goes DIRECTLY to USB.",
                    folder,
                    free_mb(folder),
                )
            else:
                log.warning(
                    "USB not available (%s) -> next recording "
                    "goes to LOCAL %s.",
                    reason,
                    LOCAL_BAG_DIR,
                )

        self.usb_available = available
        self.usb_reason = reason

    def update_idle_lamps(self, force=False):
        if self.state != "IDLE":
            return

        self.refresh_usb_status(force=force)

        gps_ok = self.gps_is_ready()

        if time.monotonic() < self.error_until:
            mode = "error"
        elif self.copier.is_copying:
            mode = "copying"
        elif self.usb_available and gps_ok:
            mode = "all_ok"
        elif not self.usb_available and not gps_ok:
            mode = "warn_gps_usb"
        elif not gps_ok:
            mode = "warn_gps"
        else:
            mode = "warn_usb"

        if (
            not force
            and mode == self.last_idle_mode
        ):
            return

        if mode == "error":
            self.gpio.show_error()
        elif mode == "copying":
            self.gpio.show_saving()
            log.info(
                "IDLE: copying fallback bags to USB "
                "-> RECORD + READY lamps (do not pull USB)."
            )
        elif mode == "all_ok":
            self.gpio.show_ready()
            log.info(
                "IDLE: GPS fix + USB ready -> READY lamp only."
            )
        else:
            # GPS no fix and/or no USB: same lamp for both.
            # Recording is still allowed.
            self.show_ready_warning()
            log.info(
                "IDLE: %s -> READY + WARNING lamps.",
                {
                    "warn_gps": "GPS no fix",
                    "warn_usb": "no USB (local fallback)",
                    "warn_gps_usb": "GPS no fix AND no USB",
                }[mode],
            )

        self.last_idle_mode = mode

    def back_to_idle_with_error(self):
        self.state = "IDLE"
        self.rec = None
        self.flag_error()
        self.copier.resume()

    # --------------------------------------------------------
    # Recording helpers
    # --------------------------------------------------------

    def start_livox(self):
        self.livox_proc = (
            self.process.start(
                "livox",
                config.LIVOX_CMD,
            )
        )

        time.sleep(
            config.LIVOX_STARTUP_DELAY
        )

        if self.livox_proc.poll() is not None:
            raise RuntimeError(
                "Livox roslaunch exited during startup."
            )

    def start_rosbag(self):
        gps_epoch = (
            self.gps_status.gps_epoch()
        )

        gps_ready = self.gps_is_ready()

        if gps_epoch is None and gps_ready:
            diag = getattr(
                self.gps_status,
                "time_diagnosis",
                lambda: "unknown",
            )()
            log.warning(
                "GPS fix OK but no GNSS UTC time (%s) "
                "-> filename falls back to rosbag_<N>.bag.",
                diag,
            )
        else:
            log.info(
                "Filename source: %s (gps_epoch=%s)",
                "GPS time" if gps_epoch is not None else "counter",
                gps_epoch,
            )

        self.rec = self.storage.prepare_recording(
            gps_epoch
        )

        log.info(
            "rosbag will record %s to: %s",
            "DIRECTLY to USB" if self.rec["using_usb"]
            else "LOCALLY (fallback)",
            self.rec["final_bag"],
        )

        command = config.ROSBAG_CMD_BASE

        if self.rec["split_mb"] > 0:
            command += " --split --size={}".format(
                self.rec["split_mb"]
            )

        command += " -O {}".format(
            shlex.quote(
                str(self.rec["bag_base"])
            )
        )

        self.rec_started = time.time()

        self.rosbag_proc = (
            self.process.start(
                "rosbag",
                command,
            )
        )

        time.sleep(1.0)

        if self.rosbag_proc.poll() is not None:
            raise RuntimeError(
                "rosbag exited during startup."
            )

    def locate_final_bags(self, timeout=8.0):
        """
        Return (finished_bags, still_active).

        Handles both "<base>.bag" and split "<base>_N.bag".
        """
        if self.rec is None:
            return [], []

        folder = self.rec["folder"]
        stem = self.rec["bag_base"].name

        pattern = re.compile(
            r"^{}(?:_\d+)?\.bag(\.active)?$".format(
                re.escape(stem)
            )
        )

        deadline = time.time() + timeout

        while True:
            finals = []
            actives = []

            try:
                for path in folder.iterdir():
                    match = pattern.match(path.name)

                    if not match:
                        continue

                    # Ignore older files that happen to match.
                    try:
                        if (
                            path.stat().st_mtime
                            < self.rec_started - 5.0
                        ):
                            continue
                    except Exception:
                        continue

                    if match.group(1):
                        actives.append(path)
                    else:
                        finals.append(path)
            except Exception:
                pass

            if finals and not actives:
                return sorted(finals), []

            if time.time() >= deadline:
                return sorted(finals), sorted(actives)

            time.sleep(0.2)

    def stop_processes(self):
        # rosbag must stop first and finalize while ROS is alive.
        self.process.stop(
            "rosbag",
            self.rosbag_proc,
            config.ROSBAG_SIGINT_TIMEOUT,
        )
        self.rosbag_proc = None

        self.process.stop(
            "livox",
            self.livox_proc,
            config.DRIVER_SIGINT_TIMEOUT,
        )
        self.livox_proc = None

    # --------------------------------------------------------
    # State transitions
    # --------------------------------------------------------

    def start_session(self):
        if self.state != "IDLE":
            return

        if (
            config.REQUIRE_GPS_TO_START
            and not self.gps_is_ready()
        ):
            log.warning(
                "START rejected: GPS data is not available."
            )
            self.flag_error()
            return

        self.state = "STARTING"
        self.gpio.all_off()

        log.info("=" * 60)
        log.info(
            "TOGGLE -> START RECORDING (GPS %s)",
            "OK" if self.gps_is_ready() else "no fix",
        )

        # Recording has priority: stop any background copy
        # (it would compete for the same USB stick).
        if not self.copier.pause(timeout=10.0):
            log.warning(
                "Copier did not pause within 10 s; "
                "starting recording anyway."
            )

        try:
            self.start_livox()
            self.start_rosbag()

            self.state = "RECORDING"
            self.gpio.show_recording()

            log.info(
                "RECORDING ACTIVE: %s",
                self.rec["final_bag"],
            )

        except Exception:
            log.exception(
                "Failed to start recording."
            )
            self.stop_processes()
            self.back_to_idle_with_error()

    def stop_session(self, reason="TOGGLE"):
        if self.state != "RECORDING":
            return

        log.info("=" * 60)
        log.info(
            "%s -> STOP / SAVE",
            reason,
        )

        self.state = "SAVING"
        self.gpio.show_saving()

        try:
            self.process.stop(
                "rosbag",
                self.rosbag_proc,
                config.ROSBAG_SIGINT_TIMEOUT,
            )
            self.rosbag_proc = None

            finals, actives = (
                self.locate_final_bags()
            )

            self.process.stop(
                "livox",
                self.livox_proc,
                config.DRIVER_SIGINT_TIMEOUT,
            )
            self.livox_proc = None

            if actives:
                raise RuntimeError(
                    "rosbag did not finalize: {}".format(
                        [str(p) for p in actives]
                    )
                )

            if not finals:
                raise RuntimeError(
                    "No finalized bag file found."
                )

            # FAT32 split, but recording was short (one part only):
            # rename "<base>_0.bag" -> "<base>.bag".
            if (
                self.rec["split_mb"] > 0
                and len(finals) == 1
                and finals[0].name
                == self.rec["bag_base"].name + "_0.bag"
            ):
                target = self.rec["final_bag"]

                if not target.exists():
                    finals[0].rename(target)
                    finals = [target]

            # Flush everything to the stick before READY comes back.
            self.storage.sync()

            for bag in finals:
                log.info(
                    "SAVE SUCCESS: %s (%.0f MB)",
                    bag,
                    bag.stat().st_size / 1024.0 / 1024.0,
                )

            if self.rec["using_usb"]:
                log.info(
                    "Saved DIRECTLY on USB. Safe to remove "
                    "when READY lamp is back."
                )
            else:
                log.info(
                    "Saved LOCALLY (fallback). Will be copied to "
                    "USB automatically when one is plugged in."
                )

            self.rec = None
            self.state = "IDLE"
            self.last_idle_mode = None

            self.copier.resume()
            self.update_idle_lamps(force=True)

        except Exception:
            log.exception(
                "SAVE FAILED."
            )
            self.back_to_idle_with_error()

    def toggle_recording(self):
        if self.state == "IDLE":
            self.start_session()

        elif self.state == "RECORDING":
            self.stop_session()

        else:
            log.warning(
                "Toggle ignored while state=%s",
                self.state,
            )

    # --------------------------------------------------------
    # Health
    # --------------------------------------------------------

    def check_recording_storage(self):
        """USB still there? Enough space left? (rate-limited)"""
        now = time.monotonic()

        if now < self.next_usb_check:
            return

        self.next_usb_check = now + self.usb_check_interval

        folder = self.rec["folder"]

        if self.rec["using_usb"] and not (
            os.path.isdir(str(folder))
            and os.path.ismount(str(folder.parent))
        ):
            log.error(
                "USB REMOVED during recording (%s)! "
                "Recording aborted; bag on USB is likely lost.",
                folder,
            )
            self.stop_processes()
            self.back_to_idle_with_error()
            return

        free = free_mb(folder)
        minimum = float(cfg("RECORDING_MIN_FREE_MB", 300))

        if free < minimum:
            log.error(
                "Storage almost full (%.0f MB < %.0f MB) "
                "-> saving recording now.",
                free,
                minimum,
            )
            self.stop_session(reason="LOW SPACE")

    def monitor_health(self):
        self.ensure_gps_publisher()
        self.log_gps_changes()

        if self.state == "IDLE":
            self.update_idle_lamps()
            return

        if self.state != "RECORDING":
            return

        if (
            self.rosbag_proc is None
            or self.rosbag_proc.poll()
            is not None
        ):
            log.error(
                "rosbag stopped unexpectedly."
            )
            self.stop_processes()
            self.back_to_idle_with_error()
            return

        if (
            self.livox_proc is None
            or self.livox_proc.poll()
            is not None
        ):
            log.error(
                "Livox stopped unexpectedly."
            )
            # Try to finalize what was recorded.
            self.stop_session(reason="LIVOX DIED")
            if self.state == "IDLE":
                self.flag_error()
            return

        self.check_recording_storage()

    # --------------------------------------------------------
    # Main loop
    # --------------------------------------------------------

    def request_shutdown(
        self,
        signum=None,
        frame=None,
    ):
        log.info(
            "Shutdown requested."
        )
        self.shutdown_requested = True

    def run(self):
        self.gpio.setup()

        signal.signal(
            signal.SIGINT,
            self.request_shutdown,
        )
        signal.signal(
            signal.SIGTERM,
            self.request_shutdown,
        )

        log.info(
            "Jetson Livox/F9P recorder V5 (direct USB, local "
            "fallback) starting."
        )
        log.info(
            "Boot log folder: %s",
            LOG_DIR,
        )
        log.info(
            "Local fallback folder: %s",
            LOCAL_BAG_DIR,
        )

        pending = self.storage.pending_bags()

        if pending:
            log.info(
                "%d local fallback bag(s) waiting for USB copy.",
                len(pending),
            )

        self.ensure_ros_master()
        self.ensure_gps_publisher()

        self.copier.start()

        self.state = "IDLE"
        self.update_idle_lamps(
            force=True
        )

        # ----------------------------------------------------
        # Toggle edge detection
        # ----------------------------------------------------

        raw = (
            self.gpio
            .raw_relay_level()
        )

        stable = raw
        candidate = raw

        candidate_since = (
            time.monotonic()
        )

        armed = (
            stable
            != self.gpio.relay_on_level
        )

        try:
            while not self.shutdown_requested:
                raw = (
                    self.gpio
                    .raw_relay_level()
                )

                if raw != candidate:
                    candidate = raw
                    candidate_since = (
                        time.monotonic()
                    )

                if (
                    candidate != stable
                    and (
                        time.monotonic()
                        - candidate_since
                    )
                    >= config.DEBOUNCE_SECONDS
                ):
                    previous = stable
                    stable = candidate

                    is_on = (
                        stable
                        == self.gpio.relay_on_level
                    )

                    was_on = (
                        previous
                        == self.gpio.relay_on_level
                    )

                    if is_on and not was_on:
                        if armed:
                            self.toggle_recording()

                        armed = False

                    elif (
                        not is_on
                        and was_on
                    ):
                        armed = True

                        log.info(
                            "Relay OFF -> next ON event armed."
                        )

                self.monitor_health()

                time.sleep(
                    config.POLL_INTERVAL
                )

        finally:
            log.info(
                "Controller exiting."
            )

            if self.state == "RECORDING":
                try:
                    self.stop_session(reason="SHUTDOWN")
                except Exception:
                    log.exception(
                        "Could not finalize recording during shutdown."
                    )

            self.copier.stop()

            self.process.stop(
                "livox",
                self.livox_proc,
                config.DRIVER_SIGINT_TIMEOUT,
            )

            self.process.stop(
                "gps",
                self.gps_proc,
                config.DRIVER_SIGINT_TIMEOUT,
            )

            if self.owns_roscore:
                self.process.stop(
                    "roscore",
                    self.roscore_proc,
                    config.DRIVER_SIGINT_TIMEOUT,
                )

            self.gpio.cleanup()


def main():
    RecorderController().run()


if __name__ == "__main__":
    main()