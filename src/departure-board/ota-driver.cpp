#include "ota-driver.h"

#include <HTTPClient.h>
#include <Preferences.h>
#include <Update.h>
#include <WiFi.h>
#include <esp_ota_ops.h>
#include <esp_task_wdt.h>
#include <mbedtls/sha256.h>

#include "battery-driver.h"
#include "board-sync.h"
#include "credentials.h"
#include "fw-version.h"
#include "rtc-driver.h"
#include "wake-log.h"
#include "wake-stats.h"

// Failed attempts (errors that count, see docs/ota.md) per window before giving up
#define OTA_MAX_TRIES (3)
#define OTA_SCAN_MS_PER_CHANNEL (120)
#define OTA_JOIN_TIMEOUT_MS (15000)
#define OTA_HTTP_CONNECT_TIMEOUT_MS (10000)
#define OTA_HTTP_TIMEOUT_MS (15000)
// The whole download; the task watchdog is fed throughout. Measured 44 s for
// 1.1 MB over home WiFi to the VPS (88 ms away): lwIP's 5.7 KB receive window
// caps it near 65 KB/s, and flash writes stall the reads. A hotspot is similar.
#define OTA_DOWNLOAD_BUDGET_MS (180000)
#define OTA_CHUNK_BYTES (4096)
// The new image's first boot: this many LTE syncs, this far apart, to prove itself
#define OTA_CONFIRM_SYNC_TRIES (3)
#define OTA_CONFIRM_RETRY_MS (20000)

// Arduino marks a freshly booted OTA image valid during startup unless this
// says otherwise; we decide after its first LTE sync instead (otaConfirmAfterSync)
extern "C" bool verifyRollbackLater(void) {
  return true;
}

struct WifiCredential {
  const char *ssid;
  const char *password;
};
#define OTA_WIFI_CREDENTIAL(ssid, password) {ssid, password},
static const WifiCredential wifiCredentials[] = {WIFI_CREDENTIALS(OTA_WIFI_CREDENTIAL)};

// The request and its progress, mirrored in NVS (namespace "ota", docs/ota.md)
struct OtaRecord {
  char ver[32];
  char hw[48];
  char url[160];
  char sha[65];
  uint32_t size;
  uint32_t until;
  uint8_t st;
  uint8_t err;
  uint8_t n;
  char bad[32];   // a version that rolled back; never retried
  char prev[17];  // the app partition we updated from, to roll back to
  uint8_t boots;  // boots of the new image that haven't confirmed it (state 3)
};

static Preferences prefs;
static OtaRecord rec = {};
static bool confirming = false;

static void load(void) {
  rec = {};
  prefs.getString("ver", rec.ver, sizeof(rec.ver));
  prefs.getString("hw", rec.hw, sizeof(rec.hw));
  prefs.getString("url", rec.url, sizeof(rec.url));
  prefs.getString("sha", rec.sha, sizeof(rec.sha));
  rec.size = prefs.getULong("size", 0);
  rec.until = prefs.getULong("until", 0);
  rec.st = prefs.getUChar("st", OTA_STATE_NONE);
  rec.err = prefs.getUChar("err", OTA_ERR_NONE);
  rec.n = prefs.getUChar("n", 0);
  prefs.getString("bad", rec.bad, sizeof(rec.bad));
  prefs.getString("prev", rec.prev, sizeof(rec.prev));
  rec.boots = prefs.getUChar("boots", 0);
}

// Only called when something changed, so NVS isn't written on every wake-up
static void save(void) {
  prefs.putString("ver", rec.ver);
  prefs.putString("hw", rec.hw);
  prefs.putString("url", rec.url);
  prefs.putString("sha", rec.sha);
  prefs.putULong("size", rec.size);
  prefs.putULong("until", rec.until);
  prefs.putUChar("st", rec.st);
  prefs.putUChar("err", rec.err);
  prefs.putUChar("n", rec.n);
  prefs.putString("bad", rec.bad);
  prefs.putString("prev", rec.prev);
  prefs.putUChar("boots", rec.boots);
}

static void setState(OtaState st, OtaError err) {
  if (rec.st == st && rec.err == err) return;
  rec.st = st;
  rec.err = err;
  save();
}

static const char *stateName(uint8_t st) {
  switch (st) {
    case OTA_STATE_NONE: return "none";
    case OTA_STATE_REQUESTED: return "requested";
    case OTA_STATE_DOWNLOADING: return "downloading";
    case OTA_STATE_APPLIED: return "applied";
    case OTA_STATE_FAILED: return "failed";
    case OTA_STATE_ROLLED_BACK: return "rolled back";
    case OTA_STATE_DOWNLOADED: return "downloaded";
    default: return "?";
  }
}

