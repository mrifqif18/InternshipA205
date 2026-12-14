#!/usr/bin/env python3
"""
Storage selection and rosbag filename generation.

V5 behavior (DIRECT TO USB, local fallback):
- Destination is chosen at START, right before rosbag starts.
- USB present + writable + enough space -> rosbag records DIRECTLY to USB.
- Otherwise -> rosbag records to LOCAL_BAG_DIR (fallback). Those local
  bags are copied to USB later in the background by BagCopier.
- On FAT32 USB sticks rosbag is told to split files (< 4 GB limit).

USB detection:
- lsblk on Ubuntu 18.04 returns JSON values as strings ("0"/"1").
- Candidate must be a real mount point under /media, /mnt or
  /run/media and must NOT be on the same device as "/".
"""

import json
import logging
import os
import re
import shutil
import subprocess
from datetime import datetime
from datetime import timedelta
from datetime import timezone
from pathlib import Path

import config


log = logging.getLogger(
    "jetson-recorder"
)

MB = 1024 * 1024

ALLOWED_MOUNT_PREFIXES = (
    "/media/",
    "/mnt/",
    "/run/media/",
)

EXCLUDED_MOUNTS = {
    "/",
    "/boot",
    "/boot/efi",
    "/home",
    "/tmp",
    "/var",
}

FAT_TYPES = (
    "vfat",
    "msdos",
    "fat",
    "fat32",
)


def _as_bool(value):
    """lsblk JSON: old versions give "0"/"1", new versions give bool."""
    if isinstance(value, bool):
        return value

    if value is None:
        return False

    return str(value).strip().lower() in (
        "1",
        "true",
        "yes",
    )


def cfg(name, default):
    return getattr(config, name, default)


def free_mb(path):
    try:
        return shutil.disk_usage(str(path)).free / float(MB)
    except Exception:
        return 0.0


def mount_fstype(path):
    """Filesystem type of the mount that contains path, or None."""
    text = str(path)
    best_mount = ""
    best_type = None

    try:
        with open("/proc/mounts") as handle:
            for line in handle:
                parts = line.split()

                if len(parts) < 3:
                    continue

                mnt = parts[1].replace("\\040", " ")
                prefix = mnt.rstrip("/") + "/"

                if (
                    (text == mnt or text.startswith(prefix))
                    and len(mnt) > len(best_mount)
                ):
                    best_mount = mnt
                    best_type = parts[2]
    except Exception:
        pass

    return best_type


