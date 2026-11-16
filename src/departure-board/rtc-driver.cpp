#include "rtc-driver.h"

#include <string.h>

#define CLOCK_TIMEZONE ("EST5EDT,M3.2.0,M11.1.0")

ESP32Time rtc(0);
RTC_DATA_ATTR bool rtcValid = false; // Save in RTC memory so it persists across deep sleep cycles

bool getRTCValid() {
  return rtcValid;
}

static void printClock(void) {
  Serial.printf("Current time: %04d-%02d-%02d %02d:%02d:%02d\n",
  rtc.getYear(), rtc.getMonth() + 1, rtc.getDay(),
  rtc.getHour(true), rtc.getMinute(), rtc.getSecond());
}

void initClock()
{
  // The clock itself is set from each sync with the board server, see setClockFromEpoch()
  setenv("TZ", CLOCK_TIMEZONE, 1);
  tzset();
  printClock();
}

// Days since 1970-01-01 for a civil date (Howard Hinnant's days_from_civil).
// mktime() would apply the local timezone.
static int32_t daysFromCivil(int32_t y, uint32_t m, uint32_t d)
{
  y -= m <= 2;
  const int32_t era = (y >= 0 ? y : y - 399) / 400;
  const uint32_t yoe = (uint32_t)(y - era * 400);
  const uint32_t doy = (153 * (m + (m > 2 ? -3 : 9)) + 2) / 5 + d - 1;
  const uint32_t doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
  return era * 146097 + (int32_t)doe - 719468;
}

uint32_t epochFromCivilUtc(int year, int month, int day, int hour, int minute, int second)
{
  return (uint32_t)daysFromCivil(year, month, day) * 86400UL + hour * 3600UL + minute * 60UL + second;
}

void setClockFromEpoch(uint32_t epoch, const char *source)
{
  const int32_t correction = (int32_t)(epoch - rtc.getEpoch());
  rtc.setTime(epoch);
  if (rtcValid) {
    Serial.printf("Clock set from %s, corrected by %ld s\n", source, (long)correction);
  } else {
    Serial.printf("Clock set from %s\n", source);
  }
  rtcValid = true;
  printClock();
}
