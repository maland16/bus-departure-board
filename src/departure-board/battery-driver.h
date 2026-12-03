#ifndef BATTERY_DRIVER_H
#define BATTERY_DRIVER_H

#include <Arduino.h>

/**
 * @brief Set up the ADC and sample solar & battery voltages.
 * Call it early in each wake: the sense pins are on ADC2, which is
 * unreliable while WiFi is on (the bus WiFi scan and OTA updates come later).
 */
void initBatteryDriver(void);

// These return the voltages sampled in initBatteryDriver()
float getSolarVoltage(void);
float getBatteryVoltage(void);
void printVoltages(void);
bool isBatteryBelowCutoffVoltage(void);

/**
 * @brief Whether there's enough charge to spend on an OTA download over WiFi
 * (docs/ota.md). The PowerFeather will answer this from its fuel gauge.
 */
bool batteryOkForOta(void);

#endif // BATTERY_DRIVER_H
