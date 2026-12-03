#ifndef BUS_WIFI_H
#define BUS_WIFI_H

#include <Arduino.h>

// GP Metro buses broadcast WiFi networks named "Metro <bus>". Daytime wake-ups
// scan for them and record which buses were in range (wakeStats.busWifi), so
// the server gets a log of buses actually seen at the board's stop to compare
// with its predictions. A sample, not a complete log: a bus is in range for
// maybe 20-60 s and the board looks once every 90 s.
//
// WiFi must never be on while the modem is in an LTE burst (both on the 3.3 V
// rail: brownout risk), and the battery is sampled on ADC2, which WiFi
// disturbs, so it's sampled before the scan starts.

/**
 * @brief Start an async scan (WiFi on), unless the server turned scanning off
 * (ctl.bus_scan). Call busWifiScanFinish() before the modem wakes.
 */
void busWifiScanStart(void);

/**
 * @brief Wait for the scan started by busWifiScanStart() to end, record the
 * "Metro ..." networks it found and turn WiFi off. Does nothing if no scan is running.
 */
void busWifiScanFinish(void);

/**
 * @brief ctl.bus_scan from a sync response (kept in RTC memory; on by default).
 */
void busWifiSetEnabled(bool enabled);

#endif // BUS_WIFI_H
