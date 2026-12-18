#include "board-sync.h"

#include <ArduinoJson.h>
#include <WiFi.h>
#include <esp_task_wdt.h>

#include "bus-wifi.h"
#include "credentials.h"
#include "deep-sleep-driver.h"
#include "display-driver.h"
#include "fw-version.h"
#include "lte-modem.h"
#include "ota-driver.h"
#include "rtc-driver.h"
#include "wake-log.h"
#include "wake-stats.h"


// The sync request/response schema (see server/busboard/boards.py)
#define SYNC_VERSION (1)
#define PAYLOAD_VERSION (1)

#define HTTP_CONNECT_TIMEOUT_S (20)
#define WIFI_CONNECT_TIMEOUT_MS (10000)
#define HTTP_RESPONSE_TIMEOUT_MS (20000)
// A full wake log (WAKE_LOG_SIZE records, ~165 B each, ~390 B with the lte
// object, +~45 B for the bus WiFi scan and ~18 B per bus seen) plus the
// top-level fields; it has to fit or the records are dropped
#define REQUEST_BUFFER_BYTES (8192)
#define RESPONSE_BUFFER_BYTES (2048)
#define HTTP_HEADER_LINE_BYTES (128)
// Each Client::write is one AT+CASEND, which the SIM7080 caps at 1460 bytes
#define LTE_WRITE_CHUNK_BYTES (1024)

// Transport errors reported as http_code (same values ArduinoHttpClient used)
#define HTTP_ERROR_CONNECTION_FAILED (-1)
#define HTTP_ERROR_TIMED_OUT (-3)
#define HTTP_ERROR_INVALID_RESPONSE (-4)

// While syncs keep failing, try less often (display wake-ups continue from
// cached data): after SHORT every 15 min, after LONG every 30 min, and after
// RESET the modem is cold booted in case it's wedged. If that doesn't help, the
// next try starts with a hard reset (after HARD_RESET failures, then every
// BETWEEN_HARD_RESETS more: ~2 h apart at 30 min), as does the one after a modem
// that didn't answer at all. Not for failures that prove the modem works (no SIM,
// or a reply from the server we couldn't use): a reset can't fix those.
#define SYNC_FAILURES_BEFORE_SHORT_BACKOFF (3)
#define SYNC_FAILURES_BEFORE_LONG_BACKOFF (6)
#define SYNC_FAILURES_BEFORE_MODEM_RESET (4)
#define SYNC_FAILURES_BEFORE_HARD_RESET (5)
#define SYNC_FAILURES_BETWEEN_HARD_RESETS (4)
#define SYNC_SHORT_BACKOFF_S (15 * 60)
#define SYNC_LONG_BACKOFF_S (30 * 60)
#define SYNC_DEFAULT_INTERVAL_S (6 * 60)

WakeStats wakeStats = {};

RTC_DATA_ATTR static uint32_t nextSyncEpoch = 0;
RTC_DATA_ATTR static uint8_t syncFailures = 0;
RTC_DATA_ATTR static SyncResult lastFailure = SYNC_NOT_ATTEMPTED;
RTC_DATA_ATTR static bool identitySent = false;

static char requestBody[REQUEST_BUFFER_BYTES];
static char responseBody[RESPONSE_BUFFER_BYTES];

bool isSyncDue(void) {
  // Nothing scheduled yet: the first wake-up after power-on
  if (nextSyncEpoch == 0) return true;
  // nextSyncEpoch is set from the server's sync_in after a good sync, or
  // pushed out by the backoff after a failed one. Before the clock has been set
  // it counts from power-on (the ESP32's clock runs through deep sleep), so the
  // backoff holds then too: a board that couldn't sync at all used to retry on
  // every wake-up (bench 2026-12-08, no SIM).
  return rtc.getEpoch() >= nextSyncEpoch;
}

uint8_t syncFailureCount(void) {
  return syncFailures;
}

