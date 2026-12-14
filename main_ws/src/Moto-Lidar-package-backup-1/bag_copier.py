#!/usr/bin/env python3
"""
Background copier: local finished bags -> USB stick.

Safety rules
------------
- The local bag is the master copy. It is deleted (or moved to
  LOCAL_BAG_DIR/copied) ONLY after the USB copy is:
    1. written to "<name>.bag.part",
    2. fsync'ed,
    3. size-checked,
    4. SHA-256 verified by re-reading it from the USB device
       (optional, COPY_VERIFY_SHA256),
    5. renamed to "<name>.bag" and synced.
- If the USB stick is pulled at any moment, the .part file is
  discarded and the copy restarts the next time a USB is mounted.
- Copying pauses while recording, so it never competes with rosbag
  for disk bandwidth. Recording always has priority.
- Bags left from previous boots are copied automatically.
"""

import hashlib
import logging
import os
import shutil
import threading
import time

import config


log = logging.getLogger(
    "jetson-recorder"
)

MB = 1024 * 1024


def cfg(name, default):
    return getattr(config, name, default)


class _Aborted(Exception):
    pass


class BagCopier(object):
    def __init__(self, storage):
        self.storage = storage

        self._stop = threading.Event()
        self._paused = threading.Event()
        self._wake = threading.Event()

        # Set = not copying.
        self._idle = threading.Event()
        self._idle.set()

        self._thread = None
        self._usb_present = None
        self._space_warned = set()
        self._active_warned = False

        self.chunk = int(
            cfg("COPY_CHUNK_MB", 4) * MB
        )
        self.verify = bool(
            cfg("COPY_VERIFY_SHA256", True)
        )
        self.delete_local = bool(
            cfg("DELETE_LOCAL_AFTER_COPY", True)
        )
        self.poll = float(
            cfg("COPY_POLL_INTERVAL", 3.0)
        )

    # --------------------------------------------------------
    # Control (called from main thread)
    # --------------------------------------------------------

    def start(self):
        if self._thread is not None:
            return

        self._thread = threading.Thread(
            target=self._run,
            name="bag-copier",
            daemon=True,
        )
        self._thread.start()
        log.info(
            "Bag copier started (verify=%s, delete_local=%s).",
            self.verify,
            self.delete_local,
        )

    def stop(self, timeout=15.0):
        self._stop.set()
        self._wake.set()

        if self._thread is not None:
            self._thread.join(timeout)

    def pause(self, timeout=10.0):
        """Stop copying (e.g. before recording). Returns True if idle."""
        self._paused.set()
        self._wake.set()
        return self._idle.wait(timeout)

    def resume(self):
        self._paused.clear()
        self._wake.set()

    @property
    def is_copying(self):
        return not self._idle.is_set()

    # --------------------------------------------------------
    # Thread
    # --------------------------------------------------------

    def _run(self):
        while not self._stop.is_set():
            if not self._paused.is_set():
                try:
                    self._cycle()
                except Exception:
                    log.exception(
                        "Bag copier cycle error."
                    )

            self._wake.wait(self.poll)
            self._wake.clear()

    def _check_abort(self):
        if (
            self._stop.is_set()
            or self._paused.is_set()
        ):
            raise _Aborted()

    def _cycle(self):
        if not self._active_warned:
            leftovers = self.storage.leftover_active_bags()

            if leftovers:
                log.warning(
                    "Unfinished bags found (not copied, run "
                    "'rosbag reindex' manually): %s",
                    [p.name for p in leftovers],
                )
            self._active_warned = True

        pending = self.storage.pending_bags()

        if not pending:
            return

        usb_dir = self.storage.usb_bag_dir(
            quiet=True
        )

        present = usb_dir is not None

        if present != self._usb_present:
            if present:
                log.info(
                    "USB detected: %s (%d bag(s) pending).",
                    usb_dir,
                    len(pending),
                )
            else:
                log.info(
                    "USB not available. %d bag(s) waiting locally.",
                    len(pending),
                )
            self._usb_present = present

        if not present:
            return

        self._idle.clear()

        try:
            for src in pending:
                self._check_abort()

                try:
                    self._copy_one(
                        src,
                        usb_dir,
                    )
                except _Aborted:
                    raise
                except Exception as exc:
                    # Typical cause: USB pulled out.
                    log.warning(
                        "Copy of %s failed (%s). "
                        "Local file kept, will retry.",
                        src.name,
                        exc,
                    )
                    self._usb_present = None
                    return

        except _Aborted:
            log.info(
                "Copy paused (recording or shutdown). "
                "Will resume later."
            )

        finally:
            self._idle.set()

    # --------------------------------------------------------
    # Copy one bag
    # --------------------------------------------------------

    def _sha256(self, path, drop_cache=False):
        digest = hashlib.sha256()

        with path.open("rb") as handle:
            if drop_cache:
                # Force reading from the USB device, not page cache.
                try:
                    os.posix_fadvise(
                        handle.fileno(),
                        0,
                        0,
                        os.POSIX_FADV_DONTNEED,
                    )
                except Exception:
                    pass

            while True:
                self._check_abort()
                buf = handle.read(self.chunk)

                if not buf:
                    break

                digest.update(buf)

        return digest.hexdigest()

    @staticmethod
    def _fsync_dir(folder):
        try:
            fd = os.open(
                str(folder),
                os.O_RDONLY,
            )
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except Exception:
            # vfat/exfat may not support directory fsync.
            pass

    def _finish_local(self, src):
        if self.delete_local:
            src.unlink()
            log.info(
                "Local copy deleted: %s",
                src.name,
            )
            return

        self.storage.copied_dir.mkdir(
            parents=True,
            exist_ok=True,
        )
        target = self.storage.unique_path(
            self.storage.copied_dir / src.name
        )
        shutil.move(
            str(src),
            str(target),
        )
        log.info(
            "Local copy moved to: %s",
            target,
        )

    def _copy_one(self, src, usb_dir):
        size = src.stat().st_size

        free = shutil.disk_usage(
            str(usb_dir)
        ).free

        margin = (
            cfg("USB_FREE_SPACE_MARGIN_MB", 500)
            * MB
        )

        if free < size + margin:
            if src.name not in self._space_warned:
                log.warning(
                    "USB full: %s needs %.0f MB, USB has %.0f MB "
                    "free (margin %.0f MB). Kept locally.",
                    src.name,
                    size / MB,
                    free / MB,
                    margin / MB,
                )
                self._space_warned.add(src.name)
            return

        dst = usb_dir / src.name

        # Already copied earlier (e.g. power lost before local delete)?
        if dst.exists():
            same = dst.stat().st_size == size

            if same and self.verify:
                same = (
                    self._sha256(dst, drop_cache=True)
                    == self._sha256(src)
                )

            if same:
                log.info(
                    "Already on USB: %s",
                    dst,
                )
                self._finish_local(src)
                return

            dst = self.storage.unique_path(dst)

        part = dst.with_name(
            dst.name + ".part"
        )

        log.info(
            "COPY START: %s -> %s (%.0f MB)",
            src.name,
            dst,
            size / MB,
        )

        started = time.monotonic()
        src_digest = (
            hashlib.sha256()
            if self.verify
            else None
        )

        try:
            with src.open("rb") as fin, part.open("wb") as fout:
                while True:
                    self._check_abort()
                    buf = fin.read(self.chunk)

                    if not buf:
                        break

                    fout.write(buf)

                    if src_digest is not None:
                        src_digest.update(buf)

                fout.flush()
                os.fsync(fout.fileno())

            copied = part.stat().st_size

            if copied != size:
                raise IOError(
                    "size mismatch {} != {}".format(
                        copied,
                        size,
                    )
                )

            if src_digest is not None:
                usb_hash = self._sha256(
                    part,
                    drop_cache=True,
                )

                if usb_hash != src_digest.hexdigest():
                    raise IOError(
                        "SHA-256 mismatch after copy"
                    )

            os.rename(
                str(part),
                str(dst),
            )
            self._fsync_dir(usb_dir)
            os.sync()

        except BaseException:
            try:
                if part.exists():
                    part.unlink()
            except Exception:
                pass
            raise

        elapsed = max(
            time.monotonic() - started,
            0.001,
        )

        log.info(
            "COPY OK: %s (%.0f MB in %.0f s, %.1f MB/s%s)",
            dst,
            size / MB,
            elapsed,
            size / MB / elapsed,
            ", verified" if self.verify else "",
        )

        self._finish_local(src)