#ifndef OTA_DRIVER_H
#define OTA_DRIVER_H

#include <Arduino.h>

// Groundwork for over-the-air updates: the server asks for one over LTE (the
// "ota" control field in a sync response), the board would then fetch and
// apply the image over WiFi on a later wake-up. Only the request side exists
// so far; see docs/ota.md for the intended flow.

// Values are sent in telemetry (ota_state), don't renumber
enum OtaState {
  OTA_STATE_NONE = 0,
  OTA_STATE_REQUESTED = 1,   // the server wants another version; nothing done yet
  OTA_STATE_DOWNLOADING = 2, // reserved
  OTA_STATE_APPLIED = 3,     // reserved: rebooted into the new image, awaiting confirmation
  OTA_STATE_FAILED = 4,      // reserved
};

/**
 * @brief Remember that the server wants firmware `version` from `url`.
 * Kept across deep sleep; repeated requests for the same version are ignored.
 */
void otaNoteRequest(const char *version, const char *url);

/**
 * @brief Forget a pending request (the server stopped asking).
 */
void otaClearRequest(void);

bool otaPending(void);
OtaState otaState(void);
const char *otaRequestedVersion(void);

/**
 * @brief Where the update itself will go. For now it only logs the pending
 * request, so the server keeps seeing ota_state = 1 in telemetry.
 */
void otaRun(void);

#endif // OTA_DRIVER_H
