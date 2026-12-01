#ifndef OTA_DRIVER_H
#define OTA_DRIVER_H

#include <Arduino.h>
#include <ArduinoJson.h>

// Over-the-air firmware updates (docs/ota.md): the server asks for one in a
// sync response (ctl.ota), the board downloads the image over local WiFi (a
// phone hotspot; the board's only use of WiFi) on a later wake-up, reboots into
// it, and keeps it only if it then completes an LTE sync. The request and its
// progress are kept in NVS, since the reboot wipes RTC memory.

// Values are sent in telemetry (ota_state), don't renumber
enum OtaState {
  OTA_STATE_NONE = 0,
  OTA_STATE_REQUESTED = 1,   // looking for WiFi on wake-ups without a sync
  OTA_STATE_DOWNLOADING = 2, // only seen if the board reset mid-download
  OTA_STATE_APPLIED = 3,     // the new image runs (confirming, or confirmed)
  OTA_STATE_FAILED = 4,      // too many failed attempts this window
  OTA_STATE_ROLLED_BACK = 5, // the new image didn't confirm; not retried
  OTA_STATE_DOWNLOADED = 6,  // in the other slot, rebooting into it
};

// Values are sent in telemetry (ota_err), don't renumber
enum OtaError {
  OTA_ERR_NONE = 0,
  OTA_ERR_NO_WIFI = 1,               // no known network in range (not an attempt)
  OTA_ERR_WIFI_JOIN = 2,
  OTA_ERR_CONNECT = 3,
  OTA_ERR_HTTP_STATUS = 4,
  OTA_ERR_SIZE = 5,
  OTA_ERR_SHA256 = 6,
  OTA_ERR_FLASH = 7,
  OTA_ERR_TIMEOUT = 8,
  OTA_ERR_WRONG_HW = 9,              // refused outright
  OTA_ERR_CONFIRM_FAILED = 10,       // the new image couldn't sync: rolled back
  OTA_ERR_RESET_BEFORE_CONFIRM = 11, // the new image reset first: rolled back
  OTA_ERR_RESET_DURING_DOWNLOAD = 12,
};

// ctl.ota from a sync response; the strings only need to live for the call
struct OtaOffer {
  const char *ver;
  const char *hw;
  const char *url;    // "/path" on BOARD_SERVER_HOST:PORT, or a full http:// URL
  const char *sha256; // hex
  uint32_t size;
  uint32_t until;     // epoch s: stop trying after this
};

/**
 * @brief Load the OTA state and work out what this boot is: the new image's
 * first (unconfirmed) boot, the old image after a rollback, or a reset during a
 * download. Call once, early in setup(), after Serial is up.
 */
void otaBoot(void);

/**
 * @brief This is a new image's first boot: it must complete an LTE sync before
 * anything else (no low-battery or night-time sleep), then call otaConfirmAfterSync().
 */
bool otaConfirming(void);

/**
 * @brief After the first sync of a new image: keep it on success, otherwise
 * retry the sync a couple of times and roll back to the old image (reboots).
 */
void otaConfirmAfterSync(bool syncOk);

/**
 * @brief The server wants the firmware in `offer` (ctl.ota).
 */
void otaNoteRequest(const OtaOffer &offer);

/**
 * @brief The server isn't asking for an update (ctl.ota is null).
 */
void otaClearRequest(void);

OtaState otaState(void);

/**
 * @brief The sync body's "ota" field: {ver, st, err, n}.
 */
void otaToJson(JsonObject ota);

/**
 * @brief Try the download if one is wanted and this wake-up qualifies (call it
 * after the display is drawn, on wake-ups that didn't sync over LTE). On success
 * it doesn't return: the board reboots into the new image.
 */
void otaRun(void);

#endif // OTA_DRIVER_H
