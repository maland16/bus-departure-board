#include <esp_task_wdt.h>
#if ARDUINO_USB_MODE == 0
#include <USB.h>
#endif

#include "battery-driver.h"
#include "board-sync.h"
#include "bus-wifi.h"
#include "credentials.h"
#include "deep-sleep-driver.h"
#include "display-driver.h"
#include "ota-driver.h"
#include "rtc-driver.h"
#include "task-supervisor.h"
#include "wake-stats.h"

#define SERIAL_BAUD (115200)

// USB re-enumerates on every wake-up, so give the host a moment to mount it
// before deciding we're on battery. Both are measured from boot (millis()).
// Tune USB_MOUNT_GRACE_MS from the "USB mounted after" log line.
#define USB_MOUNT_GRACE_MS (300)
#define SERIAL_MONITOR_WAIT_MS (1500)

// When to stop/start fetching live data
#define WAKE_UP_TIME_HOUR (4) // 4AM
#define SLEEP_TIME_HOUR (12 + 11) // 11PM

// The "unavailable" screen's QR code links to UCOP's page for the stop (it has
// one for every stop); before the board has ever synced it doesn't know its
// stop, which is configured on the server, so it links to UCOP's home page
#define STOP_PAGE_URL_PREFIX "https://transit.ucop.me/stops/"
#define STOP_PAGE_URL_UNKNOWN "https://transit.ucop.me/"

// How old the departures (from when the server made them) can get before we
// stop showing them. Until then a failed sync just redraws the last ones.
#define DISPLAY_STALE_SECONDS (30 * 60)

// Wake-ups redraw the countdowns from the departures kept in RTC memory; the
// modem only comes up when a sync is due (every 6 min by default, the server
// can change it per response, see board-sync.cpp).
#define DISPLAY_WAKE_SECONDS (90)
#define MIN_SLEEP_SECONDS (30)

// A sync can legitimately take a while (first attach on a cold modem); the
// drivers feed the watchdog between steps, this is for a real hang
#define WATCHDOG_TIMEOUT_MS (120000)

RTC_DATA_ATTR DisplayMode lastDisplayedMode = DISPLAY_MODE_NONE;
// When the server generated the departures we last received (epoch s)
RTC_DATA_ATTR uint32_t lastDisplayUpdateEpoch = 0;

bool isNightTime(void) {
  const int currentMinuteOfDay = (rtc.getHour(true) * 60) + rtc.getMinute();
  const int sleepMinuteOfDay = (SLEEP_TIME_HOUR * 60);
  const int wakeMinuteOfDay = (WAKE_UP_TIME_HOUR * 60);

  return currentMinuteOfDay >= sleepMinuteOfDay || currentMinuteOfDay < wakeMinuteOfDay;
}

/**
 * Wait for a serial monitor to connect, but only if we're plugged into a
 * computer. In the field USB never mounts, so this costs USB_MOUNT_GRACE_MS
 * instead of a fixed delay on every wake-up. Returns whether USB mounted, i.e.
 * whether we're plugged into a computer.
 */
bool waitForSerialMonitor(void) {
#if ARDUINO_USB_MODE == 0 // USB-OTG (TinyUSB), the Feather's default
  while (!USB && millis() < USB_MOUNT_GRACE_MS) {
    delay(5);
  }
  if (!USB) {
    return false; // not plugged into a computer
  }
  const uint32_t usbMountedMs = millis();

  while (!Serial && millis() < SERIAL_MONITOR_WAIT_MS) {
    delay(5);
  }
  Serial.printf("USB mounted after %lu ms, serial monitor %s after %lu ms\n",
                (unsigned long)usbMountedMs, Serial ? "connected" : "not connected",
                (unsigned long)millis());
  return true;
#else
  delay(1000); // Hardware CDC mode, just give the serial client time to connect
  return false; // can't tell
#endif
}

const char *stopPageUrl(char *buf, size_t len) {
  const char *stop = lastStopCode();
  if (stop[0]) {
    snprintf(buf, len, STOP_PAGE_URL_PREFIX "%s/", stop);
  } else {
    strlcpy(buf, STOP_PAGE_URL_UNKNOWN, len);
  }
  return buf;
}

