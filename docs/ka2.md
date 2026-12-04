# Kommu KA2 (Rockchip RK3588) support (experimental)

sunnypilot can run on the Kommu KA2, an RK3588 device. It runs Kommu's RK-AGNOS image. The KA2-specific pieces are ported from [bukapilot](https://github.com/kommuai/bukapilot) (MIT). This is not yet validated for driving.

## Detection

The device is detected as KA2 when the `/KA2` file exists, as in bukapilot. When detected:

* `HARDWARE` is `HardwareKa2` (`openpilot/common/hardware/ka2/`), and `deviceState.deviceType` is `ka2` (`@8`, the same value as bukapilot, so logs are compatible).
* `PC` is `False`. Data lives in the RK-AGNOS paths `/data` and `/persist`.
* SCons builds with `arch = "ka2_arm64"`, clang, and `-D__KA2__`.

## Subsystems

| Subsystem | KA2 implementation |
|---|---|
| Hardware | sysfs thermals (`bigcore*`, `gpu`, `npu`, `center`, `soc`), Mali, NPU and DMC devfreq, and power save that offlines CPUs 5-7 |
| camerad | `openpilot/system/camerad/ka2/`, ported from bukapilot. 3x OX03C10 (wide, road, driver) read from the rkisp main path at 1920x1200 NV12. librkaiq runs in-process with the KA2 calibration, and camerad runs its own AE. Frames are copied into the VENUS NV12 layout |
| modeld | Stock modeld, compiled on-device by tinygrad with `DEV=CL IMAGE=1 FLOAT16=1` (Mali-G610), with warps for 1920x1200 |
| sensord | ICM42670 accel, gyro and temp on I2C bus 3, polled because no interrupt is wired |
| encoderd | `MppEncoder`: Rockchip MPP HEVC for the main streams, H264 for qcamera and livestream, RGA for downscaling |
| ui | Disabled, because the KA2 has no display |

The camera geometry is `("ka2", "ox03c10")`. It uses comma's OX03C10 optics at a 1920x1200 frame size (`common/transformations/camera.py`).

## Requirements on the device

These come with the RK-AGNOS image:

* librkaiq, with the KA2 calibration API (`rk_aiq_uapi2_sysctl_preInit_ka2_calib`).
* Rockchip MPP (`librockchip_mpp`), librga, and the Mali OpenCL driver.
* `rkaiq_3A.service` must be stopped, because camerad owns the ISP.

## Known gaps

* **Panda.** The KA2's internal panda is a "Kedua" (STM32H7, `HW_TYPE_KEDUA = 0x0b`, SPI). sunnypilot's `panda` submodule doesn't support it yet. Add the Kedua board and hardware type to the panda fork before connecting to a car, or pandad may not recognise the panda or may flash it with incompatible firmware. cereal already has `PandaType.kedua @11`.
* **Custom models.** sunnypilot's `modeld_v2` models are prebuilt in CI for QCOM, and don't run on KA2. Use the stock model.
* **Performance.** bukapilot measured tinygrad on Mali at about 45-70 ms per frame. That is at or over the 50 ms budget for 20 Hz, and needs measuring here.
* **Camera sync.** There is no hardware sync between the road and wide cameras.
* **GPS.** GPS (EC25 via `mmcli`) and the modem aren't ported.
