#ifndef LTE_MODEM_H
#define LTE_MODEM_H

#include <Arduino.h>
#include <Client.h>

#include "board-config.h"
#include "wake-stats.h"

// ---- Wiring (see docs/lte.md) --------------------------------------------
// ModuleFun SIM7080G module on the XBee footprint, powered from the 3.3 V rail.
// Its pin 2 (TXD) goes to LTE_RX_PIN, pin 3 (RXD) to LTE_TX_PIN. Pin 9 "PWR"
// drives a transistor that pulls the modem's PWRKEY low, so LTE_PWRKEY_PIN is
// ACTIVE HIGH from here and can be left low (or floating) while we deep sleep.
// LTE_STATUS_PIN is module pin 12, through an inverting LED stage (-1 = not
// wired). The pins for each board are in board-config.h.
#define LTE_SERIAL Serial1
#define LTE_BAUD (115200)

// Build with -DLTE_AT_DEBUG (or uncomment) to echo every AT exchange on Serial
// #define LTE_AT_DEBUG

// Build with -DLTE_PSM_DEBUG to find out whether the modem really goes into PSM:
// the PSM/eDRX settings and network grant are logged after attaching, and after
// a sync the board stays awake (up to LTE_PSM_WATCH_MS, before deep sleep) logging
// the modem's URCs until "ENTER PSM" (+CPSMSTATUS). Bench use only.
// #define LTE_PSM_DEBUG
#define LTE_PSM_WATCH_MS (90000)

// How the modem is left between syncs, decided from whether the network grants
// PSM. Reported in telemetry.
enum LteMode {
  LTE_MODE_PSM = 0,          // stays attached, sleeps in PSM, woken with a PWRKEY pulse
  LTE_MODE_POWER_CYCLE = 1,  // powered off after every sync, cold booted next time
};

/**
 * @brief Start the UART and get the modem answering AT: first as it is (awake),
 * then with a PSM wake-up pulse, then with a full power-on. Fills stats.wakeMs
 * and stats.coldBoot.
 */
bool lteWake(LteStats &stats);

/**
 * @brief Register on the network (CEREG 1/5) and activate the data connection.
 * Writes the modem configuration (bands, APN, PSM) after a cold boot. Fills
 * registerMs, pdpMs, psm. Returns a SyncResult: SYNC_OK or why not.
 */
SyncResult lteAttach(LteStats &stats);

/**
 * @brief Signal and cell readings (CSQ, CPSI, CBC). Best effort.
 */
void lteReadDiagnostics(LteStats &stats);

/**
 * @brief The network's clock (+CCLK), as epoch seconds; 0 if unavailable.
 */
uint32_t lteNetworkEpoch(void);

/**
 * @brief Modem firmware revision, IMEI and SIM ICCID (for the first sync after a
 * power-on). Buffers may be left empty.
 */
void lteReadIdentity(char *fw, size_t fwLen, char *imei, size_t imeiLen, char *iccid, size_t iccidLen);

/**
 * @brief A TCP client on the modem for the HTTP exchange (valid after lteAttach).
 */
Client &lteClient(void);

/**
 * @brief Open the TCP connection with our own timeout (the library's default is 75 s).
 */
bool lteConnect(const char *host, uint16_t port, int timeoutS);

/**
 * @brief Done talking for now. In PSM mode the modem is left attached and drops
 * into PSM by itself; with powerOff (night time, or power-cycle mode) it's shut
 * down with AT+CPOWD.
 */
void lteSleep(bool powerOff);

/**
 * @brief Park the control pins so the modem isn't disturbed during deep sleep.
 */
void lteHoldPinsForSleep(void);

/**
 * @brief Give up on the modem's current state: power it off now and cold boot
 * it at the next sync (after repeated failed syncs).
 */
void lteForceReset(void);

/**
 * @brief Hard reset the modem (PWRKEY held through its 12.6 s reset timer) at the
 * start of the next lteWake(): for one that a power-off and cold boot didn't fix.
 */
void lteScheduleHardReset(void);

#ifdef LTE_HARD_RESET_TEST
/**
 * @brief Bench only: hard reset the modem now, while it's attached (after a sync).
 */
void lteHardResetTest(void);
#endif

LteMode lteGetMode(void);
uint8_t lteForcedResets(void);
uint8_t lteHardResets(void);

#endif // LTE_MODEM_H
