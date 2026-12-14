#!/usr/bin/env python3
import getpass
import logging
import os
import pwd
import shlex
import signal
import sys
import time
from pathlib import Path

import config
from gpio_manager import GPIOManager
from process_manager import ProcessManager
from storage_manager import StorageManager

PROJECT_DIR = Path(__file__).resolve().parent

def actual_user():
    return os.environ.get("SUDO_USER") or os.environ.get("USER") or getpass.getuser()

RUN_USER = actual_user()

try:
    USER_HOME = Path(pwd.getpwnam(RUN_USER).pw_dir)
except Exception:
    USER_HOME = Path.home()

def expand_user(value):
    value = str(value)
    if value == "~":
        return USER_HOME
    if value.startswith("~/"):
        return USER_HOME / value[2:]
    return Path(os.path.expandvars(value)).expanduser()

WORK_DIR = expand_user(config.WORK_DIR)
LOCAL_BAG_DIR = expand_user(config.LOCAL_BAG_DIR)
LOG_DIR = expand_user(config.LOG_DIR)

for folder in (WORK_DIR, LOCAL_BAG_DIR, LOG_DIR):
    folder.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[
        logging.FileHandler(str(LOG_DIR / "controller.log")),
        logging.StreamHandler(sys.stdout),
    ],
)

