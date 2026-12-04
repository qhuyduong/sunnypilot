#!/usr/bin/env python3
# Ported from bukapilot (MIT, github.com/kommuai/bukapilot).
# The SD card and cellular helpers come from bukapilot's Ka2 hardware class; they are kept local
# here because sunnypilot's HardwareKa2 is intentionally minimal (no SD/modem management).
import json
import os
import subprocess
import threading
import time

from openpilot.cereal import log
from openpilot.common.hardware import HARDWARE
from openpilot.common.hardware.hw import Paths
from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog

# Rate limit interval to avoid hammering lsblk/mmcli
QUERY_INTERVAL = 2.0

SD_CARD_DEVICE = "/dev/mmcblk1"

NetworkType = log.DeviceState.NetworkType
NETWORK_TYPES = {
  NetworkType.none:     "Offline",
  NetworkType.wifi:     "Wi-Fi",
  NetworkType.ethernet: "Ethernet",
  NetworkType.cell2G:   "2G",
  NetworkType.cell3G:   "3G",
  NetworkType.cell4G:   "4G",
  NetworkType.cell5G:   "5G",
}

# ModemManager states that are still settling
MODEM_TRANSIENT_STATES = {"unknown", "initializing", "initialising", "enabling", "enabled", "searching", "connecting", "disconnecting"}

params = Params()


def _run_json(cmd: list[str], timeout: float = 5) -> dict:
  try:
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False).stdout
    return json.loads(out) if out.strip() else {}
  except (OSError, subprocess.SubprocessError, ValueError):
    return {}


def _cellular_summary() -> str:
  """Short SIM/modem status for the app, from ModemManager (simplified from bukapilot's Ka2)."""
  modems = _run_json(["mmcli", "-L", "-J"]).get("modem-list") or []
  if not modems:
    return "Modem unavailable"
  modem_id = str(modems[0]).rsplit("/", 1)[-1]
  modem = _run_json(["mmcli", "-m", modem_id, "-J"]).get("modem") or {}
  generic = modem.get("generic") or {}
  state = str(generic.get("state", "unknown")).lower()
  reason = str(generic.get("state-failed-reason", "")).lower()
  reg_state = str((modem.get("3gpp") or {}).get("registration-state", "")).lower()

  if state in MODEM_TRANSIENT_STATES:
    return "SIM not ready"
  if state == "failed":
    return "SIM not inserted" if "sim-missing" in reason else "Modem error"
  if state == "locked":
    return "SIM locked"
  if state in ("disabled", "disabling"):
    return "Modem disabled"
  if reg_state == "denied":
    return "SIM rejected"
  if state == "registered":
    return "Registered, not active"
  if state == "connected":
    return "Connected"
  return "SIM Not Ready"


