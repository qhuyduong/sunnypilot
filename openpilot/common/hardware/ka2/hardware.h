#pragma once

#include <map>
#include <string>

#include "common/util.h"
#include "common/hardware/base.h"

// Kommu KA2 (Rockchip RK3588) running the RK-AGNOS image
class HardwareKa2 : public HardwareNone {
public:
  static std::string get_name() { return "ka2"; }
  static cereal::InitData::DeviceType get_device_type() { return cereal::InitData::DeviceType::KA2; }

  static std::map<std::string, std::string> get_init_logs(bool route_log = false) {
    return {
      {"/VERSION", util::read_file("/VERSION")},
      {"model", util::read_file("/proc/device-tree/model")},
      {"uname", util::check_output("uname -a")},
    };
  }
};