log = logging.getLogger("jetson-recorder")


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
            local_bag_dir=LOCAL_BAG_DIR,
        )

        self.state = "IDLE"
        self.shutdown_requested = False

        self.roscore_proc = None
        self.owns_roscore = False
        self.livox_proc = None
        self.gps_proc = None
        self.rosbag_proc = None
        self.raw_bag_base = None

    def _start_ros_master_if_needed(self):
        if self.process.ros_master_available():
            self.owns_roscore = False
            return

        self.roscore_proc = self.process.start("roscore", "roscore")
        self.owns_roscore = True

        if not self.process.wait_for_master(config.ROS_MASTER_TIMEOUT):
            raise RuntimeError("ROS master did not become available.")

    def _start_livox(self):
        self.livox_proc = self.process.start("livox", config.LIVOX_CMD)
        time.sleep(config.LIVOX_STARTUP_DELAY)

        if self.livox_proc.poll() is not None:
            raise RuntimeError("Livox roslaunch exited during startup.")

    def _start_gps(self):
        self.gps_proc = self.process.start(
            "gps",
            self.process.gps_publisher_command(),
        )
        time.sleep(config.GPS_STARTUP_DELAY)

        if self.gps_proc.poll() is not None:
            log.warning("GPS publisher exited; recording continues without GPS.")
            self.gps_proc = None

    def _start_rosbag(self):
        epoch_ms = int(time.time() * 1000)
        self.raw_bag_base = WORK_DIR / f"session_{epoch_ms}"

        command = "{} -O {}".format(
            config.ROSBAG_CMD_BASE,
            shlex.quote(str(self.raw_bag_base)),
        )

        self.rosbag_proc = self.process.start("rosbag", command)
        time.sleep(1.0)

        if self.rosbag_proc.poll() is not None:
            raise RuntimeError("rosbag exited during startup.")

    def start_session(self):
        if self.state != "IDLE":
            return

        self.state = "STARTING"
        self.gpio.all_off()

        try:
            log.info("TOGGLE -> START RECORDING")
            self._start_ros_master_if_needed()
            self._start_livox()
            self._start_gps()
            self._start_rosbag()

            self.state = "RECORDING"
            self.gpio.show_recording()
            log.info("RECORDING ACTIVE")

        except Exception:
            log.exception("Failed to start session.")
            self.state = "ERROR"
            self.gpio.show_error()
            self._stop_processes()

    def _stop_processes(self):
        self.process.stop(
            "rosbag",
            self.rosbag_proc,
            config.ROSBAG_SIGINT_TIMEOUT,
        )
        self.rosbag_proc = None

        self.process.stop(
            "gps",
            self.gps_proc,
            config.DRIVER_SIGINT_TIMEOUT,
        )
        self.gps_proc = None

        self.process.stop(
            "livox",
            self.livox_proc,
            config.DRIVER_SIGINT_TIMEOUT,
        )
        self.livox_proc = None

        if self.owns_roscore:
            self.process.stop(
                "roscore",
                self.roscore_proc,
                config.DRIVER_SIGINT_TIMEOUT,
            )

        self.roscore_proc = None
        self.owns_roscore = False

    def _finished_bag_path(self):
        if self.raw_bag_base is None:
            return None

        normal = Path(str(self.raw_bag_base) + ".bag")
        active = Path(str(self.raw_bag_base) + ".bag.active")

        if normal.exists():
            return normal

        deadline = time.time() + 5.0
        while time.time() < deadline:
            if normal.exists():
                return normal
            time.sleep(0.2)

        if active.exists():
            return active

        return None

    def stop_session(self):
        if self.state != "RECORDING":
            return

        self.state = "SAVING"
        self.gpio.show_saving()

        log.info("TOGGLE -> STOP RECORDING")

        gps_epoch = None
        if self.process.ros_master_available() and self.gps_proc is not None:
            gps_epoch = self.process.read_gps_time_epoch(timeout=3.0)

        self._stop_processes()

        bag = self._finished_bag_path()

        if bag is None:
            self.state = "ERROR"
            self.gpio.show_error()
            raise RuntimeError("No bag found after rosbag stop.")

        if bag.name.endswith(".bag.active"):
            self.state = "ERROR"
            self.gpio.show_error()
            raise RuntimeError("rosbag did not finalize normally.")

        final_path, is_usb = self.storage.move_bag(bag, gps_epoch)

        log.info("Saved: %s", final_path)

        self.raw_bag_base = None
        self.state = "IDLE"
        self.gpio.show_idle()

    def toggle_recording(self):
        if self.state == "IDLE":
            self.start_session()
        elif self.state == "RECORDING":
            self.stop_session()
        else:
            log.warning("Toggle ignored while state=%s", self.state)

    def request_shutdown(self, signum=None, frame=None):
        self.shutdown_requested = True

    def run(self):
        self.gpio.setup()

        signal.signal(signal.SIGINT, self.request_shutdown)
        signal.signal(signal.SIGTERM, self.request_shutdown)

        log.info("TOGGLE recorder started")
        log.info("First relay ON event = START")
        log.info("Second relay ON event = STOP")
        log.info("Relay OFF only rearms the next ON event")

        raw = self.gpio.raw_relay_level()
        stable = raw
        candidate = raw
        candidate_since = time.monotonic()

        # Require relay to be OFF once before accepting an ON edge.
        armed = stable != self.gpio.relay_on_level

        try:
            while not self.shutdown_requested:
                raw = self.gpio.raw_relay_level()

                if raw != candidate:
                    candidate = raw
                    candidate_since = time.monotonic()

                if (
                    candidate != stable
                    and time.monotonic() - candidate_since >= config.DEBOUNCE_SECONDS
                ):
                    previous = stable
                    stable = candidate

                    relay_is_on = stable == self.gpio.relay_on_level
                    relay_was_on = previous == self.gpio.relay_on_level

                    # OFF -> ON edge
                    if relay_is_on and not relay_was_on:
                        if armed:
                            self.toggle_recording()
                        armed = False

                    # ON -> OFF edge: no record action, only re-arm.
                    elif not relay_is_on and relay_was_on:
                        armed = True
                        log.info("Relay OFF -> next ON event armed")

                time.sleep(config.POLL_INTERVAL)

        finally:
            if self.state == "RECORDING":
                try:
                    self.stop_session()
                except Exception:
                    log.exception("Failed to finalize recording during shutdown.")

            self._stop_processes()
            self.gpio.cleanup()


def main():
    RecorderController().run()


if __name__ == "__main__":
    main()
