#!/usr/bin/env python3
"""
Standalone Jetson Nano GPIO test.

Tests:
- Wireless relay input on BOARD pin 18
- READY pilot relay on BOARD pin 12
- RECORD pilot relay on BOARD pin 16
- SAVE/ERROR pilot relay on BOARD pin 22
"""

import time
import Jetson.GPIO as GPIO

GPIO.setwarnings(True)
GPIO.setmode(GPIO.BOARD)

RELAY_INPUT_PIN = 7

LED_READY_PIN = 22
LED_RECORD_PIN = 16
LED_SAVE_PIN = 40

RELAY_INPUT_ACTIVE_LOW = True
LED_RELAY_ACTIVE_LOW = True

LED_TEST_TIME = 2.0
POLL_INTERVAL = 0.10

def set_output(pin, on):
    if LED_RELAY_ACTIVE_LOW:
        GPIO.output(pin, GPIO.LOW if on else GPIO.HIGH)
    else:
        GPIO.output(pin, GPIO.HIGH if on else GPIO.LOW)


def all_off():
    set_output(LED_READY_PIN, False)
    set_output(LED_RECORD_PIN, False)
    set_output(LED_SAVE_PIN, False)


def relay_input_is_on():
    level = GPIO.input(RELAY_INPUT_PIN)

    if RELAY_INPUT_ACTIVE_LOW:
        return level == GPIO.LOW

    return level == GPIO.HIGH


def test_output(name, pin):
    print("\nTesting {} on BOARD pin {}".format(name, pin))
    set_output(pin, True)
    print("ON")
    time.sleep(LED_TEST_TIME)

    set_output(pin, False)
    print("OFF")
    time.sleep(0.5)

def main():
    print("Jetson Nano GPIO test")
    print("---------------------")
    print("BOARD 18 = wireless relay input")
    print("BOARD 12 = READY pilot")
    print("BOARD 16 = RECORD pilot")
    print("BOARD 22 = SAVE/ERROR pilot")

    input_off_level = GPIO.HIGH if RELAY_INPUT_ACTIVE_LOW else GPIO.LOW
    output_off_level = GPIO.HIGH if LED_RELAY_ACTIVE_LOW else GPIO.LOW

    GPIO.setup(RELAY_INPUT_PIN, GPIO.IN)

    GPIO.setup(
        LED_READY_PIN,
        GPIO.OUT,
        initial=output_off_level,
    )
    GPIO.setup(
        LED_RECORD_PIN,
        GPIO.OUT,
        initial=output_off_level,
    )
    GPIO.setup(
        LED_SAVE_PIN,
        GPIO.OUT,
        initial=output_off_level,
    )

    try:
        all_off()

        print("\n=== OUTPUT RELAY TEST ===")
        test_output("READY", LED_READY_PIN)
        test_output("RECORD", LED_RECORD_PIN)
        test_output("SAVE/ERROR", LED_SAVE_PIN)

        print("\nTesting all three outputs together...")
        set_output(LED_READY_PIN, True)
        set_output(LED_RECORD_PIN, True)
        set_output(LED_SAVE_PIN, True)
        time.sleep(LED_TEST_TIME)
        all_off()

        print("\n=== WIRELESS RELAY INPUT TEST ===")
        print("Toggle your wireless relay ON/OFF.")
        print("READY pilot = input OFF")
        print("RECORD pilot = input ON")
        print("Press Ctrl+C to exit.\n")

        previous = None

        while True:
            current = relay_input_is_on()
            raw = GPIO.input(RELAY_INPUT_PIN)

            # print(raw)
            if current != previous:
                # raw = GPIO.input(RELAY_INPUT_PIN)

                print(
                    "Wireless relay: {} | raw GPIO={}".format(
                        "ON" if current else "OFF",
                        raw,
                    )
                )

                set_output(LED_READY_PIN, not current)
                set_output(LED_RECORD_PIN, current)
                set_output(LED_SAVE_PIN, False)

                previous = current

            time.sleep(POLL_INTERVAL)

    except KeyboardInterrupt:
        print("\nStopped.")

    finally:
        all_off()
        GPIO.cleanup()
        print("All outputs OFF and GPIO cleaned up.")


if __name__ == "__main__":
    main()