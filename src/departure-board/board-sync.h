#ifndef BOARD_SYNC_H
#define BOARD_SYNC_H

#include <Arduino.h>

#include "wake-stats.h"

// Bounds on how long the server may tell us to wait before the next sync. The
// longest is (WAKE_LOG_SIZE - 1) 90 s wake-ups, so a sync never has more
// records waiting than the wake log holds, and with one 6 min retry after it
// (1350 + 360 s) the departures still don't reach DISPLAY_STALE_SECONDS (30 min).
#define SYNC_INTERVAL_MIN_S (90)
#define SYNC_INTERVAL_MAX_S (15 * 90)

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
 * @brief Whether this wake-up should sync: the first wake-up after power-on,
 * the server's next-sync time has passed, or the failure backoff allows another
 * try (the backoff applies before the first good sync too).
 */
bool isSyncDue(void);

/**
 * @brief Syncs that have failed in a row (0 after a good one), and why the last
 * failed one did.
 */
uint8_t syncFailureCount(void);
SyncResult lastSyncFailure(void);

#endif // BOARD_SYNC_H
