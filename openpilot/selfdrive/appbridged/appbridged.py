#!/usr/bin/env python3
# Ported from bukapilot (MIT, github.com/kommuai/bukapilot).
#
# BLE bridge between the Kommu phone app and the KA2 (RK3588) device: visualisation stream,
# settings channel, Wi-Fi setup and video browsing/download.
#
# Differences from bukapilot:
#  - Car selection maps the app's CarName (a car docs name) to sunnypilot's CarPlatformBundle.
#  - Navigation is reduced to sunnypilot's single NavDestination param (navd computes the route);
#    bukapilot's stop list, phone-side route transfer and BLE nav diagnostics are dropped.
#  - Settings sunnypilot lacks (FeaturesPackage, IsAlcEnabled, ConditionalExperimentalMode,
#    DrivePathOffset) are not sent and are ignored when the app sets them.
#  - The Kommu remote support tunnel is dropped.
import json
import math
import os
import re
import subprocess
import threading
from time import monotonic

import msgpack  # not listed in sunnypilot's pyproject; provided by the KA2 OS image

import openpilot.cereal.messaging as messaging
from openpilot.cereal import log
from openpilot.common.constants import CV
from openpilot.common.hardware import HARDWARE
from openpilot.common.params import Params
from openpilot.common.realtime import Ratekeeper
from openpilot.common.swaglog import cloudlog
from openpilot.common.version import get_build_metadata, terms_version, terms_version_sp, training_version
from openpilot.sunnypilot.selfdrive.car.sync_sunnylink_params import CAR_LIST_JSON_OUT
from openpilot.selfdrive.appbridged.hardware_helper import HardwareHelper
from openpilot.selfdrive.appbridged.video_constants import VIDEO_KEEPALIVE_PERIOD_SEC
from openpilot.selfdrive.appbridged.video_hotspot import disable_hotspot, enable_hotspot
from openpilot.selfdrive.appbridged.video_scanner import validate_storage

# BLE Constants
MESSAGE_HZ = 16  # Visualisation BLE loop rate
params = Params()


def get_app_dongle_id() -> str:
  """The companion app addresses the device by its Kommu dongle ID. Kommu's image puts that ID in
  the hostname (kommu-<id>); sunnypilot's own DongleId comes from comma registration and doesn't match."""
  if (hostname := os.uname().nodename).startswith("kommu-"):
    return hostname.removeprefix("kommu-")
  return params.get("DongleId") or ""


DONGLE_ID = get_app_dongle_id()

# BLE Channel IDs
CHANNEL_VISUALISATION = 0x01
CHANNEL_SETTINGS = 0x02
CHANNEL_VIDEO = 0x03

# Wi-Fi/nmcli Constants
WIFI_CONNECT_TIMEOUT_SECONDS = 20 # Timeout for device Wi-Fi connection attempts
NO_NETWORK_REGEX = re.compile(r"no network.*ssid", re.IGNORECASE)
WIFI_SCAN_SIGNAL_THRESHOLD = 31 # Minimum signal strength required for Wi-Fi scan result
NAV_BACKGROUND_SYNC_INTERVAL_SEC = 1.0

# Device Constants
UPDATE_PROCESS = "openpilot.system.updated.updated"

# Settings exchanged with the app. Only keys present in sunnypilot's params_keys.h.
SETTINGS_BOOL_KEYS = (
  'OpenpilotEnabledToggle', 'QuietMode', 'IsLdwEnabled', 'SshEnabled', 'RecordFront',
  'UpdateAvailable', 'UpdaterFetchAvailable',
)
SETTINGS_STRING_KEYS = (
  'UpdaterTargetBranch', 'UpdaterState', 'UpdateFailedCount', 'LastUpdateTime',
  'GithubUsername', 'GsmApn',
)
# Keys the app may write (saveToggle / saveConfig). Anything else is ignored.
WRITABLE_BOOL_KEYS = {'OpenpilotEnabledToggle', 'QuietMode', 'IsLdwEnabled', 'SshEnabled', 'RecordFront', 'IsMetric'}
WRITABLE_STRING_KEYS = {'GithubUsername', 'UpdaterTargetBranch'}