// A failed attempt: errors that count use up one of the window's tries
static void recordFailure(OtaError err) {
  rec.err = err;
  if (err != OTA_ERR_NO_WIFI && err != OTA_ERR_WRONG_HW && rec.n < UINT8_MAX) rec.n++;
  rec.st = rec.n >= OTA_MAX_TRIES ? OTA_STATE_FAILED : OTA_STATE_REQUESTED;
  save();
  Serial.printf("OTA: attempt failed (error %u), %u of %u tries used%s\n", err, rec.n, OTA_MAX_TRIES,
                rec.st == OTA_STATE_FAILED ? "; giving up until the window changes" : "");
}

static void markRolledBack(OtaError err) {
  strlcpy(rec.bad, rec.ver, sizeof(rec.bad));
  rec.st = OTA_STATE_ROLLED_BACK;
  rec.err = err;
  rec.boots = 0;
  save();
}

// Rollback done by the firmware rather than the bootloader: TinyUF2's
// bootloader (the Feather's) isn't built with rollback support, so the new
// image switches the boot slot back itself. On a stock bootloader with
// rollback, a reset before confirming gets there on its own too; both end up
// in otaBoot() of the old image.
static void rollBack(OtaError err) {
  Serial.printf("OTA: rolling back from %s to %s (error %u)\n", FW_GIT_HASH, rec.prev, err);
  markRolledBack(err);
  const esp_partition_t *prev = esp_partition_find_first(ESP_PARTITION_TYPE_APP, ESP_PARTITION_SUBTYPE_ANY,
                                                         rec.prev[0] ? rec.prev : NULL);
  const esp_partition_t *running = esp_ota_get_running_partition();
  esp_err_t e = ESP_FAIL;
  if (prev != NULL && prev != running) e = esp_ota_set_boot_partition(prev);
  Serial.flush();
  if (e != ESP_OK) {
    Serial.printf("OTA: can't boot %s (%d); asking the bootloader instead\n", rec.prev, (int)e);
    esp_ota_mark_app_invalid_rollback_and_reboot(); // doesn't return if it works
  }
  esp_restart();
}

void otaBoot(void) {
  prefs.begin("ota", false);
  load();

  const esp_partition_t *running = esp_ota_get_running_partition();
  const char *slot = running ? running->label : "?";
  esp_ota_img_states_t imgState = ESP_OTA_IMG_UNDEFINED;
  esp_ota_get_state_partition(running, &imgState);
  Serial.printf("OTA: running %s from %s (image state %d), request: %s %s, error %u, %u tries\n", FW_GIT_HASH,
                slot, (int)imgState, rec.ver[0] ? rec.ver : "-", stateName(rec.st), rec.err, rec.n);

  const bool isNew = strcmp(rec.ver, FW_GIT_HASH) == 0 && strcmp(slot, rec.prev) != 0;
  if (isNew && (rec.st == OTA_STATE_DOWNLOADED || (rec.st == OTA_STATE_APPLIED && rec.boots > 0))) {
    // The new image, not yet confirmed. A second unconfirmed boot means the
    // first one reset (crash, watchdog, brownout) before it could sync.
    if (rec.boots >= 1) {
      rollBack(OTA_ERR_RESET_BEFORE_CONFIRM); // doesn't return
    }
    rec.st = OTA_STATE_APPLIED;
    rec.err = OTA_ERR_NONE;
    rec.boots = 1;
    save();
    confirming = true;
    Serial.println("OTA: new image, unconfirmed until it syncs over LTE");
#ifdef OTA_TEST_PANIC_AT_BOOT
    Serial.println("OTA test: crashing on the unconfirmed first boot");
    Serial.flush();
    abort();
#endif
    return;
  }

  // Not a new image: whatever runs now is known good. An image the firmware
  // rolled back to boots as NEW (TinyUF2) or pending verification (a stock
  // bootloader); settle it, or a later OTA could be refused.
  if (imgState == ESP_OTA_IMG_PENDING_VERIFY || imgState == ESP_OTA_IMG_NEW) {
    esp_ota_mark_app_valid_cancel_rollback();
  }

  const bool wasUpdating = rec.st == OTA_STATE_APPLIED || rec.st == OTA_STATE_DOWNLOADED;
  if (wasUpdating && strcmp(rec.ver, FW_GIT_HASH) != 0) {
    if (strcmp(slot, rec.prev) == 0) {
      // We're the old image again: the bootloader rolled back without the new
      // image getting a word in
      markRolledBack(OTA_ERR_RESET_BEFORE_CONFIRM);
      Serial.printf("OTA: firmware %s rolled back; it won't be tried again\n", rec.ver);
    } else {
      // Something else (e.g. a USB flash) replaced the firmware; start over
      Serial.println("OTA: firmware changed outside an update; forgetting the request");
      otaClearRequest();
    }
  } else if (rec.st == OTA_STATE_DOWNLOADING) {
    Serial.println("OTA: the board reset during a download");
    recordFailure(OTA_ERR_RESET_DURING_DOWNLOAD);
  }
}