class HardwareHelper:
  # Provides a self-contained cache with refresh loop to ensure values stay current
  def __init__(self):
    self._lock = threading.Lock()
    self._sd_lock = threading.Lock()
    self._sd_formatting = False
    self._cached_network_type = NetworkType.none
    self._cached_sim_status = "Unknown"
    self._cached_sd_status = None
    self._last_sd_format_time = 0
    threading.Thread(target=self._refresh_loop, daemon=True).start()

  def _refresh_loop(self) -> None:
    while True:
      try:
        nt = HARDWARE.get_network_type()
      except Exception:
        nt = NetworkType.none
      try:
        sim = _cellular_summary()
      except Exception:
        sim = "Unknown"
      try:
        sd = self._sd_status()
      except Exception:
        sd = None
      with self._lock:
        self._cached_network_type = nt
        self._cached_sim_status = sim
        self._cached_sd_status = sd
      time.sleep(QUERY_INTERVAL)

  def get_network_type(self) -> str:
    with self._lock:
      return NETWORK_TYPES.get(self._cached_network_type, "Unknown")

  def get_sim_status(self) -> str:
    with self._lock:
      return self._cached_sim_status

  def get_sd_status(self) -> str | None:
    if self.is_sd_formatting():
      return "Formatting SD card"
    with self._lock:
      return self._cached_sd_status

  # *** SD card (from bukapilot Ka2) ***

  @staticmethod
  def _sd_inserted() -> bool:
    try:
      out = subprocess.run(["lsblk", "-d", "-n", "-o", "NAME"], capture_output=True, text=True).stdout.strip()
      return SD_CARD_DEVICE.rsplit("/", 1)[-1] in out.splitlines()
    except Exception:
      return False

  def _sd_status(self) -> str | None:
    """None when the SD card is usable, otherwise a short status string for the app."""
    nf = "SD card not formatted"
    try:
      if self.is_sd_formatting():
        return "Formatting SD card"
      if not self._sd_inserted():
        return "SD card not inserted"
      if subprocess.run(["pgrep", "-x", "mkfs.ext4"], check=False, capture_output=True).returncode == 0:
        return "Formatting SD card"
      if not (out := subprocess.run(["lsblk", "-n", "-r", "-o", "NAME,TYPE", SD_CARD_DEVICE],
                                    capture_output=True, text=True).stdout.splitlines()):
        return nf
      parts = [line.split()[0] for line in out if "part" in line]
      if len(parts) != 1 or subprocess.run(["blkid", "-o", "value", "-s", "TYPE", f"/dev/{parts[0]}"],
                                           capture_output=True, text=True).stdout.strip() != "ext4":
        return nf
      return None
    except Exception:
      return nf

  def is_sd_formatting(self) -> bool:
    with self._sd_lock:
      return self._sd_formatting

  def format_sd(self) -> bool:
    if (now := time.monotonic()) - self._last_sd_format_time < QUERY_INTERVAL:
      return False
    self._last_sd_format_time = now
    try:
      if (st := self._sd_status()) is not None and ("not inserted" in st.lower() or "formatting" in st.lower()):
        return False
      with self._sd_lock:
        if self._sd_formatting:
          return False
        self._sd_formatting = True

      def worker():
        try:
          # Keep video scanning/remounting blocked until the new filesystem is ready.
          subprocess.run(f"sudo umount {SD_CARD_DEVICE}p*; sudo wipefs -a {SD_CARD_DEVICE}", shell=True, check=True)
          subprocess.run(["sudo", "sfdisk", SD_CARD_DEVICE], input="label: dos\n,;\n", text=True, check=True)
          subprocess.run(["sudo", "partprobe", SD_CARD_DEVICE], check=True)
          subprocess.run(["sudo", "udevadm", "trigger"], check=True)
          subprocess.run(f"echo y | sudo mkfs.ext4 {SD_CARD_DEVICE}p1", shell=True, check=True)
          r = subprocess.run(["sudo", "mount", "-a"], capture_output=True, text=True)
          mp = subprocess.run(["findmnt", "-n", "-o", "TARGET", f"{SD_CARD_DEVICE}p1"], capture_output=True, text=True).stdout.strip()
          if r.returncode == 0 and mp:
            subprocess.run(["sudo", "chown", f"{os.getuid()}:{os.getgid()}", mp], check=False)
            try:
              os.makedirs(Paths.log_root(), exist_ok=True)
            except OSError as e:
              cloudlog.warning(f"realdata mkdir after format: {e}")
          cloudlog.info("SD card formatted and mounted successfully." if r.returncode == 0 else f"Mount failed: {r.stderr.strip()}")
        except Exception as e:
          cloudlog.warning(f"SD format error: {e}")
        finally:
          with self._sd_lock:
            self._sd_formatting = False

      threading.Thread(target=worker, daemon=True).start()
      return True
    except Exception as e:
      cloudlog.warning(f"SD format error: {e}")
    return False

  def update_gsm_apn(self, apn: str = "") -> None:
    # bukapilot also re-ran Ka2.configure_modem() here; sunnypilot has no KA2 modem setup, so
    # only the param is stored.
    params.put("GsmApn", str(apn).strip())