class StorageManager:
    def __init__(
        self,
        run_user,
        local_bag_dir,
    ):
        self.run_user = run_user
        self.local_bag_dir = Path(
            local_bag_dir
        )

        self.local_bag_dir.mkdir(
            parents=True,
            exist_ok=True,
        )

        self.copied_dir = (
            self.local_bag_dir / "copied"
        )

        self.counter_file = (
            self.local_bag_dir / ".last_counter"
        )

        try:
            self.root_dev = os.stat("/").st_dev
        except Exception:
            self.root_dev = None

    # --------------------------------------------------------
    # Local storage
    # --------------------------------------------------------

    def check_local_space(self):
        """Return (free_bytes, ok)."""
        free = shutil.disk_usage(
            str(self.local_bag_dir)
        ).free

        margin = (
            cfg("LOCAL_FREE_SPACE_MARGIN_MB", 2048)
            * MB
        )

        return free, free >= margin

    def pending_bags(self):
        """Finished local (fallback) bags not yet copied to USB."""
        try:
            bags = [
                path
                for path in self.local_bag_dir.glob("*.bag")
                if path.is_file()
            ]
        except Exception:
            return []

        bags.sort(
            key=lambda p: p.stat().st_mtime
        )
        return bags

    def leftover_active_bags(self):
        try:
            return sorted(
                self.local_bag_dir.glob("*.bag.active")
            )
        except Exception:
            return []

    # --------------------------------------------------------
    # USB detection
    # --------------------------------------------------------

    def _usable_mount(self, path):
        """Return (ok, reason)."""
        text = str(path).rstrip("/") or "/"

        if text in EXCLUDED_MOUNTS:
            return False, "system mount"

        if not (text + "/").startswith(
            ALLOWED_MOUNT_PREFIXES
        ):
            return False, "not under /media, /mnt or /run/media"

        if not os.path.ismount(text):
            return False, "not a mount point (stale folder?)"

        try:
            if (
                self.root_dev is not None
                and os.stat(text).st_dev
                == self.root_dev
            ):
                return False, "same device as root filesystem"
        except Exception as exc:
            return False, "stat failed: {}".format(exc)

        if not os.access(text, os.W_OK):
            return False, "not writable (read-only / permission)"

        return True, "ok"

    def _walk_lsblk(
        self,
        node,
        parent_removable=False,
    ):
        found = []

        removable = (
            parent_removable
            or _as_bool(node.get("rm"))
            or _as_bool(node.get("hotplug"))
            or str(node.get("tran") or "").lower()
            == "usb"
        )

        mountpoint = node.get(
            "mountpoint"
        )

        if removable and mountpoint:
            found.append(
                Path(mountpoint)
            )

        for child in (
            node.get("children", [])
            or []
        ):
            found.extend(
                self._walk_lsblk(
                    child,
                    removable,
                )
            )

        return found

    def _fallback_media_roots(self):
        roots = []

        for base in (
            Path("/media"),
            Path("/run/media"),
        ):
            user_root = base / self.run_user

            if user_root.is_dir():
                roots.append(user_root)

            # Service usually runs as root while desktop auto-mount
            # uses /media/<login_user>/ -> scan every user folder.
            try:
                for child in base.iterdir():
                    if (
                        child.is_dir()
                        and child not in roots
                    ):
                        roots.append(child)
            except Exception:
                pass

        roots.append(Path("/mnt"))
        return roots

    def find_usb_mount(self, quiet=False):
        candidates = []

        try:
            result = subprocess.run(
                [
                    "lsblk",
                    "-J",
                    "-o",
                    "NAME,RM,HOTPLUG,TRAN,TYPE,MOUNTPOINT",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                universal_newlines=True,
                check=True,
                timeout=3.0,
            )

            data = json.loads(
                result.stdout
            )

            for device in data.get(
                "blockdevices",
                [],
            ):
                candidates.extend(
                    self._walk_lsblk(
                        device
                    )
                )

        except Exception as exc:
            if not quiet:
                log.warning(
                    "lsblk USB detection failed: %s",
                    exc,
                )

        for root in self._fallback_media_roots():
            if root.is_dir() and os.path.ismount(str(root)):
                candidates.append(root)

            try:
                children = list(
                    root.iterdir()
                )
            except Exception:
                continue

            for child in children:
                if child.is_dir():
                    candidates.append(child)

        seen = set()

        for candidate in candidates:
            try:
                candidate = candidate.resolve()
            except Exception:
                pass

            key = str(candidate)

            if key in seen:
                continue

            seen.add(key)

            ok, reason = self._usable_mount(
                candidate
            )

            if ok:
                if not quiet:
                    log.info(
                        "USB candidate accepted: %s",
                        candidate,
                    )
                return candidate

            log.debug(
                "USB candidate rejected: %s (%s)",
                candidate,
                reason,
            )

        if not quiet:
            log.warning(
                "No usable USB mount found. Candidates checked: %s",
                sorted(seen) or "none",
            )
        return None

    def usb_bag_dir(self, quiet=True):
        """Return writable bag folder on USB, or None."""
        usb = self.find_usb_mount(
            quiet=quiet
        )

        if usb is None:
            return None

        folder = (
            usb / config.USB_BAG_SUBDIR
        )

        try:
            folder.mkdir(
                parents=True,
                exist_ok=True,
            )
        except Exception as exc:
            if not quiet:
                log.warning(
                    "Cannot create USB folder %s: %s",
                    folder,
                    exc,
                )
            return None

        if not os.access(
            str(folder),
            os.W_OK,
        ):
            return None

        return folder

    def usb_ready_for_recording(self, quiet=True):
        """
        Lamp check: USB mounted, writable and with enough free space
        to start a recording. Returns (folder_or_None, reason).
        """
        folder = self.usb_bag_dir(
            quiet=quiet
        )

        if folder is None:
            return None, "no USB"

        need = cfg("USB_MIN_FREE_RECORD_MB", 2048)
        free = free_mb(folder)

        if free < need:
            return None, "USB almost full ({:.0f} MB free)".format(free)

        return folder, "ok"

    # --------------------------------------------------------
    # Destination
    # --------------------------------------------------------

    def choose_destination(self):
        """
        Called at START, right before rosbag starts.

        Returns:
            (folder, using_usb, fstype)
        """
        folder, reason = self.usb_ready_for_recording(
            quiet=False
        )

        if folder is not None:
            try:
                # Real write test: catches read-only / dying sticks.
                test = folder / ".jetson_write_test"

                with test.open("w") as handle:
                    handle.write("ok")
                    handle.flush()
                    os.fsync(handle.fileno())

                test.unlink()

                fstype = mount_fstype(folder)

                log.info(
                    "Recording destination: USB %s "
                    "(%s, free %.0f MB)",
                    folder,
                    fstype or "unknown fs",
                    free_mb(folder),
                )

                return folder, True, fstype

            except Exception as exc:
                reason = "write test failed: {}".format(exc)

        log.warning(
            "USB not usable (%s) -> LOCAL fallback %s",
            reason,
            self.local_bag_dir,
        )

        free, ok = self.check_local_space()

        if not ok:
            raise RuntimeError(
                "No USB and local storage almost full: "
                "{:.0f} MB free.".format(free / MB)
            )

        return (
            self.local_bag_dir,
            False,
            mount_fstype(self.local_bag_dir),
        )

    # --------------------------------------------------------
    # Naming
    # --------------------------------------------------------

    @staticmethod
    def _highest_counter(folder):
        highest = 0

        regex = re.compile(
            r"^rosbag_(\d+)(?:_\d+)?\.bag$"
        )

        try:
            for path in folder.glob("rosbag_*.bag"):
                match = regex.match(
                    path.name
                )

                if match:
                    highest = max(
                        highest,
                        int(
                            match.group(1)
                        ),
                    )
        except Exception:
            pass

        return highest

    def _read_saved_counter(self):
        try:
            return int(
                self.counter_file.read_text().strip()
            )
        except Exception:
            return 0

    def _next_counter(self, destination):
        folders = [
            destination,
            self.local_bag_dir,
            self.copied_dir,
        ]

        usb_dir = self.usb_bag_dir(
            quiet=True
        )

        if usb_dir is not None:
            folders.append(usb_dir)

        highest = self._read_saved_counter()

        for folder in folders:
            highest = max(
                highest,
                self._highest_counter(folder),
            )

        number = highest + 1

        try:
            self.counter_file.write_text(
                "{}\n".format(number)
            )
        except Exception:
            pass

        return number

    @staticmethod
    def _taken(path):
        """True if path (or its .active / first split part) exists."""
        split0 = path.parent / "{}_0{}".format(
            path.stem,
            path.suffix,
        )

        for item in (
            path,
            Path(str(path) + ".active"),
            split0,
            Path(str(split0) + ".active"),
        ):
            if item.exists():
                return True

        return False

    @classmethod
    def unique_path(cls, path):
        if not cls._taken(path):
            return path

        index = 2

        while True:
            candidate = (
                path.parent
                / "{}-{}{}".format(
                    path.stem,
                    index,
                    path.suffix,
                )
            )

            if not cls._taken(candidate):
                return candidate

            index += 1

    def filename(self, destination, gps_epoch):
        if gps_epoch is not None:
            utc_dt = datetime.fromtimestamp(
                float(gps_epoch),
                tz=timezone.utc,
            )

            local_dt = (
                utc_dt
                + timedelta(
                    hours=(
                        config
                        .GPS_FILENAME_TIMEZONE_OFFSET_HOURS
                    )
                )
            )

            return (
                local_dt.strftime(
                    "%Y-%m-%d_%H-%M-%S"
                )
                + "-rosbag.bag"
            )

        return "rosbag_{}.bag".format(
            self._next_counter(destination)
        )

    def prepare_recording(self, gps_epoch):
        """
        Select destination + filename before rosbag starts.

        Returns dict:
            bag_base   path given to rosbag -O
            final_bag  expected <bag_base>.bag (without split)
            using_usb  True if recording directly to USB
            folder     destination folder
            split_mb   >0 if rosbag must split (FAT32 4 GB limit)
        """
        folder, using_usb, fstype = (
            self.choose_destination()
        )

        split_mb = 0

        if (
            using_usb
            and (fstype or "").lower() in FAT_TYPES
        ):
            split_mb = int(
                cfg("ROSBAG_FAT32_SPLIT_MB", 3800)
            )
            log.warning(
                "USB is FAT32 (4 GB file limit): rosbag will split "
                "every %d MB. Format the stick as exFAT/ext4 to "
                "get one file per recording.",
                split_mb,
            )

        final_bag = self.unique_path(
            folder
            / self.filename(folder, gps_epoch)
        )

        return {
            "bag_base": final_bag.with_suffix(""),
            "final_bag": final_bag,
            "using_usb": using_usb,
            "folder": folder,
            "split_mb": split_mb,
        }

    @staticmethod
    def sync():
        try:
            subprocess.run(
                ["sync"],
                timeout=60.0,
            )
        except Exception:
            pass