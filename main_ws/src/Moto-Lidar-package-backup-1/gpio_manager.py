#!/usr/bin/env python3
"""GPIO input and 12 V pilot-relay output control."""

import Jetson.GPIO as GPIO
import config


class GPIOManager:
    def __init__(self):
        self.relay_on_level = (
            GPIO.LOW
            if config.RELAY_ON_IS_LOW
            else GPIO.HIGH
        )

    def _pilot_level(self, on):
        if config.PILOT_RELAY_ACTIVE_LOW:
            return GPIO.LOW if on else GPIO.HIGH
        return GPIO.HIGH if on else GPIO.LOW

    def setup(self):
        GPIO.setwarnings(True)
        GPIO.setmode(GPIO.BOARD)

        GPIO.setup(
            config.RELAY_INPUT_PIN,
            GPIO.IN,
        )

        off = self._pilot_level(False)

        GPIO.setup(
            config.LED_READY_PIN,
            GPIO.OUT,
            initial=off,
        )
        GPIO.setup(
            config.LED_RECORD_PIN,
            GPIO.OUT,
            initial=off,
        )
        GPIO.setup(
            config.LED_SAVE_PIN,
            GPIO.OUT,
            initial=off,
        )

        self.all_off()

    def cleanup(self):
        try:
            self.all_off()
        finally:
            GPIO.cleanup()

    def raw_relay_level(self):
        return GPIO.input(
            config.RELAY_INPUT_PIN
        )

    def relay_is_on(self):
        return (
            self.raw_relay_level()
            == self.relay_on_level
        )

    def _set(self, pin, on):
        GPIO.output(
            pin,
            self._pilot_level(on),
        )

    def set_lamps(
        self,
        ready=False,
        record=False,
        save_error=False,
    ):
        self._set(
            config.LED_READY_PIN,
            ready,
        )
        self._set(
            config.LED_RECORD_PIN,
            record,
        )
        self._set(
            config.LED_SAVE_PIN,
            save_error,
        )

    # State 1: GPS available.
    def show_ready(self):
        self.set_lamps(
            ready=True,
            record=False,
            save_error=False,
        )

    # State 1: GPS unavailable / system error.
    def show_error(self):
        self.set_lamps(
            ready=False,
            record=False,
            save_error=True,
        )

    # State 2.
    def show_recording(self):
        self.set_lamps(
            ready=False,
            record=True,
            save_error=False,
        )

    # State 3: READY + RECORD together.
    def show_saving(self):
        self.set_lamps(
            ready=True,
            record=True,
            save_error=False,
        )

    def all_off(self):
        self.set_lamps(
            ready=False,
            record=False,
            save_error=False,
        )
