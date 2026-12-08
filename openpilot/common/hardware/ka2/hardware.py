# Kommu KA2 (Rockchip RK3588) running the RK-AGNOS image.
# Sysfs paths and tuning ported from bukapilot (MIT, github.com/kommuai/bukapilot).
import os
import subprocess
from pathlib import Path

from openpilot.cereal import log
from openpilot.common.hardware.base import HardwareBase, ThermalConfig, ThermalZone

NetworkType = log.DeviceState.NetworkType

GPU_DEVFREQ = "/sys/class/devfreq/fb000000.gpu"
NPU_DEVFREQ = "/sys/class/devfreq/fdab0000.npu"
DMC_DEVFREQ = "/sys/class/devfreq/dmc"
POWER_INPUT = "/sys/bus/i2c/devices/0-0040/hwmon/hwmon1/power1_input"


def sudo_write(val, path: str) -> None:
  try:
    with open(path, "w") as f:
      f.write(str(val))
  except PermissionError:
    subprocess.run(["sudo", "tee", path], input=str(val), text=True, capture_output=True, check=False)
  except OSError:
    pass


class HardwareKa2(HardwareBase):
  def get_device_type(self):
    return "ka2"

  def get_os_version(self):
    try:
      with open("/VERSION") as f:
        return f.read().strip()
    except OSError:
      return None

  def get_serial(self):
    try:
      with open("/proc/cpuinfo") as f:
        for line in f:
          if line.startswith("Serial"):
            return line.split(":")[-1].strip()
    except OSError:
      pass
    return ""

  def reboot(self, reason=None):
    subprocess.run(["sudo", "reboot"], check=False)

  def shutdown(self):
    subprocess.run(["sudo", "poweroff"], check=False)

  def uninstall(self):
    Path("/data/__system_reset__").touch()
    os.sync()
    self.reboot()

  def get_network_type(self):
    try:
      for iface in sorted(os.listdir("/sys/class/net")):
        if iface == "lo":
          continue
        with open(f"/sys/class/net/{iface}/operstate") as f:
          if f.read().strip() != "up":
            continue
        if os.path.isdir(f"/sys/class/net/{iface}/wireless"):
          return NetworkType.wifi
        if iface.startswith("wwan"):
          return NetworkType.cell4G
        return NetworkType.ethernet
    except OSError:
      pass
    return NetworkType.none

  def get_current_power_draw(self):
    return self.read_param_file(POWER_INPUT, int, 0) / 1e6

  def get_thermal_config(self):
    return ThermalConfig(
      cpu=[ThermalZone("bigcore0-thermal"), ThermalZone("bigcore1-thermal")],
      gpu=[ThermalZone("gpu-thermal"), ThermalZone("npu-thermal")],
      memory=ThermalZone("center-thermal"),
      pmic=[ThermalZone("soc-thermal"), ThermalZone("center-thermal")],
    )

  def get_gpu_usage_percent(self):
    # Mali devfreq reports "<load>@<freq>Hz"
    try:
      with open(f"{GPU_DEVFREQ}/load") as f:
        return int(float(f.read().strip().split("@")[0]))
    except (OSError, ValueError):
      return 0

  def set_power_save(self, powersave_enabled):
    # big cores 5-7 offline and Mali at 300 MHz while offroad
    for i in range(5, 8):
      sudo_write('0' if powersave_enabled else '1', f'/sys/devices/system/cpu/cpu{i}/online')
    # RK3588 has three clusters: A55 0-3 (policy0), A76 4-5 (policy4) and A76 6-7 (policy6). modeld and
    # dmonitoringmodeld are pinned to core 7, so policy6 must be set too, after its cores come back online
    for n in ('0', '4', '6'):
      try:
        sudo_write('ondemand' if powersave_enabled else 'performance', f'/sys/devices/system/cpu/cpufreq/policy{n}/scaling_governor')
      except OSError:
        pass  # all of the cluster's cores are offline (offroad): nothing to set

    if os.path.isfile(f"{GPU_DEVFREQ}/governor"):
      if powersave_enabled:
        sudo_write("300000000", f"{GPU_DEVFREQ}/max_freq")
        sudo_write("simple_ondemand", f"{GPU_DEVFREQ}/governor")
      else:
        sudo_write("1000000000", f"{GPU_DEVFREQ}/max_freq")
        sudo_write("performance", f"{GPU_DEVFREQ}/governor")

  def initialize_hardware(self):
    sudo_write("f", "/proc/irq/default_smp_affinity")
    # modeld runs on the Mali GPU; pin memory bandwidth high
    sudo_write("userspace", f"{DMC_DEVFREQ}/governor")
    sudo_write("2112000000", f"{DMC_DEVFREQ}/userspace/set_freq")
    sudo_write("userspace", f"{NPU_DEVFREQ}/governor")
    sudo_write("1000000000", f"{NPU_DEVFREQ}/userspace/set_freq")
