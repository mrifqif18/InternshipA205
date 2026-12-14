#!/usr/bin/env python3
import json
import math
import time
from pathlib import Path
import config


# 2000-01-01 UTC. Anything older is not a real GNSS date.
MIN_VALID_EPOCH = 946684800


class GPSStatus:
    def __init__(self, status_file=None):
        self.status_file = Path(status_file or config.GPS_STATUS_FILE)

    def read(self):
        try:
            with self.status_file.open("r") as handle:
                return json.load(handle)
        except Exception:
            return None

    @staticmethod
    def _valid_coordinate(value):
        try:
            return math.isfinite(float(value))
        except (TypeError, ValueError):
            return False

    def is_ready(self):
        """GPS READY = recent valid position fix only."""
        data = self.read()
        if not data:
            return False

        if not bool(data.get("fix_valid", False)):
            return False

        try:
            fix_quality = int(data.get("fix_quality", 0) or 0)
        except Exception:
            return False

        if fix_quality <= 0:
            return False

        if not self._valid_coordinate(data.get("latitude")):
            return False
        if not self._valid_coordinate(data.get("longitude")):
            return False

        last_fix = data.get("last_fix_pc_time")
        if last_fix is None:
            return False

        try:
            fix_age = time.time() - float(last_fix)
        except Exception:
            return False

        return 0.0 <= fix_age <= float(config.GPS_DATA_MAX_AGE_SECONDS)

    # --------------------------------------------------------
    # GNSS UTC time
    # --------------------------------------------------------

    def _time_fields(self, data):
        """
        Return (epoch, age_seconds, reason).
        epoch/age are None when unusable; reason explains why.
        """
        if not data:
            return None, None, "status file missing/unreadable ({})".format(
                self.status_file
            )

        raw_epoch = data.get("gps_epoch_utc")
        last_time = data.get("last_time_pc_time")

        if raw_epoch is None:
            return None, None, (
                "gps_epoch_utc missing: publisher has no UTC date+time "
                "(F9P must output RMC or ZDA, GGA has no date)"
            )

        if last_time is None:
            return None, None, "last_time_pc_time missing"

        try:
            epoch = float(raw_epoch)
            age = time.time() - float(last_time)
        except Exception:
            return None, None, "gps_epoch_utc not numeric: {!r}".format(
                raw_epoch
            )

        if epoch < MIN_VALID_EPOCH:
            return None, None, "gps_epoch_utc too small ({}) - no date".format(
                epoch
            )

        if age < 0.0:
            return None, None, "last_time_pc_time is in the future"

        return epoch, age, "ok"

    def time_is_ready(self):
        """GNSS UTC time health; does not control READY lamp."""
        epoch, age, _ = self._time_fields(self.read())

        if epoch is None:
            return False

        return age <= float(config.GPS_DATA_MAX_AGE_SECONDS)

    def gps_epoch(self):
        """
        Return GNSS UTC time for bag naming, or None if unavailable.

        The last GNSS time may be a little old (NMEA time sentence at a
        low rate, publisher hiccup). For a filename that is fine: the
        current time is extrapolated with the elapsed seconds, as long
        as the sample is not older than GPS_TIME_NAMING_MAX_AGE_SECONDS.
        """
        epoch, age, _ = self._time_fields(self.read())

        if epoch is None:
            return None

        max_age = float(
            getattr(config, "GPS_TIME_NAMING_MAX_AGE_SECONDS", 600.0)
        )

        if age > max_age:
            return None

        return epoch + age

    def time_diagnosis(self):
        """Human-readable reason why gps_epoch() is or is not available."""
        epoch, age, reason = self._time_fields(self.read())

        if epoch is None:
            return reason

        max_age = float(
            getattr(config, "GPS_TIME_NAMING_MAX_AGE_SECONDS", 600.0)
        )

        if age > max_age:
            return "GNSS time too old ({:.0f} s > {:.0f} s)".format(
                age, max_age
            )

        return "ok (GNSS time sample {:.1f} s old)".format(age)

    def summary(self):
        data = self.read() or {}
        result = dict(data)
        result["ready"] = self.is_ready()
        result["time_ready"] = self.time_is_ready()
        result["time_diag"] = self.time_diagnosis()
        return result


def main():
    monitor = GPSStatus()
    try:
        while True:
            data = monitor.summary()
            print(
                "GPS_READY={} TIME_READY={} PORT={} FIX={} SAT={} "
                "LAT={} LON={} GPS_EPOCH={} | TIME: {}".format(
                    data.get("ready"),
                    data.get("time_ready"),
                    data.get("port"),
                    data.get("fix_quality"),
                    data.get("satellites"),
                    data.get("latitude"),
                    data.get("longitude"),
                    data.get("gps_epoch_utc"),
                    data.get("time_diag"),
                ),
                flush=True,
            )
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()