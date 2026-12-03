#ifndef WAKE_LOG_H
#define WAKE_LOG_H

#include <Arduino.h>
#include <ArduinoJson.h>

#include "wake-stats.h"

// Telemetry only leaves the board every few wake-ups (one LTE sync), so each
// wake-up's numbers are kept here, in RTC memory, until the next sync carries
// them up. Records are complete: they're written right before deep sleep, so
// awake_ms is the whole wake-up including the sync itself.
// A sync normally carries 4 records (360 s at a 90 s tick); 16 leaves room for
// two failed syncs in a row before the oldest records are overwritten. The
// longest interval the server may ask for (SYNC_INTERVAL_MAX_S, the idle
// interval) is sized to fit: 15 records.
#define WAKE_LOG_SIZE (16)

struct WakeRecord {
  uint32_t t;             // epoch s when this wake-up booted, 0 = clock wasn't set yet
  uint32_t awakeMs;
  uint32_t wakeCount;
  uint32_t crashCount;
  uint32_t brownoutCount;
  uint32_t heapMin;
  uint16_t refreshMs;
  uint16_t batteryMv;
  uint16_t solarMv;
  int16_t chipTempDc;     // 0.1 C
  int16_t httpCode;
  uint16_t syncInApplied;
  uint32_t dataAgeS;      // age of the departures on the board (time_since_last_update_s)
  uint8_t displayResult;
  uint8_t displayMode;
  uint8_t syncResult;
  uint8_t resetReason;
  uint8_t lastCrashReason;
  uint8_t otaState;
  LteStats lte;           // only meaningful when syncResult != SYNC_NOT_ATTEMPTED
  OtaAttemptStats ota;    // only meaningful when ota.attempted
  BusWifiStats busWifi;   // only meaningful when busWifi.scanned
};

/**
 * @brief Snapshot this wake-up into the log. Call once, right before deep sleep
 * (or before the WiFi sync that precedes an OTA reboot, which wipes the log).
 */
void recordWake(void);

/**
 * @brief Add every buffered record to `wakes` (oldest first), as the server expects them.
 */
void wakeLogToJson(JsonArray wakes);

void wakeLogClear(void);

#endif // WAKE_LOG_H
