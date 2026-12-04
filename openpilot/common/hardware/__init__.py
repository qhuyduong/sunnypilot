import os
from typing import cast

from openpilot.common.hardware.base import HardwareBase
from openpilot.common.hardware.comma.hardware import HardwareComma
from openpilot.common.hardware.pc.hardware import HardwarePc
from openpilot.common.hardware.ka2.hardware import HardwareKa2

AGNOS = os.path.isfile('/AGNOS')
COMMA_HARDWARE = AGNOS
# Kommu KA2 (Rockchip RK3588) running its RK-AGNOS image
KA2 = not COMMA_HARDWARE and os.path.isfile('/KA2')
PC = not (COMMA_HARDWARE or KA2)


if COMMA_HARDWARE:
  HARDWARE = cast(HardwareBase, HardwareComma())
elif KA2:
  HARDWARE = cast(HardwareBase, HardwareKa2())
else:
  HARDWARE = cast(HardwareBase, HardwarePc())
