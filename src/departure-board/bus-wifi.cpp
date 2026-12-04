#include "bus-wifi.h"

#include <WiFi.h>
#include <esp_task_wdt.h>

#include "wake-stats.h"

#define BUS_SSID_PREFIX "Metro "
// Active scan: an AP answers a probe within a few ms, so 100 ms per channel is
// plenty (13 channels, ~1.3 s). The channel is recorded with each sighting, so
// the scan can be narrowed once we know which channels the buses use.
#define BUS_SCAN_MS_PER_CHANNEL (100)
// Never wait longer than this for the scan to end (it should take ~1.5 s)
#define BUS_SCAN_TIMEOUT_MS (5000)

RTC_DATA_ATTR static bool scanEnabled = true;
static bool scanning = false;
static uint32_t scanStartMs = 0;
// When the scan really ended (millis(), 0 = not yet), set from the WiFi event
// task. Results are often collected seconds later, after the e-paper refresh,
// so millis() at collection time would make the sightings look late.
static volatile uint32_t scanDoneMs = 0;
static network_event_handle_t scanDoneHandle = 0;

static void onScanDone(arduino_event_id_t, arduino_event_info_t) {
  if (scanDoneMs == 0) scanDoneMs = millis();
}

void busWifiSetEnabled(bool enabled) {
  if (enabled != scanEnabled) {
    Serial.printf("Bus WiFi scan %s by the server\n", enabled ? "enabled" : "disabled");
  }
  scanEnabled = enabled;
}

static void wifiOff(void) {
  WiFi.disconnect(true, true);
  WiFi.mode(WIFI_OFF);
}

void busWifiScanStart(void) {
  if (!scanEnabled || scanning) return;
  scanStartMs = millis();
  scanDoneMs = 0;
  if (!scanDoneHandle) scanDoneHandle = WiFi.onEvent(onScanDone, ARDUINO_EVENT_WIFI_SCAN_DONE);
  WiFi.mode(WIFI_STA);
  const int16_t r = WiFi.scanNetworks(true, false, false, BUS_SCAN_MS_PER_CHANNEL);
  if (r != WIFI_SCAN_RUNNING) {
    Serial.printf("Bus WiFi scan didn't start (%d)\n", r);
    wifiOff();
    return;
  }
  scanning = true;
}

// Keep the strongest reading of each bus, and the strongest BUS_SIGHTINGS_MAX buses
static void addSighting(BusWifiStats &bw, const char *ssidSuffix, int8_t rssi, uint8_t channel) {
  // The id as it will be sent: cut to fit, printable ASCII only (cutting a
  // UTF-8 name short could leave half a character, and the server can't parse
  // a request that isn't valid UTF-8)
  char id[sizeof(bw.s[0].id)];
  strlcpy(id, ssidSuffix, sizeof(id));
  for (char *c = id; *c; c++) {
    if (*c < 0x20 || *c > 0x7e) *c = '?';
  }

  for (uint8_t i = 0; i < bw.count; i++) {
    if (strcmp(bw.s[i].id, id) == 0) {
      if (rssi > bw.s[i].rssi) {
        bw.s[i].rssi = rssi;
        bw.s[i].channel = channel;
      }
      return;
    }
  }
  uint8_t slot = bw.count;
  if (bw.count < BUS_SIGHTINGS_MAX) {
    bw.count++;
  } else {
    // Full: replace the weakest, if this one is stronger
    slot = 0;
    for (uint8_t i = 1; i < bw.count; i++) {
      if (bw.s[i].rssi < bw.s[slot].rssi) slot = i;
    }
    if (rssi <= bw.s[slot].rssi) return;
  }
  BusSighting &s = bw.s[slot];
  strlcpy(s.id, id, sizeof(s.id));
  s.rssi = rssi;
  s.channel = channel;
}

void busWifiScanFinish(void) {
  if (!scanning) return;
  scanning = false;

  int16_t found;
  while ((found = WiFi.scanComplete()) == WIFI_SCAN_RUNNING && millis() - scanStartMs < BUS_SCAN_TIMEOUT_MS) {
    esp_task_wdt_reset();
    delay(10);
  }

  BusWifiStats &bw = wakeStats.busWifi;
  bw = {};
  bw.scanned = true;
  // The scan's own end; millis() only if the event never came (timeout, failure)
  bw.doneMs = scanDoneMs ? scanDoneMs : millis();
  bw.scanMs = (uint16_t)min<uint32_t>(bw.doneMs - scanStartMs, UINT16_MAX);
  if (found < 0) {
    // Still running at the timeout, or failed: record the attempt with no networks
    Serial.printf("Bus WiFi scan failed (%d) after %u ms\n", found, (unsigned)bw.scanMs);
    WiFi.scanDelete();
    wifiOff();
    return;
  }

  bw.networks = (uint8_t)min<int16_t>(found, UINT8_MAX);
  const size_t prefixLen = strlen(BUS_SSID_PREFIX);
  for (int16_t i = 0; i < found; i++) {
    const String ssid = WiFi.SSID(i);
    if (!ssid.startsWith(BUS_SSID_PREFIX) || ssid.length() <= prefixLen) continue;
    addSighting(bw, ssid.c_str() + prefixLen, (int8_t)WiFi.RSSI(i), (uint8_t)WiFi.channel(i));
  }
  WiFi.scanDelete();
  wifiOff();

  Serial.printf("Bus WiFi scan: %u networks, %u buses, %u ms (collected %lu ms after it ended)\n", bw.networks,
                bw.count, (unsigned)bw.scanMs, (unsigned long)(millis() - bw.doneMs));
  for (uint8_t i = 0; i < bw.count; i++) {
    Serial.printf("  Metro %s: %d dBm, ch %u\n", bw.s[i].id, bw.s[i].rssi, bw.s[i].channel);
  }
}
