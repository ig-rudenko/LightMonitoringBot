#pragma once

#include <cstdint>
#include "esp_timer.h"

inline std::uint32_t monitor_uptime_seconds() {
    return static_cast<std::uint32_t>(esp_timer_get_time() / 1000000);
}
