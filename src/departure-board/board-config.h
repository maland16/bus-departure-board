#ifndef BOARD_CONFIG_H
#define BOARD_CONFIG_H

// Pin assignments for each supported board, chosen from the core's board macro
// (-DARDUINO_<build.board>, which follows from the sketch.yaml profile's FQBN).
// A board with no section here doesn't build, rather than silently driving the
// wrong pins: the same GPIO number lands on a different header pin, or on one of
// the board's own signals, from one Feather to another.
//
// Each board's wiring is in docs/display.md (e-paper) and docs/lte.md (modem).

#include <Arduino.h>

#if defined(ARDUINO_ADAFRUIT_FEATHER_ESP32S3_NOPSRAM)
// ---- Adafruit ESP32-S3 Feather, 8 MB flash, no PSRAM ------------------------
// The core's variant doesn't name the D pins, so these are GPIO numbers; on this
// board they match the header labels.
#define BOARD_NAME "Adafruit Feather ESP32-S3"

// E-paper (SPI on the variant's SCK = GPIO36, MOSI = GPIO35)
#define EPD_CS_PIN (11)          // D11
#define EPD_DC_PIN (10)          // D10
#define EPD_RST_PIN (9)          // D9
#define EPD_BUSY_PIN (6)         // D6

// SIM7080G modem
#define LTE_RX_PIN (RX)          // GPIO38, to the module's TXD
#define LTE_TX_PIN (TX)          // GPIO39, to the module's RXD
#define LTE_PWRKEY_PIN (5)       // D5
#define LTE_STATUS_PIN (-1)      // not wired

#elif defined(ARDUINO_ESP32S3_POWERFEATHER_V2)
// ---- ESP32-S3 PowerFeather V2 ------------------------------------------------
// The same header positions as the Adafruit Feather except the e-paper's CS: D11
// is GPIO45 here, a strapping pin (it selects the flash supply voltage at reset),
// and CS idles high, so CS moves next door to D12.
// Header pins to leave alone: the board uses GPIO5 (INT, the charger interrupt),
// GPIO21 (ALARM, the fuel gauge), GPIO47/48 (SDA1/SCL1, its I2C), GPIO46 (LED, a
// strapping pin) and GPIO0 (BTN).
#define BOARD_NAME "ESP32-S3 PowerFeather V2"

// E-paper (SPI on the variant's SCK = GPIO39, MOSI = GPIO40)
#define EPD_CS_PIN (D12)         // GPIO12
#define EPD_DC_PIN (D10)         // GPIO18
#define EPD_RST_PIN (D9)         // GPIO17
#define EPD_BUSY_PIN (D6)        // GPIO16

// SIM7080G modem
#define LTE_RX_PIN (RX)          // GPIO42, to the module's TXD
#define LTE_TX_PIN (TX)          // GPIO44, to the module's RXD
#define LTE_PWRKEY_PIN (D5)      // GPIO15 (an RTC GPIO, so it can be held low through deep sleep)
#define LTE_STATUS_PIN (-1)      // not wired

#elif defined(ARDUINO_ESP32S3_POWERFEATHER)
#error "PowerFeather V1 isn't supported (only V2 supports LiFePO4 cells): build for Revision=V2"

#else
#error "board-config.h has no pin assignments for this board: add a section for it"
#endif

#endif // BOARD_CONFIG_H