// Sleep until the next 90 s tick, however long this wake-up took
uint32_t secondsUntilNextWake(void) {
  const uint32_t awakeS = millis() / 1000;
  if (awakeS + MIN_SLEEP_SECONDS >= DISPLAY_WAKE_SECONDS) {
    return MIN_SLEEP_SECONDS;
  }
  return DISPLAY_WAKE_SECONDS - awakeS;
}

void setup() {
  esp_task_wdt_config_t twdt_config = {
    .timeout_ms = WATCHDOG_TIMEOUT_MS,
    .idle_core_mask = 0,
    .trigger_panic = true   // Enable panic/reset on timeout
  };
  esp_task_wdt_reconfigure(&twdt_config);
  esp_task_wdt_add(NULL); // this task is watched from here on; the drivers feed it

  Serial.begin(SERIAL_BAUD);
  const bool onUsb = waitForSerialMonitor();
  Serial.println("--- DEPARTURE BOARD STARTUP ---");

  initClock();

  esp_reset_reason_t r = esp_reset_reason();
  printResetReason(r);
  recordResetReason(r);
  // A new OTA image's first boot has to sync over LTE before it may sleep, so
  // it skips the low-battery and night-time sleeps below (docs/ota.md)
  otaBoot();

  initDisplayDriver();

  // If battery voltage is too low, go to sleep and hope for sun
  initBatteryDriver(onUsb);
  printVoltages();
  if (isBatteryBelowCutoffVoltage() && !otaConfirming()) {
    lowBatteryHelper();
  }

  // The clock is set from each sync, so on a wake-up this is the time kept by
  // the RTC through deep sleep. If we have a good time and it's night, do a
  // last sync (telemetry) and sleep until morning.
  bool syncedForNight = false;
  if (getRTCValid() && isNightTime() && !otaConfirming()) {
    nightTimeSleepHelper();
    // this^ call puts us to sleep for the night; it only returns if its sync
    // ran past the wake-up hour, and then this is a day wake-up that has synced
    syncedForNight = true;
  }

  // Battery is good, and it's day time: sync if it's time, then display the upcoming busses!
  // (Not again right after the night sync: it scheduled the next one, or the
  // retry if it failed.)
  const bool syncing = !syncedForNight && (isSyncDue() || otaConfirming());

  // Look for buses' WiFi ("Metro <bus>", bus-wifi.h). Never while the modem is
  // busy: on a sync wake-up the scan runs to the end before the modem wakes
  // (~1.5 s more awake); otherwise it runs during the e-paper refresh, for free.
  // Not right after the night sync (the modem was just powered off) or on a new
  // OTA image's first boot.
  const bool scanBuses = !syncedForNight && !otaConfirming();
  if (syncing) {
    if (scanBuses) {
      busWifiScanStart();
      busWifiScanFinish();
    }
    const bool fresh = syncWithServer(false);
    otaConfirmAfterSync(fresh); // only acts on a new image's first boot; may roll back
  } else {
    Serial.println("No sync due; drawing from cached departures");
    if (scanBuses) busWifiScanStart();
  }

  updateDisplay();
  busWifiScanFinish(); // WiFi off again before the OTA check, which scans on its own

  // An OTA download over WiFi, only once the screen is up to date and only on
  // wake-ups that left the modem alone (LTE and WiFi bursts together on the
  // 3.3 V rail risk a brownout)
  if (!syncing && !syncedForNight) {
    otaRun();
  }

  deepSleepForSeconds(secondsUntilNextWake());
}

/**
 * Measured battery level is too low, we need to make sure the low battery
 * image is displayed, and sleep for a while in hopes the sun comes out.
 * The modem is left alone: it's in PSM or off, and a sync would cost the most.
 */