SyncResult lastSyncFailure(void) {
  return lastFailure;
}

// Counted from when this wake-up booted, not from now: the sync ends ~10-15 s
// into the wake-up, and counting from there made every later wake-up boot a few
// seconds short of it, so a 360 s sync_in synced every 5th 90 s wake-up (7.5
// min) instead of every 4th. The interval in effect is intervalS rounded up to
// whole wake-up ticks. Works before the clock is set too (see isSyncDue).
static void scheduleNextSync(uint32_t intervalS) {
  const uint32_t bootEpoch = rtc.getEpoch() - millis() / 1000;
  nextSyncEpoch = bootEpoch + intervalS;
}

// withIdentity: include the modem's identity if it hasn't been sent since
// power-on (needs the modem awake, so not over WiFi)
static size_t buildRequest(bool withIdentity) {
  JsonDocument doc;
  doc["v"] = SYNC_VERSION;
  doc["device"] = BOARD_DEVICE;
  doc["fw"] = FW_GIT_HASH;
  doc["hw"] = BOARD_HW;
  doc["mode"] = (int)lteGetMode();
  if (otaState() != OTA_STATE_NONE) otaToJson(doc["ota"].to<JsonObject>());
  if (withIdentity && !identitySent) {
    char fw[32], imei[20], iccid[24];
    lteReadIdentity(fw, sizeof(fw), imei, sizeof(imei), iccid, sizeof(iccid));
    JsonObject m = doc["modem"].to<JsonObject>();
    m["fw"] = fw;
    m["imei"] = imei;
    m["iccid"] = iccid;
  }
  wakeLogToJson(doc["wakes"].to<JsonArray>());
  const size_t n = serializeJson(doc, requestBody, sizeof(requestBody));
  if (n >= sizeof(requestBody) - 1 || doc.overflowed()) {
    Serial.println("Sync request didn't fit; sending without the wake records");
    // Drop the wake log rather than send a truncated body
    wakeLogClear();
    doc.remove("wakes");
    doc["dropped"] = true;
    return serializeJson(doc, requestBody, sizeof(requestBody));
  }
  return n;
}

static bool timedOut(uint32_t start) {
  return millis() - start >= HTTP_RESPONSE_TIMEOUT_MS;
}

// Next byte of the response, or -1 on timeout or when the server closed with nothing left
static int readByte(Client &client, uint32_t start) {
  while (!timedOut(start)) {
    const int c = client.read();
    if (c >= 0) return c;
    if (!client.connected() && !client.available()) return -1;
    delay(5);
  }
  return -1;
}

// One response line without its CRLF (truncated to fit); false on timeout/close
static bool readLine(Client &client, uint32_t start, char *line, size_t len) {
  size_t n = 0;
  for (;;) {
    const int c = readByte(client, start);
    if (c < 0) return false;
    if (c == '\n') break;
    if (c != '\r' && n < len - 1) line[n++] = (char)c;
  }
  line[n] = '\0';
  return true;
}

static bool writeAll(Client &client, const char *data, size_t len) {
  while (len > 0) {
    const size_t chunk = min<size_t>(len, LTE_WRITE_CHUNK_BYTES);
    if (client.write((const uint8_t *)data, chunk) != chunk) return false;
    data += chunk;
    len -= chunk;
  }
  return true;
}