# Navigation commands from the app that sunnypilot's single NavDestination cannot serve.
UNSUPPORTED_NAV_COMMANDS = {
  'navReorderStops', 'navPushRoute',
  'navRouteResponse', 'navRouteResponseStart', 'navRouteResponsePart', 'navRouteResponseAbort',
  'navBleDiagProbe', 'navBleDiagSkipStop', 'navBleDiagMapboxResult', 'navBleDiagMapboxResultStart',
  'navBleDiagMapboxResultPart', 'navBleDiagMapboxResultAbort',
}

# Call functions with cached values only once
_BUILD_METADATA = get_build_metadata()
GIT_COMMIT = _BUILD_METADATA.openpilot.git_commit[:7]
CUR_VERSION = _BUILD_METADATA.openpilot.version
OS_VERSION = HARDWARE.get_os_version()


def load_car_list() -> dict[str, dict]:
  """sunnypilot's manual car selection list: {car docs name: {platform, make, brand, model, year, package}}."""
  try:
    with open(CAR_LIST_JSON_OUT) as f:
      return json.load(f)
  except (OSError, ValueError) as e:
    cloudlog.error(f"appbridged: failed to load car list: {e}")
    return {}


CAR_LIST = load_car_list()
SUPPORTED_CARS = sorted(CAR_LIST.keys())


def get_car_name() -> str:
  """The app's CarName is the manually selected car docs name, i.e. CarPlatformBundle['name']."""
  try:
    bundle = params.get("CarPlatformBundle")
  except Exception:
    return ""
  return str(bundle.get("name") or "") if isinstance(bundle, dict) else ""


def set_car_name(car_name) -> None:
  """Write CarName from the app as a CarPlatformBundle, matching the sunnypilot platform selector."""
  car_name = str(car_name or "").strip()
  if not car_name:
    params.remove("CarPlatformBundle")
    cloudlog.info("appbridged: car selection cleared")
    return
  if (data := CAR_LIST.get(car_name)) is None:
    cloudlog.warning(f"appbridged: ignoring unknown car name {car_name!r}")
    return
  params.put("CarPlatformBundle", {**data, "name": car_name})
  cloudlog.info(f"appbridged: car selection set to {car_name!r} ({data.get('platform')})")


def forget_wifi_network(ssid):
  if not ssid:
    return False
  threading.Thread(daemon=True, target=lambda: subprocess.run(["sudo", "nmcli", "con", "delete", ssid], text=True)).start()
  return True

def send_update_signal(action="check"):
  subprocess.Popen(["pkill", f"-{'SIGHUP' if action == 'fetch' else 'SIGUSR1'}", "-f", UPDATE_PROCESS])

def change_branch_and_update(target_branch):
  params.put("UpdaterTargetBranch", str(target_branch))
  send_update_signal("check")

def resample(data, target=None):
  """Resamples data by a fraction of its original length."""
  # original op list length 33, target 4 to 33 for upsampling in app
  m = target or 8
  if (t := type(data)) is list and (n := len(data)) > 1 and m > 1:
    return [data[0]] + [data[int(i*(n-1)/m)] for i in range(1, m)]
  if t is dict and all(k in data for k in 'xyz'):
    return {k: resample(data[k]) for k in 'xyz'}
  return data

def extract_model_data(d):
  data = {'f': d['frameId']}
  if pos := d.get('position'):
    data['p'] = resample(pos)
  data['a'] = resample(d.get('acceleration', {}).get('x'), 12)
  for k, p, v in (
    ('laneLine', 'l', 1),
    ('roadEdge', 'r', 1),
    ('laneLineProb', 'p', 0),
    ('roadEdgeStd', 's', 0)
  ):
    for i, item in enumerate(d.get(f"{k}s", []), 1):
      data[f"{p}{i}"] = resample(item) if v else item
  return data

