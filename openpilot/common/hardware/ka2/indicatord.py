#!/usr/bin/env python3
"""indicatord: shows the driving state on the KA2's WS2812 status LEDs.

Ported from bukapilot (MIT, github.com/kommuai/bukapilot).

  GREEN solid:  engaged with no alert, or an enable event
  RED blink:    immediateDisable while engaged (take over now)
  RED solid:    immediateDisable while disengaged, or a critical permanent alert
  ORANGE blink: softDisable, userDisable or warning while engaged; warning while disengaged
  ORANGE solid: noEntry, softDisable while disengaged, or a degraded permanent alert
  BLUE solid:   startup, userDisable while disengaged, other permanent alerts, everything else
  YELLOW solid: selfdriveState not received (openpilot not running)
  rainbow:      AGNOS update being downloaded and installed

The brightness follows cabin light, read from the driver camera exposure when the state changes.
"""
import time
from typing import NamedTuple

import openpilot.cereal.messaging as messaging
from openpilot.common.params import Params
from openpilot.common.realtime import Ratekeeper
from openpilot.common.hardware.ka2.ws2812 import RGB, WS2812, rainbow

# The strip is GRB, which ws2812 handles; these are plain RGB values.
GREEN = (0x00, 0xFF, 0x00)
RED = (0xFF, 0x00, 0x00)
ORANGE = (0xFF, 0x25, 0x00)
YELLOW = (0xDD, 0x88, 0x00)
BLUE = (0x00, 0x00, 0xFF)

RATE_HZ = 20
BLINK_PERIOD = 0.2  # s, one on-off cycle
RAINBOW_SPEED = 0.25  # hue turns per second
RAINBOW_BRIGHTNESS = 200
NOT_RUNNING_BRIGHTNESS = 200
BRIGHTNESS_MIN, BRIGHTNESS_MAX = 50, 200
INTEG_LINES_MIN, INTEG_LINES_MAX = 100, 892  # driver camera exposure, bright cabin to dark
SELFDRIVE_TIMEOUT = 1.0  # s without selfdriveState before showing not running
AGNOS_UPDATE_STATE_PREFIX = "download and install OS "

# permanent alerts, matched by substring of the lowercased event name
CRITICAL_EVENTS = ("malfunction", "faulted", "error", "overheat", "outofspace", "relay", "accfaulted", "steerunavailable",
                   "canerror", "canbus", "vehiclesensors", "sensorinvalid", "calibrationinvalid")
DEGRADED_EVENTS = ("dashcam", "calibration", "locationd", "paramsd", "unrecognized", "cameraframerate", "fan")
# informational alerts that keep the current LED state
IGNORED_ALERTS = ("personalitychanged/warning",)


class LEDState(NamedTuple):
  color: RGB
  blink: bool = False


NOT_RUNNING = LEDState(YELLOW)


def classify(alert_type: str, active: bool) -> LEDState:
  """Map selfdriveState.alertType ("eventName/eventType") and engagement to an LED state."""
  event_name, _, event_type = alert_type.strip().lower().partition("/")

  if "startup" in event_name:
    return LEDState(BLUE)
  if event_type == "enable":
    return LEDState(GREEN)

  if active:
    if event_type == "immediatedisable":
      return LEDState(RED, blink=True)
    if event_type in ("softdisable", "userdisable", "warning"):
      return LEDState(ORANGE, blink=True)
    return LEDState(GREEN)

  if event_type == "immediatedisable":
    return LEDState(RED)
  if event_type in ("noentry", "softdisable"):
    return LEDState(ORANGE)
  if event_type == "warning":
    return LEDState(ORANGE, blink=True)
  if event_type == "permanent":
    if any(e in event_name for e in CRITICAL_EVENTS):
      return LEDState(RED)
    if any(e in event_name for e in DEGRADED_EVENTS):
      return LEDState(ORANGE)
  return LEDState(BLUE)


def brightness_from_integ_lines(integ_lines: int) -> int:
  """Dimmer LEDs in a dark cabin, where the driver camera exposes longer."""
  t = min(max((integ_lines - INTEG_LINES_MIN) / (INTEG_LINES_MAX - INTEG_LINES_MIN), 0.0), 1.0)
  return round(BRIGHTNESS_MAX - t * (BRIGHTNESS_MAX - BRIGHTNESS_MIN))


def main() -> None:
  params = Params()
  sm = messaging.SubMaster(['selfdriveState', 'cabinCameraState'])
  leds = WS2812()
  rk = Ratekeeper(RATE_HZ, print_delay_threshold=None)

  state = NOT_RUNNING
  brightness = NOT_RUNNING_BRIGHTNESS
  state_start = time.monotonic()
  integ_lines = (INTEG_LINES_MIN + INTEG_LINES_MAX) // 2
  updating_agnos = False

  try:
    while True:
      sm.update(0)
      now = time.monotonic()

      if sm.updated['cabinCameraState']:
        integ_lines = sm['cabinCameraState'].integLines
      if sm.frame % (RATE_HZ // 2) == 0:
        updating_agnos = (params.get("UpdaterState") or "").startswith(AGNOS_UPDATE_STATE_PREFIX)

      new_state = state
      if now - sm.recv_time['selfdriveState'] > SELFDRIVE_TIMEOUT:
        new_state = NOT_RUNNING
      elif sm.updated['selfdriveState']:
        ss = sm['selfdriveState']
        if ss.alertType.lower() not in IGNORED_ALERTS:
          new_state = classify(ss.alertType, ss.active)

      if new_state != state:
        state = new_state
        brightness = NOT_RUNNING_BRIGHTNESS if state == NOT_RUNNING else brightness_from_integ_lines(integ_lines)
        state_start = now

      if updating_agnos:
        leds.write(rainbow(leds.num_leds, now * RAINBOW_SPEED), RAINBOW_BRIGHTNESS)
      elif state.blink and (now - state_start) % BLINK_PERIOD >= BLINK_PERIOD / 2:
        leds.off()
      else:
        leds.fill(state.color, brightness)

      rk.keep_time()
  finally:
    # don't leave a stale state showing once nothing is updating the LEDs
    leds.off()
    leds.close()


if __name__ == "__main__":
  main()
