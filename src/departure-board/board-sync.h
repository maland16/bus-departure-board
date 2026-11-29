#ifndef BOARD_SYNC_H
#define BOARD_SYNC_H

#include <Arduino.h>

// Bounds on how long the server may tell us to wait before the next sync
#define SYNC_INTERVAL_MIN_S (90)
#define SYNC_INTERVAL_MAX_S (30 * 60)

/**
 * @brief One LTE session with the board server: upload the buffered wake-up
 * records (telemetry), download the departures and control fields, set the
 * clock. Fills wakeStats (syncResult, httpCode, lte) and updates the sync
 * schedule. Leaves the modem attached in PSM, or powered off with powerOffModem
 * (night time). Returns true when fresh departures were received.
 */
bool syncWithServer(bool powerOffModem);

/**
 * @brief The same exchange over WiFi, which must already be connected: used
 * once, right before rebooting into an OTA image, to hand the server the wake
 * records the reboot would wipe and report the download. Doesn't touch the
 * modem or the sync schedule's failure counting. True on a usable response.
 */
bool syncOverWifi(void);

/**
 * @brief Whether this wake-up should sync: no data or clock yet, the server's
 * next-sync time has passed, or the failure backoff allows another try.
 */
bool isSyncDue(void);

/**
 * @brief Syncs in a row that have failed (0 after a good one).
 */
uint8_t consecutiveSyncFailures(void);

#endif // BOARD_SYNC_H