// A plain HTTP/1.1 POST written by hand rather than with ArduinoHttpClient: that
// library writes every header fragment separately (one AT+CASEND, ~200 ms, each)
// and only recognises "Content-Length" in that exact case, while uvicorn sends it
// lower-case, so it never saw the end of the body and waited out the timeout.
// `client` is connected already: the modem's TCP socket, or WiFi's for the sync
// right before an OTA reboot.
static int postSync(Client &client, size_t requestLen, size_t *responseLen) {
  *responseLen = 0;
  char head[320];
  const int headLen = snprintf(head, sizeof(head),
                               "POST %s HTTP/1.1\r\n"
                               "Host: %s:%d\r\n"
                               "Content-Type: application/json\r\n"
                               "Content-Length: %u\r\n"
                               "X-Board-Token: %s\r\n"
                               "Connection: close\r\n"
                               "\r\n",
                               BOARD_SERVER_PATH, BOARD_SERVER_HOST, BOARD_SERVER_PORT, (unsigned)requestLen,
                               BOARD_TOKEN);
  // The headers and as much of the body as fits go in one write; the common
  // small request is then a single AT+CASEND
  static char out[sizeof(head) + LTE_WRITE_CHUNK_BYTES];
  memcpy(out, head, headLen);
  const size_t firstBody = min<size_t>(requestLen, LTE_WRITE_CHUNK_BYTES);
  memcpy(out + headLen, requestBody, firstBody);
  if (!writeAll(client, out, headLen + firstBody) ||
      !writeAll(client, requestBody + firstBody, requestLen - firstBody)) {
    client.stop();
    return HTTP_ERROR_CONNECTION_FAILED;
  }

  const uint32_t start = millis();
  char line[HTTP_HEADER_LINE_BYTES];
  // Status line: "HTTP/1.1 200 OK"
  if (!readLine(client, start, line, sizeof(line))) {
    client.stop();
    return HTTP_ERROR_TIMED_OUT;
  }
  int code = 0;
  if (sscanf(line, "HTTP/%*s %d", &code) != 1 || code <= 0) {
    client.stop();
    return HTTP_ERROR_INVALID_RESPONSE;
  }
  // Headers up to the blank line; only the body length matters
  long contentLength = -1;
  for (;;) {
    if (!readLine(client, start, line, sizeof(line))) {
      client.stop();
      return HTTP_ERROR_TIMED_OUT;
    }
    if (line[0] == '\0') break;
    if (strncasecmp(line, "Content-Length:", 15) == 0) contentLength = atol(line + 15);
  }

  // Body: Content-Length bytes, or until the server closes (Connection: close)
  size_t n = 0;
  const size_t want = contentLength >= 0 ? min<size_t>(contentLength, sizeof(responseBody) - 1) : sizeof(responseBody) - 1;
  while (n < want) {
    const int c = readByte(client, start);
    if (c < 0) break;
    responseBody[n++] = (char)c;
  }
  responseBody[n] = '\0';
  *responseLen = n;
  client.stop();
  // (A body bigger than the buffer is read up to the buffer and fails as bad JSON)
  if (contentLength >= 0 && n < want) {
    Serial.printf("Response body cut short: %u of %ld B\n", (unsigned)n, contentLength);
    return HTTP_ERROR_TIMED_OUT;
  }
  return code;
}