bool otaConfirming(void) {
  return confirming;
}

void otaConfirmAfterSync(bool syncOk) {
  if (!confirming) return;
#ifdef OTA_TEST_FAIL_CONFIRM
  Serial.println("OTA test: treating every sync as failed");
  syncOk = false;
#endif
  for (uint8_t i = 1; !syncOk && i < OTA_CONFIRM_SYNC_TRIES; i++) {
    Serial.printf("OTA: confirmation sync failed, retrying (%u of %u)\n", i + 1, OTA_CONFIRM_SYNC_TRIES);
    for (uint32_t waited = 0; waited < OTA_CONFIRM_RETRY_MS; waited += 1000) {
      esp_task_wdt_reset();
      delay(1000);
    }
    syncOk = syncWithServer(false);
#ifdef OTA_TEST_FAIL_CONFIRM
    syncOk = false;
#endif
  }
  if (!syncOk) {
    Serial.println("OTA: the new image can't sync over LTE");
    rollBack(OTA_ERR_CONFIRM_FAILED); // doesn't return
  }
  esp_ota_mark_app_valid_cancel_rollback(); // for a stock bootloader with rollback; harmless otherwise
  confirming = false;
  rec.boots = 0;
  rec.prev[0] = '\0';
  save();
  Serial.printf("OTA: firmware %s confirmed\n", FW_GIT_HASH);
}

void otaNoteRequest(const OtaOffer &offer) {
  if (offer.ver == NULL || offer.ver[0] == '\0') return;
  if (strcmp(offer.ver, FW_GIT_HASH) == 0) return; // already running it
  if (strcmp(offer.ver, rec.bad) == 0) {
    if (rec.st != OTA_STATE_ROLLED_BACK || strcmp(rec.ver, offer.ver) != 0) {
      strlcpy(rec.ver, offer.ver, sizeof(rec.ver));
      rec.st = OTA_STATE_ROLLED_BACK;
      save();
    }
    return;
  }

  const bool same = strcmp(rec.ver, offer.ver) == 0 && rec.st != OTA_STATE_NONE;
  if (same) {
    // Already working on it. A new window re-arms a request that ran out of tries.
    if (offer.until != rec.until) {
      rec.until = offer.until;
      if (rec.st == OTA_STATE_FAILED && rec.err != OTA_ERR_WRONG_HW) {
        rec.st = OTA_STATE_REQUESTED;
        rec.n = 0;
        Serial.println("OTA: new window, trying again");
      }
      save();
    }
    return;
  }

  char bad[sizeof(rec.bad)];
  strlcpy(bad, rec.bad, sizeof(bad));
  rec = OtaRecord{};
  strlcpy(rec.bad, bad, sizeof(rec.bad));
  strlcpy(rec.ver, offer.ver, sizeof(rec.ver));
  strlcpy(rec.hw, offer.hw ? offer.hw : "", sizeof(rec.hw));
  strlcpy(rec.url, offer.url ? offer.url : "", sizeof(rec.url));
  strlcpy(rec.sha, offer.sha256 ? offer.sha256 : "", sizeof(rec.sha));
  rec.size = offer.size;
  rec.until = offer.until;
  if (strcmp(rec.hw, BOARD_HW) != 0) {
    rec.st = OTA_STATE_FAILED;
    rec.err = OTA_ERR_WRONG_HW;
    Serial.printf("OTA: refusing firmware %s, built for %s (this is %s)\n", rec.ver, rec.hw, BOARD_HW);
  } else {
    rec.st = OTA_STATE_REQUESTED;
    rec.err = OTA_ERR_NONE;
    Serial.printf("OTA: server wants firmware %s (%lu B) from %s, until %lu\n", rec.ver,
                  (unsigned long)rec.size, rec.url, (unsigned long)rec.until);
  }
  save();
}

