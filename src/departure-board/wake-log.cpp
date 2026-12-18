#include "wake-log.h"

#include "battery-driver.h"
#include "deep-sleep-driver.h"
#include "ota-driver.h"
#include "rtc-driver.h"
#include "task-supervisor.h"

// Ring buffer in RTC memory: when it's full the oldest record is dropped, so a
// long run of failed syncs costs old telemetry, not the newest.
RTC_DATA_ATTR static WakeRecord wakeLog[WAKE_LOG_SIZE];
RTC_DATA_ATTR static uint8_t wakeLogHead = 0;  // oldest record
RTC_DATA_ATTR static uint8_t wakeLogUsed = 0;

static float sane(float v) { return isfinite(v) ? v : 0.0f; }

// When this wake-up booted, in the clock as it is now (a sync may have just
// corrected it, which is what we want the record stamped with)
static uint32_t bootEpoch(void) {
  return getRTCValid() ? rtc.getEpoch() - millis() / 1000 : 0;
}

void recordWake(void) {
  WakeRecord r = {};
  r.t = bootEpoch();
  r.awakeMs = millis();
  r.wakeCount = resetStats.wakeCount;
  r.crashCount = resetStats.crashCount;
  r.brownoutCount = resetStats.brownoutCount;
  r.heapMin = ESP.getMinFreeHeap();
  r.refreshMs = (uint16_t)min<uint32_t>(wakeStats.refreshMs, UINT16_MAX);
  r.batteryMv = (uint16_t)(sane(getBatteryVoltage()) * 1000.0f);
  r.solarMv = (uint16_t)(sane(getSolarVoltage()) * 1000.0f);
  r.chipTempDc = (int16_t)(sane(temperatureRead()) * 10.0f);
  r.httpCode = (int16_t)wakeStats.httpCode;
  r.syncInApplied = wakeStats.syncInApplied;
  r.dataAgeS = getTimeSinceLastUpdate();
  r.displayResult = (uint8_t)wakeStats.displayResult;
  r.displayMode = (uint8_t)lastDisplayedMode;
  r.syncResult = (uint8_t)wakeStats.syncResult;
  r.resetReason = (uint8_t)esp_reset_reason();
  r.lastCrashReason = (uint8_t)resetStats.lastCrashReason;
  r.otaState = (uint8_t)otaState();
  r.lte = wakeStats.lte;
  r.ota = wakeStats.ota;
  r.busWifi = wakeStats.busWifi;

  const uint8_t slot = (wakeLogHead + wakeLogUsed) % WAKE_LOG_SIZE;
  wakeLog[slot] = r;
  if (wakeLogUsed < WAKE_LOG_SIZE) {
    wakeLogUsed++;
  } else {
    wakeLogHead = (wakeLogHead + 1) % WAKE_LOG_SIZE; // overwrote the oldest
  }
}

// Short keys keep the sync request small over cellular; the server expands
// them (server/busboard/boards.py, WAKE_FIELDS / LTE_FIELDS / OTA_FIELDS / BUS_WIFI_FIELDS)
void wakeLogToJson(JsonArray wakes) {
  for (uint8_t i = 0; i < wakeLogUsed; i++) {
    const WakeRecord &r = wakeLog[(wakeLogHead + i) % WAKE_LOG_SIZE];
    JsonObject w = wakes.add<JsonObject>();
    w["t"] = r.t;
    w["aw"] = r.awakeMs;
    w["wc"] = r.wakeCount;
    w["cc"] = r.crashCount;
    w["bc"] = r.brownoutCount;
    w["hm"] = r.heapMin;
    w["rf"] = r.refreshMs;
    w["bv"] = r.batteryMv;
    w["sv"] = r.solarMv;
    w["tc"] = r.chipTempDc;
    w["hc"] = r.httpCode;
    w["si"] = r.syncInApplied;
    w["da"] = r.dataAgeS;
    w["dr"] = r.displayResult;
    w["dm"] = r.displayMode;
    w["sy"] = r.syncResult;
    w["rr"] = r.resetReason;
    w["lc"] = r.lastCrashReason;
    w["ot"] = r.otaState;
    if (r.syncResult != SYNC_NOT_ATTEMPTED) {
      const LteStats &l = r.lte;
      JsonObject lte = w["lte"].to<JsonObject>();
      lte["wk"] = l.wakeMs;
      lte["rg"] = l.registerMs;
      lte["cl"] = l.cellMs;
      lte["pd"] = l.pdpMs;
      lte["ht"] = l.httpMs;
      lte["tt"] = l.totalMs;
      lte["cb"] = (int)l.coldBoot;
      lte["psm"] = (int)l.psm;
      lte["rssi"] = l.rssi;
      lte["ber"] = l.ber;
      lte["rsrp"] = l.rsrp;
      lte["rsrq"] = l.rsrq;
      lte["sinr"] = l.sinr;
      lte["band"] = l.band;
      lte["cell"] = l.cellId;
      lte["tac"] = l.tac;
      lte["op"] = l.mccMnc;
      lte["mv"] = l.modemMv;
      lte["tx"] = l.bytesTx;
      lte["rx"] = l.bytesRx;
      lte["fb"] = l.failuresBeforeSync;
      lte["fr"] = l.forcedResets;
      lte["hd"] = (int)l.hardReset;
      lte["hr"] = l.hardResets;
    }
    if (r.ota.attempted) {
      JsonObject oa = w["oa"].to<JsonObject>();
      oa["wf"] = r.ota.wifiMs;
      oa["ws"] = r.ota.wifiRssi;
      oa["er"] = r.ota.err;
      oa["dm"] = r.ota.downloadMs;
      oa["kb"] = r.ota.kb;
    }
    if (r.busWifi.scanned) {
      const BusWifiStats &b = r.busWifi;
      JsonObject bw = w["bw"].to<JsonObject>();
      bw["ms"] = b.scanMs;
      bw["at"] = b.doneMs;
      bw["n"] = b.networks;
      if (b.count > 0) {
        // [bus, rssi, channel] per bus: arrays rather than objects keep it small
        JsonArray buses = bw["b"].to<JsonArray>();
        for (uint8_t j = 0; j < b.count; j++) {
          JsonArray s = buses.add<JsonArray>();
          s.add(b.s[j].id);
          s.add(b.s[j].rssi);
          s.add(b.s[j].channel);
        }
      }
    }
  }
}

void wakeLogClear(void) {
  wakeLogHead = 0;
  wakeLogUsed = 0;
}