// The v1 payload plus the control block; returns false when it isn't usable
static bool applyResponse(size_t len) {
  JsonDocument doc;
  const DeserializationError err = deserializeJson(doc, responseBody, len);
  if (err) {
    Serial.printf("Bad JSON from server: %s\n", err.c_str());
    return false;
  }
  if ((doc["v"] | 0) != PAYLOAD_VERSION || (doc["now"] | 0u) == 0) {
    Serial.printf("Unexpected payload (v=%d, now=%lu)\n", doc["v"] | 0, (unsigned long)(doc["now"] | 0u));
    return false;
  }

  // Clock first, so the departures' age is measured against it
  setClockFromEpoch(doc["now"], "server");

  BoardData data = {};
  data.now = doc["now"];
  data.live = doc["live"] | true;
  strlcpy(data.stop, doc["stop"] | "", sizeof(data.stop));
  // Only what's drawn is kept (the payload also has the stop's name, and each
  // departure's scheduled time and source)
  for (JsonObject d : doc["deps"].as<JsonArray>()) {
    if (data.count >= MAX_DEPARTURES) break;
    Departure &dep = data.deps[data.count++];
    strlcpy(dep.route, d["r"] | "", sizeof(dep.route));
    strlcpy(dep.headsign, d["h"] | "", sizeof(dep.headsign));
    dep.est = d["t"] | 0u;
  }
  setBoardData(data);
  lastDisplayUpdateEpoch = data.now;

  JsonObject ctl = doc["ctl"];
  uint32_t syncIn = SYNC_DEFAULT_INTERVAL_S;
  if (!ctl.isNull()) {
    syncIn = ctl["sync_in"] | (uint32_t)SYNC_DEFAULT_INTERVAL_S;
    syncIn = constrain(syncIn, (uint32_t)SYNC_INTERVAL_MIN_S, (uint32_t)SYNC_INTERVAL_MAX_S);
    busWifiSetEnabled(ctl["bus_scan"] | true);
    JsonObject ota = ctl["ota"];
    if (!ota.isNull()) {
      OtaOffer offer = {};
      offer.ver = ota["ver"] | "";
      offer.hw = ota["hw"] | "";
      offer.url = ota["url"] | "";
      offer.sha256 = ota["sha256"] | "";
      offer.size = ota["size"] | 0u;
      offer.until = ota["until"] | 0u;
      otaNoteRequest(offer);
    } else {
      otaClearRequest();
    }
  }
  wakeStats.syncInApplied = (uint16_t)syncIn;
  scheduleNextSync(syncIn);

  Serial.printf("Stop %s: %u departures, live=%d, next sync in %lu s\n",
                data.stop, data.count, data.live, (unsigned long)syncIn);
  return true;
}

static void recordFailure(SyncResult why) {
  wakeStats.syncResult = why;
  lastFailure = why;
  if (syncFailures < UINT8_MAX) syncFailures++;
  Serial.printf("Sync failed (%d), %u in a row\n", (int)why, syncFailures);

  uint32_t retryS = SYNC_DEFAULT_INTERVAL_S;
  if (syncFailures >= SYNC_FAILURES_BEFORE_LONG_BACKOFF) {
    retryS = SYNC_LONG_BACKOFF_S;
  } else if (syncFailures >= SYNC_FAILURES_BEFORE_SHORT_BACKOFF) {
    retryS = SYNC_SHORT_BACKOFF_S;
  }
  scheduleNextSync(retryS);

  if (syncFailures == SYNC_FAILURES_BEFORE_MODEM_RESET) {
    Serial.println("Cold booting the modem at the next sync");
    lteForceReset();
  }
  const bool hardResetTurn = syncFailures >= SYNC_FAILURES_BEFORE_HARD_RESET &&
      (syncFailures - SYNC_FAILURES_BEFORE_HARD_RESET) % SYNC_FAILURES_BETWEEN_HARD_RESETS == 0;
  const bool modemWorks = why == SYNC_NO_SIM || why == SYNC_BAD_RESPONSE;
  if ((hardResetTurn && !modemWorks) || why == SYNC_MODEM_DEAD) {
    Serial.println("Hard resetting the modem at the next sync");
    lteScheduleHardReset();
  }
}