void lowBatteryHelper(void) {
  Serial.println("Battery is below cutoff voltage! Sleeping in hopes of more solar");

  // If low batt image isn't displayed (check NVMEM), display it and set the bit in NVMEM
  if (lastDisplayedMode != DISPLAY_MODE_UNAVAILABLE) {
    Serial.println("Unavailable display not active; displaying unavailable image.");

    char url[64];
    showUnavailableImage(stopPageUrl(url, sizeof(url)), "Low battery");
    lastDisplayedMode = DISPLAY_MODE_UNAVAILABLE;
  } else {
    Serial.println("Low battery display already active");
  }

  deepSleepForSeconds(30 * 60);
}

// Sleeps until the wake-up hour, unless the sync it does first runs past it:
// then it returns and the caller carries on with a day wake-up
void nightTimeSleepHelper(void) {
  Serial.println("It's night time! Sleeping until the wake-up hour.");

  // Leave the last departures up overnight, but as clock times: a countdown
  // would sit there being wrong until morning
  if (lastDisplayedMode == DISPLAY_MODE_LIVE_DATA && haveBoardData()) {
    drawBoard(true);
  }

  // Send the day's last wake-up records, then power the modem right off: PSM
  // would still have it waking for periodic updates all night
  syncWithServer(true);

  // The sync takes 10-20 s and sets the clock from the server, so it can end
  // past the wake-up hour: a wake-up that boots just before it, or an RTC that
  // ran fast overnight and was set back (2026-12-01: 144 s fast after 5 h in the
  // cold, so the 2nd wake-up booted at 03:59:51 and the sync ended at 04:00:0x).
  // Sleeping "until the wake-up hour" from there meant until tomorrow's, 24 h.
  // It's morning, so carry on as a day wake-up instead.
  if (!isNightTime()) {
    Serial.println("The night sync ran past the wake-up hour; carrying on as a day wake-up");
    return;
  }

  const int currentMinuteOfDay = (rtc.getHour(true) * 60) + rtc.getMinute();
  const int wakeMinuteOfDay = (WAKE_UP_TIME_HOUR * 60);

  // Still night: either after midnight (before the wake-up hour) or before it
  // (after the sleep hour)
  const int minutesUntilWake = currentMinuteOfDay < wakeMinuteOfDay
                                   ? wakeMinuteOfDay - currentMinuteOfDay
                                   : (24 * 60 - currentMinuteOfDay) + wakeMinuteOfDay;

  Serial.printf("Sleeping for %d minute(s) until %02d:00\n", minutesUntilWake, WAKE_UP_TIME_HOUR);
  deepSleepForSeconds((uint32_t)minutesUntilWake * 60);
}

void updateDisplay(void) {
  if (!haveBoardData()) {
    // Nothing received since power-on. Until a sync has failed, leave the screen
    // alone; after that say so, rather than leave up whatever the panel showed
    // before the power-on (old departures, counting down from long ago).
    if (syncFailureCount() > 0 && lastDisplayedMode != DISPLAY_MODE_UNAVAILABLE) {
      Serial.println("No departures yet and the sync failed; showing unavailable image.");
      char url[64];
      showUnavailableImage(stopPageUrl(url, sizeof(url)),
                           lastSyncFailure() == SYNC_NO_SIM ? "No SIM card" : "No connection");
      lastDisplayedMode = DISPLAY_MODE_UNAVAILABLE;
    }
    return;
  }

  const uint32_t dataAge = getTimeSinceLastUpdate();
  if (dataAge > DISPLAY_STALE_SECONDS) {
    Serial.printf("Departures are %lu seconds old; showing unavailable image.\n", (unsigned long)dataAge);

    // Only update the display if we haven't already displayed the unavailable image
    if (lastDisplayedMode != DISPLAY_MODE_UNAVAILABLE) {
      char url[64];
      showUnavailableImage(stopPageUrl(url, sizeof(url)), "Data stale");
      lastDisplayedMode = DISPLAY_MODE_UNAVAILABLE;
    }
    return;
  }

  // Fresh or cached departures: count down from the current time
  drawBoard(false);
  lastDisplayedMode = DISPLAY_MODE_LIVE_DATA;
}

void loop() { }
