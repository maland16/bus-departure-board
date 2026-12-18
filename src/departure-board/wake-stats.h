#ifndef WAKE_STATS_H
#define WAKE_STATS_H

#include <Arduino.h>

// Values are sent in telemetry, so don't renumber them (same as DisplayMode)
enum DisplayResult {
  DISPLAY_RESULT_NOT_ATTEMPTED = 0,
  DISPLAY_RESULT_REFRESHED = 1,
  DISPLAY_RESULT_UNCHANGED = 2,
  DISPLAY_RESULT_DOWNLOAD_FAILED = 3,
  DISPLAY_RESULT_BAD_DATA = 4, // the server sent something we can't use
};

// What an LTE sync did this wake-up (telemetry: sync_result)
enum SyncResult {
  SYNC_NOT_ATTEMPTED = 0,
  SYNC_OK = 1,
  SYNC_MODEM_DEAD = 2,     // no answer on the UART, even after a cold boot
  SYNC_NO_NETWORK = 3,     // never registered (CEREG) in time
  SYNC_NO_PDP = 4,         // registered but no data connection
  SYNC_HTTP_FAILED = 5,    // TCP/HTTP transport error or non-2xx
  SYNC_BAD_RESPONSE = 6,   // 2xx but the body wasn't a payload we understand
  SYNC_NO_SIM = 7,         // the modem has no usable SIM (+CPIN not READY)
};

// Everything measured about the modem during one sync. All times in ms from
// the start of that step, 0 = skipped. 32-bit: a failed session runs past the
// 65.5 s a uint16_t holds (a PDP timeout is ~72 s in all).
struct LteStats {
  uint32_t wakeMs;        // PWRKEY pulse / cold boot until the modem answered AT
  uint32_t registerMs;    // until +CEREG 1 or 5
  uint32_t cellMs;        // after registering, until +CSQ showed the cell's signal (gives up at 15 s)
  uint32_t pdpMs;         // until +APP PDP: 0,ACTIVE
  uint32_t httpMs;        // TCP connect + request + response
  uint32_t totalMs;       // whole session incl. diagnostics and going back to sleep
  bool coldBoot;          // the modem had to be powered on (not just woken from PSM)
  bool psm;               // PSM on in the modem and granted by the network (+CPSMRDP)
  int8_t rssi;            // dBm from +CSQ (0 = unknown)
  uint8_t ber;            // +CSQ bit error rate index (99 = unknown)
  int16_t rsrp;           // dBm from +CPSI? (0 = unknown)
  int16_t rsrq;           // dB
  int16_t sinr;           // dB
  uint8_t band;           // LTE band number
  char cellId[12];        // hex, from +CPSI?
  char tac[8];            // hex
  char mccMnc[8];         // e.g. "310410"
  uint16_t modemMv;       // modem VBAT from +CBC
  uint16_t bytesTx;       // HTTP request bytes sent (0 when the TCP connect failed)
  uint16_t bytesRx;       // HTTP response bytes
  uint8_t failuresBeforeSync; // syncs in a row that failed before this one
  uint8_t forcedResets;   // modem cold boots forced by failures since power-on
  bool hardReset;         // this sync began with a hard reset (PWRKEY held through the modem's reset timer)
  uint8_t hardResets;     // hard resets since power-on
};

// One OTA download attempt over WiFi (docs/ota.md), on wake-ups that tried
struct OtaAttemptStats {
  bool attempted;
  uint8_t err;            // OtaError, 0 = downloaded and verified
  int8_t wifiRssi;        // dBm of the network joined (0 = none found)
  uint32_t wifiMs;        // scan + join
  uint32_t downloadMs;    // a hotspot download takes ~1 min, more than a uint16_t holds
  uint16_t kb;            // KB received
};

// The bus WiFi scan (bus-wifi.cpp): "Metro <bus>" networks in range
#define BUS_SIGHTINGS_MAX (4)
struct BusSighting {
  char id[8];             // the SSID after "Metro " (the bus number), truncated to 7 chars
  int8_t rssi;            // dBm, the strongest reading of this bus in the scan
  uint8_t channel;
};

struct BusWifiStats {
  bool scanned;
  uint8_t networks;       // networks found in all
  uint8_t count;          // entries used in s[]
  uint16_t scanMs;        // WiFi on until the scan ended (not until the results were collected)
  uint32_t doneMs;        // millis() when the scan ended (WiFi's scan-done event): the sightings' time, from boot
  BusSighting s[BUS_SIGHTINGS_MAX]; // the strongest buses, in no particular order
};

// What happened during this wake-up, filled in by the drivers as they go and
// recorded to the wake log right before deep sleep. Starts zeroed on every boot.
struct WakeStats {
  uint32_t refreshMs;
  int httpCode;           // 0 = no sync this wake, negative = transport error
  DisplayResult displayResult;
  SyncResult syncResult;
  uint16_t syncInApplied; // the sync interval the server asked for (0 = default)
  LteStats lte;
  OtaAttemptStats ota;
  BusWifiStats busWifi;
};

extern WakeStats wakeStats;

#endif // WAKE_STATS_H
