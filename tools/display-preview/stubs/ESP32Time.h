#pragma once
#include <stdint.h>
class ESP32Time {
 public:
  uint32_t epoch = 0;
  uint32_t getEpoch() { return epoch; }
};