def safe_get(key, is_bool=False):
  """Safely retrieve a parameter value."""
  try:
    if is_bool:
      return params.get_bool(key)
    v = params.get(key)
    return v.isoformat() if hasattr(v, "isoformat") else str(v if v is not None else "")
  except Exception:
    return False if is_bool else ""

def safe_put_all(settings_to_put, is_bool=False):
  """Safely store multiple whitelisted parameters."""
  allowed = WRITABLE_BOOL_KEYS if is_bool else WRITABLE_STRING_KEYS
  for param_key, value in settings_to_put.items():
    if param_key not in allowed:
      cloudlog.info(f"appbridged: ignoring unsupported setting {param_key}")
      continue
    try:
      if is_bool:
        params.put_bool(param_key, bool(value))
      else:
        params.put(param_key, str(value).strip())
    except Exception as e:
      cloudlog.error(f"Error putting {param_key}: {e}")

def reset_calibration(state):
  if state == log.SelfdriveState.OpenpilotState.disabled:
    # Same set of params as sunnypilot's Settings > Device > Reset Calibration.
    params.remove("CalibrationParams")
    params.remove("LiveTorqueParameters")
    params.remove("LiveParametersV2")
    params.remove("LiveDelay")
    params.put_bool("OnroadCycleRequested", True)

def do_reboot(state):
  if state == log.SelfdriveState.OpenpilotState.disabled:
    params.put_bool("DoReboot", True)


def update_dict_from_sm(target_dict, sm_subset, keys):
  try:
    c = sm_subset.to_dict()
    for k in keys:
      target_dict[k] = c[k]
  except KeyError:
    pass

def extract_lead(r, k):
  # bukapilot's LeadData.status is LeadData.present in sunnypilot
  return {'s': r[k].get('present', False), 'd': r[k]['dRel'], 'y': r[k]['yRel']} if k in r else {}

def quantize(o):
  if isinstance(o, dict):
    return {k: quantize(v) for k, v in o.items()}
  if isinstance(o, list):
    return [quantize(v) for v in o]
  if isinstance(o, float):
    return None if math.isnan(o) else round(o, 3)
  return o


def _coerce_coord(value, limit):
  if isinstance(value, bool):
    return None
  try:
    value = float(value)
  except (TypeError, ValueError, OverflowError):
    return None
  return value if math.isfinite(value) and abs(value) <= limit else None


def normalize_destination(payload) -> dict | None:
  """Normalise an app destination/stop to the NavDestination JSON navd reads (latitude/longitude)."""
  if not isinstance(payload, dict):
    return None
  latitude = _coerce_coord(payload.get("latitude"), 90.0)
  longitude = _coerce_coord(payload.get("longitude"), 180.0)
  if latitude is None or longitude is None:
    return None
  name = str(payload.get("place_name") or payload.get("name") or "Destination").strip()[:120]
  return {"latitude": latitude, "longitude": longitude, "name": name, "place_name": name}


def read_destination() -> dict | None:
  try:
    return normalize_destination(params.get("NavDestination"))
  except Exception:
    return None


def destination_id(dest: dict) -> str:
  return f"{dest['longitude']:.6f},{dest['latitude']:.6f}"


