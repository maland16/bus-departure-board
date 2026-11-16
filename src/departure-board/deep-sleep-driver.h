#ifndef DEEP_SLEEP_DRIVER_H
#define DEEP_SLEEP_DRIVER_H

#include <Arduino.h>
#include <esp_attr.h>

enum DisplayMode {
  DISPLAY_MODE_NONE = 0,
  DISPLAY_MODE_LIVE_DATA = 1,
  DISPLAY_MODE_NIGHTTIME = 2, // No longer used, kept so the Grafana value mapping stays correct
  DISPLAY_MODE_UNAVAILABLE = 3,
};

extern DisplayMode lastDisplayedMode;
extern uint32_t lastDisplayUpdateEpoch;

uint32_t getTimeSinceLastUpdate(void);

/**
 * @brief Record this wake-up in the wake log, park the modem pins and deep
 * sleep for `seconds`. This function will not return! This is the end of the line bub
 */
void deepSleepForSeconds(uint32_t seconds);

#endif // DEEP_SLEEP_DRIVER_H
