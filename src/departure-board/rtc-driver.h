#ifndef RTC_DRIVER_H
#define RTC_DRIVER_H

#include <time.h>
#include <esp_attr.h>
#include <ESP32Time.h>

extern ESP32Time rtc;
extern bool rtcValid;

void initClock();
bool getRTCValid();

/**
 * @brief Set the clock (epoch seconds, UTC). `source` is for the log line.
 * The board server's "now" in every sync response is the usual source.
 */
void setClockFromEpoch(uint32_t epoch, const char *source);

/**
 * @brief Epoch seconds for a UTC civil date and time (newlib has no timegm()).
 */
uint32_t epochFromCivilUtc(int year, int month, int day, int hour, int minute, int second);

#endif // RTC_DRIVER_H
