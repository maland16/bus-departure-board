#pragma once
#include <stdint.h>
inline uint32_t esp_rom_crc32_le(uint32_t crc, const uint8_t *p, unsigned len) {
  crc = ~crc;
  while (len--) { crc ^= *p++; for (int k = 0; k < 8; k++) crc = (crc >> 1) ^ (0xEDB88320u & -(crc & 1)); }
  return ~crc;
}
