#!/usr/bin/env python3
"""Driver for the WS2812 status LEDs on the KA2, sent over SPI.

A WS2812 has one self-clocked data line, not an SPI bus. Only MOSI is wired to the strip:
at 8 MHz each SPI byte lasts 1 us, so every WS2812 bit is sent as one SPI byte,
0xC0 (250 ns high) for a 0 and 0xFC (750 ns high) for a 1. The whole frame goes out in
one DMA transfer, so scheduling jitter can't break the timing.

Framing matches Kommu's WS2812 driver, so the LEDs get the same bytes.
"""
import argparse
import colorsys

import spidev

RGB = tuple[int, int, int]

SPI_BUS = 3
SPI_DEVICE = 0
SPI_SPEED_HZ = 8_000_000
NUM_LEDS = 6

BIT0 = 0xC0
BIT1 = 0xFC
RESET_BYTES = 280  # the line held low for >= 280 us latches the frame
GAP_BYTES = 8  # idle low between LEDs, as in Kommu's driver

# one color byte -> 8 SPI bytes, MSB first
_ENCODED = [bytes(BIT1 if (value << i) & 0x80 else BIT0 for i in range(8)) for value in range(256)]
_RESET = bytes(RESET_BYTES)
_GAP = bytes(GAP_BYTES)


def encode_frame(colors: list[RGB], brightness: int = 255) -> bytes:
  """Encode colors as one SPI frame. The strip takes each LED's channels in GRB order."""
  brightness = max(0, min(255, brightness))
  frame = bytearray(_RESET)
  for r, g, b in colors:
    for channel in (g, r, b):
      frame += _ENCODED[channel * brightness // 255]
    frame += _GAP
  return bytes(frame)


def rainbow(num_leds: int, phase: float = 0.0) -> list[RGB]:
  """A full hue wheel spread over the strip, rotated by phase (0..1)."""
  colors = []
  for i in range(num_leds):
    r, g, b = colorsys.hsv_to_rgb((phase + i / num_leds) % 1.0, 1.0, 1.0)
    colors.append((int(r * 255), int(g * 255), int(b * 255)))
  return colors


class WS2812:
  def __init__(self, bus: int = SPI_BUS, device: int = SPI_DEVICE, num_leds: int = NUM_LEDS, speed_hz: int = SPI_SPEED_HZ):
    self.num_leds = num_leds
    self.spi = spidev.SpiDev()
    self.spi.open(bus, device)
    self.spi.mode = 0
    self.spi.bits_per_word = 8
    self.spi.max_speed_hz = speed_hz
    self.last_frame: bytes | None = None

  def write(self, colors: list[RGB], brightness: int = 255) -> None:
    """Show one color per LED. A frame identical to the last one is not resent."""
    assert len(colors) == self.num_leds, f"expected {self.num_leds} colors, got {len(colors)}"
    frame = encode_frame(colors, brightness)
    if frame != self.last_frame:
      self.spi.writebytes2(frame)
      self.last_frame = frame

  def fill(self, color: RGB, brightness: int = 255) -> None:
    self.write([color] * self.num_leds, brightness)

  def off(self) -> None:
    self.fill((0, 0, 0))

  def close(self) -> None:
    self.spi.close()


def parse_hex(color: str) -> RGB:
  value = int(color.removeprefix("#"), 16)
  return (value >> 16) & 0xFF, (value >> 8) & 0xFF, value & 0xFF


def main() -> None:
  common = argparse.ArgumentParser(add_help=False)
  common.add_argument("--brightness", type=int, default=255, help="0-255")
  parser = argparse.ArgumentParser(description="Set the KA2 status LEDs")
  sub = parser.add_subparsers(dest="cmd", required=True)
  sub.add_parser("solid", parents=[common]).add_argument("color", help="RGB hex, e.g. ff0000")
  sub.add_parser("rainbow", parents=[common])
  sub.add_parser("off")
  args = parser.parse_args()

  leds = WS2812()
  if args.cmd == "solid":
    leds.fill(parse_hex(args.color), args.brightness)
  elif args.cmd == "rainbow":
    leds.write(rainbow(leds.num_leds), args.brightness)
  else:
    leds.off()
  leds.close()


if __name__ == "__main__":
  main()
