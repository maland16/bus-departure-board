#ifndef BATTERY_DRIVER_H
#define BATTERY_DRIVER_H

#include <Arduino.h>

/**
 * @brief Sample the solar & battery readings, once per wake; on the
 * PowerFeather also set up its charger. Call it early in each wake: on the
 * Adafruit Feather the sense pins are on ADC2, which is unreliable while WiFi
 * is on (the bus WiFi scan and OTA updates come later). How each board measures
 * its power is in board-config.h.
 * @param onUsb Plugged into a computer's USB (it mounted): the PowerFeather's
 * supply is then USB's 5 V, not the panel, so it doesn't apply the panel's
 * maintain voltage.
 */
void initBatteryDriver(bool onUsb);

// These return the voltages sampled in initBatteryDriver()
float getSolarVoltage(void);
float getBatteryVoltage(void);
void printVoltages(void);
bool isBatteryBelowCutoffVoltage(void);

/**
 * @brief Whether there's enough charge to spend on an OTA download over WiFi
 * (docs/ota.md).
 */
bool batteryOkForOta(void);

#endif // BATTERY_DRIVER_H