void otaClearRequest(void) {
  // During the new image's confirmation sync the server already sees the new
  // fw and stops asking; the record is still needed until it's confirmed
  if (confirming) return;
  if (rec.st == OTA_STATE_NONE && rec.ver[0] == '\0') return;
  if (rec.st != OTA_STATE_NONE) Serial.println("OTA: request cleared");
  char bad[sizeof(rec.bad)];
  strlcpy(bad, rec.bad, sizeof(bad));
  rec = OtaRecord{};
  strlcpy(rec.bad, bad, sizeof(rec.bad));
  save();
}

OtaState otaState(void) {
  return (OtaState)rec.st;
}

void otaToJson(JsonObject ota) {
  ota["ver"] = rec.ver;
  ota["st"] = rec.st;
  ota["err"] = rec.err;
  ota["n"] = rec.n;
}

// ---- the attempt -----------------------------------------------------------

static void wifiOff(void) {
  WiFi.disconnect(true, true);
  WiFi.mode(WIFI_OFF);
}

// Scan, then join the strongest network we know. Returns an OtaError.
static OtaError joinWifi(OtaAttemptStats &stats) {
  const uint32_t start = millis();
  WiFi.mode(WIFI_STA);
  const int16_t found = WiFi.scanNetworks(false, false, false, OTA_SCAN_MS_PER_CHANNEL);
  int best = -1;
  int8_t bestRssi = -128;
  for (int16_t i = 0; i < found; i++) {
    for (size_t c = 0; c < sizeof(wifiCredentials) / sizeof(wifiCredentials[0]); c++) {
      if (WiFi.SSID(i) == wifiCredentials[c].ssid && WiFi.RSSI(i) > bestRssi) {
        best = (int)c;
        bestRssi = (int8_t)WiFi.RSSI(i);
      }
    }
  }
  WiFi.scanDelete();
  esp_task_wdt_reset();
  if (best < 0) {
    stats.wifiMs = (uint16_t)(millis() - start);
    Serial.printf("OTA: no known WiFi among %d networks (%u ms)\n", found, stats.wifiMs);
    return OTA_ERR_NO_WIFI;
  }

  stats.wifiRssi = bestRssi;
  Serial.printf("OTA: joining \"%s\" (%d dBm)\n", wifiCredentials[best].ssid, bestRssi);
  WiFi.begin(wifiCredentials[best].ssid, wifiCredentials[best].password);
  const uint32_t joinStart = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - joinStart < OTA_JOIN_TIMEOUT_MS) {
    esp_task_wdt_reset();
    delay(100);
  }
  stats.wifiMs = (uint16_t)min<uint32_t>(millis() - start, UINT16_MAX);
  if (WiFi.status() != WL_CONNECTED) {
    Serial.printf("OTA: couldn't join (status %d)\n", (int)WiFi.status());
    return OTA_ERR_WIFI_JOIN;
  }
  Serial.printf("OTA: joined, IP %s (%u ms)\n", WiFi.localIP().toString().c_str(), stats.wifiMs);
  return OTA_ERR_NONE;
}

static void hexDigest(const uint8_t *digest, char *out) {
  for (int i = 0; i < 32; i++) sprintf(out + 2 * i, "%02x", digest[i]);
  out[64] = '\0';
}

