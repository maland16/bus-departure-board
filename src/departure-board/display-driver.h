#ifndef DISPLAY_DRIVER_H
#define DISPLAY_DRIVER_H

#include <GxEPD2_BW.h>

// ---- Departures from the last good sync, kept across deep sleep so the board
// can keep counting down on its own clock between syncs ----
#define MAX_DEPARTURES (12) // the server sends up to 12

struct Departure {
  char route[8];     // e.g. "4", "24A", "BRZ"
  char headsign[40];
  uint32_t est;      // estimated departure, epoch s
  uint32_t sched;    // scheduled departure, epoch s
  uint8_t src;       // 2 predicted for this stop, 1 estimated from another stop, 0 schedule only
};

struct BoardData {
  uint32_t now;      // when the server generated it (epoch s), 0 = no data yet
  bool live;         // false = GP Metro's realtime feed is down, every time is the schedule
  char stop[8];
  char name[40];
  uint8_t count;
  Departure deps[MAX_DEPARTURES];
};

void initDisplayDriver(void);

/**
 * @brief Render the "live tracking unavailable" screen with a QR code.
 */
void showUnavailableImage(const char *url, const char *reason);

/**
 * @brief Replace the departures (from a sync with the board server).
 */
void setBoardData(const BoardData &data);

/**
 * @brief The stop the server last sent departures for ("" before the first
 * sync ever). The stop is configured on the server, not in the firmware.
 */
const char *lastStopCode(void);

/**
 * @brief Whether there are departures to draw (from this or an earlier wake-up).
 */
bool haveBoardData(void);

/**
 * @brief When the server generated the departures we have (epoch s).
 */
uint32_t boardDataEpoch(void);

/**
 * @brief Draw the departures, counting down from the current time. With
 * clockTimesOnly every time is shown as a clock time (for overnight).
 * Skips the refresh if the screen would look the same.
 */
void drawBoard(bool clockTimesOnly);

#endif // DISPLAY_DRIVER_H