class AppBridge:
  """Handles visualisation and settings BLE streams."""
  def __init__(self, sm=None):
    # Imported here so the module can be loaded without bluezero/dbus (KA2 OS image only)
    from openpilot.selfdrive.appbridged.ble_helper import BLEBridge, ChunkReceiver
    from openpilot.selfdrive.appbridged.video_protocol import VideoProtocolHandler

    self.ble = BLEBridge()
    self.sm = sm if sm else messaging.SubMaster([
      'modelV2', 'selfdriveState', 'radarState', 'extrinsicsCalibration',
      'driverMonitoringState', 'carState', 'gpsLocation', 'navInstruction',
    ])
    self.rk = Ratekeeper(MESSAGE_HZ) # Ratekeeper for loop
    self.last_periodic_time = 0 # Track last periodic task
    self.last_video_heartbeat_time = 0
    self.last_background_nav_sync_time = 0
    self.last_1hz_task_time = 0
    self.local_wlan_ip = None
    self.active_wlan_ssid = None
    self.wifi_connect_attempt_ssid = None
    self.wifi_connect_attempt_start_time = None
    threading.Thread(target=self.ble.start, daemon=True).start() # Start BLE peripheral
    self.receiver = ChunkReceiver(self.ble) # Handle incoming messages in separate thread
    self.send_channel = None # Keep track of which channel to send messages
    self.send_car_names_cnt = -1
    self._ignored_commands_logged = set()
    self.hotspot_enabled = False
    self.hotspot_ip = None
    self.hw_helper = HardwareHelper()
    self.video_handler = VideoProtocolHandler(self.ble, self.hw_helper)
    self.ble.on_connect_callback = self.video_handler.on_ble_connected
    self.ble.on_disconnect_callback = self.video_handler.on_ble_disconnected
    self._wlan_info_wake = threading.Event()
    threading.Thread(target=self._wlan_info_worker, daemon=True, name="appbridge-wlan-info").start()
    self._wlan_info_wake.set()

  def scan_wifi(self):
    if hasattr(self, "wifiScanProcess"): # Avoid starting a new scan until the previous one finishes
      cloudlog.info("Wi-Fi scan already in progress, skipping")
      return
    def worker():
      try:
        cloudlog.info("Scanning for Wi-Fi")
        result = subprocess.run(
          ["sudo", "nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list", "ifname", "wlan0"],
          text=True, capture_output=True, timeout=30
        )
        cloudlog.info("nmcli raw result:\n" + result.stdout)
        ssid_map = {}
        if result.returncode == 0:
          for line in result.stdout.strip().splitlines():
            if (parts := line.split(":")) and len(parts) >= 3:
              ssid, signal_str, security = parts[0], parts[1], ":".join(parts[2:])
              if not (signal_str.isdigit() and (signal := int(signal_str)) >= 0):
                cloudlog.warning(f"Skipping malformed line {line}")
                continue
              if ssid in ssid_map: # Deduplicate keep strongest signal
                if signal > ssid_map[ssid]["signal"]: ssid_map[ssid].update({"signal": signal, "security": security})
              else:
                ssid_map[ssid] = {"ssid": ssid, "signal": signal, "security": security}
          ssid_list = [
            {"ssid": e["ssid"], "password": bool(e["security"] and e["security"] != "--"), "signal": e["signal"]}
            for e in ssid_map.values()
            if "enterprise" not in e["security"].lower() and "802.1x" not in e["security"].lower() # Skip networks that require username
            and e["ssid"] and e["signal"] >= WIFI_SCAN_SIGNAL_THRESHOLD
          ]
          ssid_list.sort(key=lambda x: x["signal"], reverse=True)
          cloudlog.info("Wi-Fi list after filtering:\n" + "\n".join(f"{e['ssid']} pw={e['password']} sig={e['signal']}%" for e in ssid_list))
          self.wifiList = [{"ssid": e["ssid"], "password": e["password"]} for e in ssid_list]
      except Exception as e:
        cloudlog.error(f"Wi-Fi scan error {e}")
      finally:
        delattr(self, "wifiScanProcess") # Mark process finished
    self.wifiScanProcess = True # Mark process started
    threading.Thread(target=worker, daemon=True).start()

  def connect_to_wifi(self, ssid, password, cur_time):
    if not (ssid := ssid.strip()):
      return False
    self.wifi_connect_attempt_ssid = ssid
    self.wifi_connect_attempt_start_time = cur_time
    cmd = ['dev', 'wifi', 'connect', ssid, 'ifname', 'wlan0']
    if password:
      cmd += ['password', password]
    def run_nmcli():
      result = subprocess.run(["sudo", "nmcli"] + cmd, text=True, capture_output=True)
      if result.returncode != 0 and NO_NETWORK_REGEX.search(result.stderr):
        cloudlog.warning(f"Wi-Fi SSID {ssid} not found, clearing attempt.")
        self.wifi_connect_attempt_ssid = None
        self.wifi_connect_attempt_start_time = None
        return False
    threading.Thread(target=run_nmcli, daemon=True).start()
    return True

  def update_wlan_info(self):
    self._wlan_info_wake.set()

  def _wlan_info_worker(self):
    while True:
      self._wlan_info_wake.wait()
      self._wlan_info_wake.clear()
      try:
        if (result := subprocess.run(["ip", "-4", "-o", "addr", "show"], capture_output=True, text=True, timeout=0.3)).returncode == 0:
          ips = {}
          for line in result.stdout.splitlines():
            fields = line.split()
            if len(fields) >= 4 and fields[2] == "inet":
              ips.setdefault(fields[1].split("@", 1)[0], fields[3].split("/", 1)[0])
          self.local_wlan_ip = ips.get("wlan0")
          self.hotspot_ip = ips.get("wlan1")
          self.hotspot_enabled = bool(self.hotspot_ip)
      except (OSError, subprocess.SubprocessError):
        pass
      try:
        if (result := subprocess.run(["iwgetid", "wlan0", "-r"], capture_output=True, text=True, timeout=0.2)).returncode in (0, 1):
          self.active_wlan_ssid = result.stdout.strip() or None
      except (OSError, subprocess.SubprocessError):
        pass

  # *** navigation (sunnypilot NavDestination only) ***

  def _nav_status(self, out: dict, is_offroad: bool | None) -> None:
    """Navigation state for the app, derived from NavDestination and navd's navInstruction."""
    if is_offroad is not None:
      out['isOffroad'] = is_offroad
    out['navCapable'] = True
    if self.sm.valid.get('gpsLocation'):
      g = self.sm['gpsLocation']
      out['lastNavPosition'] = {
        'latitude': float(g.latitude), 'longitude': float(g.longitude),
        'bearing': float(getattr(g, 'bearingDeg', 0.0) or 0.0),
      }
    dest = read_destination()
    out['navActive'] = dest is not None
    out['hasRoute'] = bool(dest is not None and self.sm.valid.get('navInstruction'))
    # sunnypilot supports a single destination: expose it as a one-stop list
    out['navStopList'] = [{**dest, 'id': destination_id(dest)}] if dest else []
    out['navStopIndex'] = 0
    if dest:
      out['navDestination'] = dest

  def _set_nav_destination(self, payload) -> None:
    if (dest := normalize_destination(payload)) is None:
      cloudlog.warning('appbridged nav destination rejected reason=invalid_destination')
      return
    params.put("NavDestination", dest)
    cloudlog.warning(f"appbridged nav destination set {dest['latitude']:.5f},{dest['longitude']:.5f}")

  def _clear_nav_destination(self, reason: str) -> None:
    params.remove("NavDestination")
    cloudlog.warning(f"appbridged nav destination cleared reason={reason}")

  def _apply_nav_command(self, command: str, settings: dict) -> None:
    match command:
      case 'navSetDestination':
        self._set_nav_destination(settings.get('destination', settings))
      case 'navAddStop':
        # Adding a stop replaces the destination: sunnypilot has no multi-stop routing
        self._set_nav_destination(settings.get('stop'))
      case 'navSetStops':
        stops = settings.get('stops')
        if isinstance(stops, list) and stops:
          self._set_nav_destination(stops[0])
        else:
          self._clear_nav_destination(command)
      case 'navRemoveStop':
        dest = read_destination()
        if dest is not None and settings.get('stopId') == destination_id(dest):
          self._clear_nav_destination(command)
      case 'navSkipStop' | 'navClearStops' | 'navClearDestination':
        self._clear_nav_destination(command)

  def send_background_nav_message(self) -> None:
    if read_destination() is None:
      return
    nav = {}
    self._nav_status(nav, params.get_bool('IsOffroad'))
    try:
      self.ble.chunk_and_send(CHANNEL_SETTINGS, msgpack.packb(nav))
    except Exception as e:
      cloudlog.error(f'appbridged background nav BLE send failed error={e}')

  # *** BLE channels ***

  def send_visualisation_message(self, is_metric):
    # Offroad / no model: still send a light frame so nav HUD (and cancel) can update.
    sm = self.sm
    try:
      data = extract_model_data(sm["modelV2"].to_dict())
    except Exception:
      data = {}
    data["m"] = is_metric
    data["d"] = DONGLE_ID
    try:
      # experimentalMode is deprecated in sunnypilot's SelfdriveState and has no replacement
      update_dict_from_sm(data, sm["selfdriveState"], ["enabled", "state",
                                                       "alertText1", "alertText2", "alertStatus",
                                                       "alertSize", "personality"])
      rd = sm["radarState"].to_dict()
      data["o"] = extract_lead(rd, "leadOne")
      data["t"] = extract_lead(rd, "leadTwo")
      update_dict_from_sm(data, sm["driverMonitoringState"], ["isActiveMode"])
      data["h"] = (sm["extrinsicsCalibration"].to_dict().get("height") or [None])[0]
      update_dict_from_sm(data, (car_state := sm["carState"]), ["vEgoCluster"])
      update_dict_from_sm(data, car_state.cruiseState, ["speedCluster"])
      data["vCruiseCluster"] = data.pop("speedCluster") * CV.MS_TO_KPH  # Device field is in m/s.
    except Exception:
      pass
    # Nav HUD for Visualisation (nv only when active; old apps ignore unknown keys).
    try:
      nv = None
      dn = ''
      if dest := read_destination():
        dn = str(dest.get('name') or 'Destination')[:48]
      if sm.valid.get('navInstruction') and (ni := sm['navInstruction']):
        primary = str(ni.maneuverPrimaryText or '')
        secondary = str(ni.maneuverSecondaryText or '')
        md = float(ni.maneuverDistance or 0.0)
        rd_m = float(ni.distanceRemaining or 0.0)
        if primary or md > 0 or rd_m > 0 or dn:
          nv = {
            'p': (primary[:48] or dn), 'q': secondary[:48], 'md': md, 'rd': rd_m,
            'mm': str(ni.maneuverModifier or '')[:16],
            'mt': str(ni.maneuverType or '')[:16], 'dn': dn,
          }
      if nv is None and dn:
        nv = {'p': dn, 'q': '', 'md': -1.0, 'rd': -1.0, 'mm': '', 'mt': 'destination', 'dn': dn}
      if nv is not None:
        data['nv'] = nv
    except Exception as e:
      cloudlog.error(f"BLE visualisation nav HUD error: {e}")
    try:
      self._nav_status(data, None)
    except Exception as e:
      cloudlog.error(f"BLE visualisation nav status error: {e}")
    try:
      sd = self.hw_helper.get_sd_status()
      data['videoDlValid'] = validate_storage(self.hw_helper, sd)[0]
    except Exception:
      data['videoDlValid'] = False
    data = quantize(data)
    try:
      self.ble.chunk_and_send(CHANNEL_VISUALISATION, msgpack.packb(data))
    except Exception as e:
      cloudlog.error(f"BLE visualisation sending error: {e}")

  def send_settings_message(self, is_offroad, state, is_metric):
    sett = {}
    sett['dongleID'] = DONGLE_ID
    sett['gitCommit'] = GIT_COMMIT
    sett['currentVersion'] = CUR_VERSION
    sett['osVersion'] = OS_VERSION
    sett["state"] = str(state)
    sett['IsMetric'] = is_metric
    sett['localIP'] = self.local_wlan_ip
    sett['activeWlanSSID'] = \
      f"Connecting to\n{attempt_ssid}" if (attempt_ssid := self.wifi_connect_attempt_ssid) else self.active_wlan_ssid
    sett['hotspotEnabled'] = self.hotspot_enabled
    sett['hotspotIp'] = self.hotspot_ip
    sett['networkType'] = self.hw_helper.get_network_type()
    sett['simStatus'] = self.hw_helper.get_sim_status()
    # bukapilot reported uploaderState.immediateQueueSize here; sunnypilot has no uploaderState,
    # so only the SD card status is reported.
    sett['remainingDataUpload'] = sd if (sd := self.hw_helper.get_sd_status()) is not None else ""
    sett['videoDlValid'] = validate_storage(self.hw_helper, sd)[0]

    try:
      self._nav_status(sett, is_offroad)
    except Exception as e:
      cloudlog.error(f"BLE settings nav status error: {e}")
    if 0 <= self.send_car_names_cnt < 3:
      sett['carNames'] = SUPPORTED_CARS
      self.send_car_names_cnt += 1

    if hasattr(self, "wifiList"): # Send Wi-Fi scan result
      sett["wifiList"] = self.wifiList
      del self.wifiList

    for key in SETTINGS_BOOL_KEYS:
      sett[key] = safe_get(key, True)
    for key in SETTINGS_STRING_KEYS:
      sett[key] = safe_get(key, False)
    sett['CarName'] = get_car_name()
    try:
      self.ble.chunk_and_send(CHANNEL_SETTINGS, msgpack.packb(sett))
    except Exception as e:
      cloudlog.error(f"BLE settings sending error: {e}")

  def _log_ignored_once(self, msg_type):
    if msg_type not in self._ignored_commands_logged:
      cloudlog.warning(f'appbridged ignored unsupported command={msg_type}')
      self._ignored_commands_logged.add(msg_type)

  def apply_settings_message(self, message, state, cur_time, is_offroad):
    """Apply a valid assembled settings message immediately."""
    msg_type = ''
    try:
      c, settings = message
      if c != CHANNEL_SETTINGS:
        return
      msg_type = settings.pop('msgType', None)
      match msg_type:
        case 'saveToggle':
          safe_put_all(settings, True)
        case 'saveConfig':
          if (car_name := settings.pop('CarName', None)) is not None:
            set_car_name(car_name)
          if (apn := settings.pop('GsmApn', None)) is not None:
            self.hw_helper.update_gsm_apn(apn)
          # Put string setting if not one of the above keys, ensure above keys are popped so they will not be set below
          safe_put_all(settings)
        case 'resetCalibration':
          reset_calibration(state)
        case 'reboot':
          do_reboot(state)
        case 'tncAccepted':
          params.put("HasAcceptedTerms", terms_version)
          params.put("HasAcceptedTermsSP", terms_version_sp)
          params.put("CompletedTrainingVersion", training_version)
        case 'changeTargetBranch':
          if targetBranch := settings.get('targetBranch'):
            threading.Thread(target=change_branch_and_update, args=(targetBranch,)).start()
        case 'update':
          match settings.get('action'):
            case 'check':
              send_update_signal("check")
            case 'install':
              do_reboot(state)
            case 'fetch':
              send_update_signal("fetch")
        case 'ssh':
          if username := settings.get('username'):
            params.put("GithubUsername", str(username))
            params.put("GithubSshKeys", str(settings.get('keys') or ""))
        case 'wifi':
          if ssid := settings.get('ssid'):
            match settings.get('action'):
              case 'connect':
                self.connect_to_wifi(ssid, settings.get('password'), cur_time)
              case 'forget':
                forget_wifi_network(ssid)
        case 'formatSD':
          if is_offroad:
            self.hw_helper.format_sd()
        case 'scanWifi':
          self.scan_wifi()
        case 'enableHotspot':
          enable_hotspot()
        case 'disableHotspot':
          disable_hotspot()
        case ('navSetDestination' | 'navAddStop' | 'navSetStops' | 'navRemoveStop' | 'navSkipStop'
              | 'navClearStops' | 'navClearDestination'):
          self._apply_nav_command(msg_type, settings)
        case _ if msg_type in UNSUPPORTED_NAV_COMMANDS or msg_type == 'remoteSupport':
          self._log_ignored_once(msg_type)
    except Exception as e:
      cloudlog.error(f"Apply BLE settings error msg_type={msg_type or 'unknown'}: {e}")

  def handle_send_channel(self, msg):
    """Check for dongle ID and send channel message for received messages"""
    c, p = msg
    if len(p) > 128 * 1024:  # Reject oversized payloads before unpack (avoid native alloc/heap issues)
      cloudlog.error("appbridged: dropped oversized BLE message")
      return None
    try:
      m = msgpack.unpackb(p)
    except Exception as e:
      cloudlog.error(f"msgpack unpack error: {e}")
      return None
    if not isinstance(m, dict):
      return None
    device_list = m.pop('deviceList', []) # Always pop
    if not m.pop('devMode', False) and DONGLE_ID not in device_list:
      return None
    if m.get('msgType') == 'curPage':
      self.send_channel = c
      self.send_car_names_cnt = 0
      if c == CHANNEL_VIDEO:
        self.video_handler.on_channel_active()
      return None
    return c, m # Other message types, pass to next function

  def appbridged_thread(self):
    is_metric = None
    while True:
      (sm := self.sm).update(0)

      # 1 Hz WiFi/hotspot task
      if (cur_time := monotonic()) - self.last_1hz_task_time >= 1:
        self.last_1hz_task_time = cur_time

        # Check WiFi and hotspot
        self.update_wlan_info()
        if attempt_ssid := self.wifi_connect_attempt_ssid:
          if ((connected := self.active_wlan_ssid == attempt_ssid) or
              (cur_time - self.wifi_connect_attempt_start_time) >= WIFI_CONNECT_TIMEOUT_SECONDS):
            if not connected:
              cloudlog.warning(f"Timeout reached, forgetting SSID {attempt_ssid}")
              forget_wifi_network(attempt_ssid)
            else:
              cloudlog.info(f"Wi-Fi {attempt_ssid} connected")
            self.wifi_connect_attempt_ssid = None
            self.wifi_connect_attempt_start_time = None

      if self.ble.connected: # Only receive/send if connected
        is_offroad = None # Always get latest is_offroad
        state = None
        # Apply any newly received message before sending
        while (msg := self.receiver.get_message()) is not None:
          if not (res := self.handle_send_channel(msg)):
            continue # If dongle ID does not match or it is a curPage message
          if res[0] == CHANNEL_VIDEO:
            self.video_handler.handle_message(res[1], cur_time)
            continue
          if is_offroad is None:
            is_offroad = params.get_bool("IsOffroad")
          if state is None:
            state = sm['selfdriveState'].state
          self.apply_settings_message(res, state, cur_time, is_offroad)

        self.video_handler.tick(cur_time)

        # 3 Hz settings send
        if cur_time - self.last_periodic_time >= 0.333:
          self.last_periodic_time = cur_time
          if self.send_channel in (CHANNEL_SETTINGS, CHANNEL_VISUALISATION):
            is_metric = params.get_bool("IsMetric")
          if self.send_channel == CHANNEL_SETTINGS:
            if is_offroad is None:
              is_offroad = params.get_bool("IsOffroad")
            if state is None:
              state = sm['selfdriveState'].state
            self.send_settings_message(is_offroad, state, is_metric)

        # Visualisation send
        if self.send_channel == CHANNEL_VISUALISATION:
          self.send_visualisation_message(is_metric)

        if (self.send_channel not in (CHANNEL_SETTINGS, CHANNEL_VISUALISATION)
            and cur_time - self.last_background_nav_sync_time >= NAV_BACKGROUND_SYNC_INTERVAL_SEC):
          self.last_background_nav_sync_time = cur_time
          self.send_background_nav_message()

        # 2 Hz video keepalive to avoid racing videoListReq.
        if (self.send_channel == CHANNEL_VIDEO
            and cur_time - self.last_video_heartbeat_time >= VIDEO_KEEPALIVE_PERIOD_SEC
            and not self.video_handler.should_pause_video_keepalive()):
          self.last_video_heartbeat_time = cur_time
          self.video_handler.send_list_keepalive()

      lagged = self.rk.keep_time()
      if lagged and self.rk.remaining < -(1.0 / MESSAGE_HZ):
        # Resume at the current cadence after a multi-frame pause instead of catching up stale deadlines.
        self.rk = Ratekeeper(MESSAGE_HZ)

def main():
  AppBridge().appbridged_thread()

if __name__ == "__main__":
  main()