// Download into the other slot, checking size and hash. Returns an OtaError.
static OtaError download(OtaAttemptStats &stats) {
  static uint8_t buf[OTA_CHUNK_BYTES];
  const uint32_t start = millis();
  WiFiClient client;
  HTTPClient http;
  http.setConnectTimeout(OTA_HTTP_CONNECT_TIMEOUT_MS);
  http.setTimeout(OTA_HTTP_TIMEOUT_MS);
  const bool begun = rec.url[0] == '/' ? http.begin(client, BOARD_SERVER_HOST, BOARD_SERVER_PORT, rec.url)
                                       : http.begin(client, rec.url);
  if (!begun) return OTA_ERR_CONNECT;
  http.addHeader("X-Board-Token", BOARD_TOKEN);

  setState(OTA_STATE_DOWNLOADING, (OtaError)rec.err); // a reset from here on counts as a failed attempt
  const int code = http.GET();
  esp_task_wdt_reset();
  if (code < 0) {
    Serial.printf("OTA: GET failed: %s\n", http.errorToString(code).c_str());
    http.end();
    return OTA_ERR_CONNECT;
  }
  if (code != 200) {
    Serial.printf("OTA: GET -> HTTP %d\n", code);
    http.end();
    return OTA_ERR_HTTP_STATUS;
  }
  const int len = http.getSize();
  if (len != (int)rec.size) {
    Serial.printf("OTA: server sends %d B, expected %lu\n", len, (unsigned long)rec.size);
    http.end();
    return OTA_ERR_SIZE;
  }
  if (!Update.begin(rec.size, U_FLASH)) {
    Serial.printf("OTA: Update.begin: %s\n", Update.errorString());
    http.end();
    return OTA_ERR_FLASH;
  }

  mbedtls_sha256_context sha;
  mbedtls_sha256_init(&sha);
  mbedtls_sha256_starts(&sha, 0);
  NetworkClient *stream = http.getStreamPtr();
  uint32_t got = 0;
  OtaError err = OTA_ERR_NONE;
  while (got < rec.size) {
    esp_task_wdt_reset();
    if (millis() - start > OTA_DOWNLOAD_BUDGET_MS) {
      err = OTA_ERR_TIMEOUT;
      break;
    }
    const int avail = stream->available();
    if (avail <= 0) {
      if (!stream->connected()) break;
      delay(2);
      continue;
    }
    const int n = stream->read(buf, min<int>(avail, sizeof(buf)));
    if (n <= 0) continue;
    mbedtls_sha256_update(&sha, buf, n);
    if (Update.write(buf, n) != (size_t)n) {
      Serial.printf("OTA: Update.write: %s\n", Update.errorString());
      err = OTA_ERR_FLASH;
      break;
    }
    got += n;
  }
  uint8_t digest[32];
  mbedtls_sha256_finish(&sha, digest);
  mbedtls_sha256_free(&sha);
  http.end();
  stats.downloadMs = (uint16_t)min<uint32_t>(millis() - start, UINT16_MAX);
  stats.kb = (uint16_t)(got / 1024);

  if (err == OTA_ERR_NONE && got != rec.size) err = OTA_ERR_SIZE;
  char hex[65];
  hexDigest(digest, hex);
  if (err == OTA_ERR_NONE && strcasecmp(hex, rec.sha) != 0) {
    Serial.printf("OTA: sha256 %s, expected %s\n", hex, rec.sha);
    err = OTA_ERR_SHA256;
  }
  if (err != OTA_ERR_NONE) {
    Update.abort();
    return err;
  }
  if (!Update.end()) { // also checks the image itself and sets it to boot next
    Serial.printf("OTA: Update.end: %s\n", Update.errorString());
    return OTA_ERR_FLASH;
  }
  Serial.printf("OTA: %lu B in %u ms, sha256 ok\n", (unsigned long)got, stats.downloadMs);
  return OTA_ERR_NONE;
}

void otaRun(void) {
  if (rec.st != OTA_STATE_REQUESTED) return;
  if (!getRTCValid() || rtc.getEpoch() >= rec.until) return; // window closed (or no clock to tell)
  if (rec.n >= OTA_MAX_TRIES) return;
  if (!batteryOkForOta()) {
    Serial.println("OTA: battery too low to try now");
    return;
  }

  OtaAttemptStats &stats = wakeStats.ota;
  stats = {};
  stats.attempted = true;
  OtaError err = joinWifi(stats);
  if (err == OTA_ERR_NONE) err = download(stats);
  stats.err = (uint8_t)err;

  if (err == OTA_ERR_NO_WIFI) {
    if (rec.err != OTA_ERR_NO_WIFI) setState(OTA_STATE_REQUESTED, OTA_ERR_NO_WIFI); // no write every wake
    wifiOff();
    return;
  }
  if (err != OTA_ERR_NONE) {
    recordFailure(err);
    wifiOff();
    return;
  }

  // Remember where we came from: the new image rolls back to it if it can't
  // confirm itself (see otaBoot())
  const esp_partition_t *running = esp_ota_get_running_partition();
  strlcpy(rec.prev, running ? running->label : "", sizeof(rec.prev));
  rec.boots = 0;
  rec.st = OTA_STATE_DOWNLOADED;
  rec.err = OTA_ERR_NONE;
  save();
  // Hand the server the wake records the reboot would wipe, and the news. This
  // wake-up never reaches deep sleep (where recordWake() normally runs), so
  // record it now, or its OTA stats (WiFi, download time, KB) are lost with it.
  recordWake();
  if (!syncOverWifi()) Serial.println("OTA: WiFi sync failed; rebooting anyway");
  wifiOff();
  Serial.printf("OTA: rebooting into %s\n", rec.ver);
  Serial.flush();
  ESP.restart();
}
