#!/usr/bin/env python3
"""ROS process lifecycle and GNSS time helpers."""
import logging
import os
import re
import shlex
import signal
import subprocess
import time
from pathlib import Path

import config

log = logging.getLogger("jetson-recorder")


def expand_user(path_text, user_home):
    path_text = str(path_text)
    if path_text == "~":
        return Path(user_home)
    if path_text.startswith("~/"):
        return Path(user_home) / path_text[2:]
    return Path(os.path.expandvars(path_text)).expanduser()


class ProcessManager:
    def __init__(self, user_home, log_dir, project_dir):
        self.user_home = Path(user_home)
        self.log_dir = Path(log_dir)
        self.project_dir = Path(project_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.ros_prefix = self._build_ros_prefix()

    def _build_ros_prefix(self):
        sources = []
        for setup in config.ROS_SETUP_FILES:
            path = expand_user(setup, self.user_home)
            if path.exists():
                sources.append("source {}".format(shlex.quote(str(path))))
        return " && ".join(sources)

    def ros_command(self, command):
        return self.ros_prefix + " && " + command if self.ros_prefix else command

    def start(self, name, command):
        stamp = time.strftime("%Y%m%d_%H%M%S")
        logfile = self.log_dir / "{}_{}.log".format(name, stamp)
        full = self.ros_command(command)
        log.info("Starting %s: %s", name, command)
        log.info("%s log: %s", name, logfile)
        handle = open(str(logfile), "a", buffering=1)
        try:
            proc = subprocess.Popen(
                ["/bin/bash", "-lc", full],
                cwd=str(self.user_home),
                stdout=handle,
                stderr=subprocess.STDOUT,
                preexec_fn=os.setsid,
            )
        except Exception:
            handle.close()
            raise
        handle.close()
        return proc

    def stop(self, name, proc, timeout=10.0):
        if proc is None or proc.poll() is not None:
            return
        try:
            log.info("Stopping %s with SIGINT", name)
            os.killpg(os.getpgid(proc.pid), signal.SIGINT)
            proc.wait(timeout=timeout)
            return
        except subprocess.TimeoutExpired:
            log.warning("%s did not stop within %.1f s", name, timeout)
        except ProcessLookupError:
            return
        try:
            log.warning("Stopping %s with SIGTERM", name)
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            proc.wait(timeout=5.0)
            return
        except Exception:
            pass
        try:
            log.error("Killing %s with SIGKILL", name)
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            pass

    def ros_master_available(self):
        try:
            result = subprocess.run(
                ["/bin/bash", "-lc", self.ros_command("rosparam list >/dev/null 2>&1")],
                timeout=2.0,
            )
            return result.returncode == 0
        except Exception:
            return False

    def wait_for_master(self, timeout):
        deadline = time.time() + float(timeout)
        while time.time() < deadline:
            if self.ros_master_available():
                return True
            time.sleep(0.25)
        return False

    def gps_publisher_command(self):
        script = self.project_dir / "gps_publisher.py"
        return "{} {}".format(shlex.quote(config.GPS_PYTHON), shlex.quote(str(script)))

    def read_gps_time_epoch(self, timeout=3.0):
        command = "rostopic echo -n 1 {}/time_ref".format(config.GPS_TIME_TOPIC)
        try:
            result = subprocess.run(
                ["/bin/bash", "-lc", self.ros_command(command)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                timeout=float(timeout),
            )
        except subprocess.TimeoutExpired:
            log.warning("Timed out reading GPS time")
            return None
        except Exception as exc:
            log.warning("GPS time query failed: %s", exc)
            return None

        if result.returncode != 0:
            return None

        secs_match = re.search(r"(?m)^\s*secs:\s*(\d+)\s*$", result.stdout)
        nsecs_match = re.search(r"(?m)^\s*nsecs:\s*(\d+)\s*$", result.stdout)
        if not secs_match:
            return None

        secs = int(secs_match.group(1))
        nsecs = int(nsecs_match.group(1)) if nsecs_match else 0
        epoch = secs + nsecs / 1e9
        return epoch if epoch >= 946684800 else None
