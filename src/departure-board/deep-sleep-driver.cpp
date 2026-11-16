#include "deep-sleep-driver.h"

#include <esp_sleep.h>

#include "lte-modem.h"
#include "rtc-driver.h"
#include "wake-log.h"

void deepSleepForSeconds(uint32_t seconds) {
  if (seconds == 0) seconds = 1;
  Serial.printf("Entering deep sleep for %lu s\n", (unsigned long)seconds);
  Serial.flush();
  lteHoldPinsForSleep();
  recordWake(); // last thing, so awake_ms covers everything

  esp_sleep_enable_timer_wakeup((uint64_t)seconds * 1000000ULL);
  esp_deep_sleep_start();
}

uint32_t getTimeSinceLastUpdate(void) {
  if (lastDisplayUpdateEpoch == 0) {
    return 0;
  }

  const uint32_t nowEpoch = rtc.getEpoch();
  if (nowEpoch <= lastDisplayUpdateEpoch) {
    return 0;
  }

  return nowEpoch - lastDisplayUpdateEpoch;
}