bool syncWithServer(bool powerOffModem) {
  const uint32_t sessionStart = millis();
  LteStats &lte = wakeStats.lte;
  lte = {};
  lte.failuresBeforeSync = syncFailures;
  lte.forcedResets = lteForcedResets();
  bool fresh = false;

#ifdef LTE_HARD_RESET_TEST
  // Bench only: every sync starts with a hard reset (docs/lte.md "Hard reset")
  lteScheduleHardReset();
#endif
  esp_task_wdt_reset();
  const bool woke = lteWake(lte);
  lte.hardResets = lteHardResets();
  if (!woke) {
    recordFailure(SYNC_MODEM_DEAD);
    lte.totalMs = millis() - sessionStart;
    return false;
  }

  const SyncResult attach = lteAttach(lte);
  if (attach != SYNC_OK) {
    lteReadDiagnostics(lte); // whatever it can see helps explain the failure
    recordFailure(attach);
    lteSleep(true); // a modem that can't attach is better off cold next time
    lte.totalMs = millis() - sessionStart;
    return false;
  }
  esp_task_wdt_reset();
  lteReadDiagnostics(lte);

  // Without any clock at all (first boot), take the network's so the wake
  // records carry a usable time even if the server is unreachable
  if (!getRTCValid()) {
    const uint32_t netEpoch = lteNetworkEpoch();
    if (netEpoch) setClockFromEpoch(netEpoch, "network");
  }

  const size_t requestLen = buildRequest(true);
  size_t responseLen = 0;
  const uint32_t httpStart = millis();
  esp_task_wdt_reset();
  // Our own connect, so the timeout is ours rather than the library's 75 s
  Client &client = lteClient();
  int code;
  bool connected = true;
  if (!client.connected() && !lteConnect(BOARD_SERVER_HOST, BOARD_SERVER_PORT, HTTP_CONNECT_TIMEOUT_S)) {
    Serial.printf("TCP connect to %s:%d failed\n", BOARD_SERVER_HOST, BOARD_SERVER_PORT);
    code = HTTP_ERROR_CONNECTION_FAILED;
    connected = false;
  } else {
    code = postSync(client, requestLen, &responseLen);
  }
  lte.httpMs = millis() - httpStart;
  wakeStats.httpCode = code;
  lte.bytesTx = connected ? (uint16_t)min<size_t>(requestLen, UINT16_MAX) : 0;
  lte.bytesRx = (uint16_t)min<size_t>(responseLen, UINT16_MAX);
  Serial.printf("POST %s -> %d (%u B up, %u B down, %lu ms)\n", BOARD_SERVER_PATH, code,
                (unsigned)lte.bytesTx, (unsigned)responseLen, (unsigned long)lte.httpMs);

  if (code < 200 || code >= 300) {
    wakeStats.displayResult = DISPLAY_RESULT_DOWNLOAD_FAILED;
    recordFailure(SYNC_HTTP_FAILED);
  } else {
    // The server has the records now, whatever it sent back
    wakeLogClear();
    identitySent = true;
    if (applyResponse(responseLen)) {
      wakeStats.syncResult = SYNC_OK;
      wakeStats.displayResult = DISPLAY_RESULT_NOT_ATTEMPTED; // until drawBoard() runs
      syncFailures = 0;
      fresh = true;
    } else {
      wakeStats.displayResult = DISPLAY_RESULT_BAD_DATA;
      recordFailure(SYNC_BAD_RESPONSE);
    }
  }

#ifdef LTE_HARD_RESET_TEST
  // ...and one more on the modem while it's on and registered, the state a hung
  // modem is in (on a board without PSM the one above always finds it off)
  lteHardResetTest();
#endif
  lteSleep(powerOffModem);
  lte.totalMs = millis() - sessionStart;
  return fresh;
}

bool syncOverWifi(void) {
  WiFiClient client;
  esp_task_wdt_reset();
  if (!client.connect(BOARD_SERVER_HOST, BOARD_SERVER_PORT, WIFI_CONNECT_TIMEOUT_MS)) {
    Serial.printf("WiFi sync: TCP connect to %s:%d failed\n", BOARD_SERVER_HOST, BOARD_SERVER_PORT);
    return false;
  }
  const size_t requestLen = buildRequest(false);
  size_t responseLen = 0;
  const uint32_t start = millis();
  const int code = postSync(client, requestLen, &responseLen);
  Serial.printf("WiFi sync: POST %s -> %d (%u B up, %u B down, %lu ms)\n", BOARD_SERVER_PATH, code,
                (unsigned)requestLen, (unsigned)responseLen, (unsigned long)(millis() - start));
  if (code < 200 || code >= 300) return false;
  wakeLogClear(); // the server has them
  return applyResponse(responseLen);
}
