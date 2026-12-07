#include "battery-driver.h"

#include "board-config.h"

#define BATTERY_CUTOFF_VOLTAGE (2.7f)
// LiFePO4 sits around 3.2-3.3 V for most of its charge; below this it's in the
// last ~15%, and a WiFi download (~150 mA for up to a minute) can wait for sun
#define OTA_MIN_BATTERY_VOLTAGE (3.1f)

// Sampled once in initBatteryDriver(), at the start of the wake, and served from
// then on
static float solarVoltage = 0.0f;
static float batteryVoltage = 0.0f;

#if defined(BOARD_POWER_ADC_DIVIDERS)
// ---- Voltages through resistor dividers on two ADC pins ---------------------
// The Feather's A0/A1 are ADC2 pins, which can't be read reliably while WiFi is
// running (the bus WiFi scan, OTA updates), hence the one sample at boot.

static float readVoltageForPin(uint8_t pin, float topOhms, float bottomOhms) {
  const int adcReadingMv = analogReadMilliVolts(pin);
  if (adcReadingMv <= 0) {
    return 0.0f;
  }

  const float dividerRatio = (topOhms + bottomOhms) / bottomOhms;
  return (adcReadingMv / 1000.0f) * dividerRatio;
}

void initBatteryDriver(bool onUsb) {
  (void)onUsb;
  pinMode(SOLAR_ADC_PIN, INPUT);
  pinMode(BATTERY_ADC_PIN, INPUT);
  analogReadResolution(12);
  analogSetPinAttenuation(SOLAR_ADC_PIN, ADC_11db);
  analogSetPinAttenuation(BATTERY_ADC_PIN, ADC_11db);

  solarVoltage = readVoltageForPin(SOLAR_ADC_PIN, SOLAR_DIVIDER_TOP_OHMS, SOLAR_DIVIDER_BOTTOM_OHMS);
  batteryVoltage = readVoltageForPin(BATTERY_ADC_PIN, BATTERY_DIVIDER_TOP_OHMS, BATTERY_DIVIDER_BOTTOM_OHMS);
}

// A failed ADC read is 0 V, and counts as a flat battery
static bool batteryVoltageKnown(void) {
  return true;
}

void printVoltages(void) {
  Serial.printf("Solar voltage: %.2f V\n", getSolarVoltage());
  Serial.printf("Battery voltage: %.2f V\n", getBatteryVoltage());
}

#elif defined(BOARD_POWER_POWERFEATHER)
// ---- The PowerFeather's charger (BQ25628E) and fuel gauge (MAX17260) ---------
// Read over I2C through the PowerFeather SDK. The panel is on VDC, so the
// "supply" readings are the panel's.

#include <PowerFeather.h>

using PowerFeather::Board;
using PowerFeather::Mainboard;
using PowerFeather::Result;

// The lowest maintain voltage the charger takes, below USB's 5 V
#define USB_MAINTAIN_VOLTAGE (4.6f)

static bool powerInitOk = false;
static bool batteryRead = false;      // batteryVoltage is a reading, not the 0 it starts at
static float batteryCurrentMa = 0.0f; // + charging, - discharging
static float supplyCurrentMa = 0.0f;
static int chargePercent = -1;        // the fuel gauge's estimate, -1 = no reading
static uint32_t sampleMs = 0;         // how long init and the readings took

static bool ok(const char *what, Result result) {
  if (result != Result::Ok) {
    Serial.printf("Power: %s failed (%d)\n", what, (int)result);
    return false;
  }
  return true;
}

void initBatteryDriver(bool onUsb) {
  const uint32_t start = millis();

  // Board.init() keeps the charger settings set below across deep sleep, but
  // after a power-on, or the restart into a new OTA image, it programs the SDK's
  // safe defaults instead (charging off, 40 mA). So they're set on every boot:
  // a few I2C writes. Every charger call also checks whether the charger has
  // reset itself (its watchdog bit) and if so re-applies the whole configuration,
  // the 3.6 V LiFePO4 charge voltage included: a reset charger targets 4.2 V.
  //
  // The maintain voltage is the panel's only when the panel is the supply. The
  // charger can't tell USB from the panel, and above USB's 5 V it cuts the input
  // current to next to nothing: the board then runs on the battery, and without
  // one it loses power, and stays off, since the charger (powered from USB) keeps
  // the setting through the ESP32's resets. So on a computer's USB it's the
  // charger's floor, 4.6 V, which USB clears. A USB charger (no data) doesn't
  // mount, so it gets the panel's: don't power a board without its battery that way.
  powerInitOk = ok("init", Board.init(BATTERY_CAPACITY_MAH, Mainboard::BatteryType::Generic_LFP));
  if (powerInitOk) {
    ok("set maintain voltage", Board.setSupplyMaintainVoltage(onUsb ? USB_MAINTAIN_VOLTAGE : SOLAR_MAINTAIN_VOLTAGE));
    ok("set charge current", Board.setBatteryChargingMaxCurrent(BATTERY_CHARGE_CURRENT_MA));
    ok("enable charging", Board.enableBatteryCharging(true));

    float v = 0.0f;
    if (ok("supply voltage", Board.getSupplyVoltage(v))) solarVoltage = v;
    ok("supply current", Board.getSupplyCurrent(supplyCurrentMa));
    // From the fuel gauge, or the charger's ADC when the fuel gauge doesn't answer
    batteryRead = ok("battery voltage", Board.getBatteryVoltage(v));
    if (batteryRead) batteryVoltage = v;
    ok("battery current", Board.getBatteryCurrent(batteryCurrentMa));
    uint8_t percent = 0;
    if (ok("battery charge", Board.getBatteryCharge(percent))) chargePercent = percent;
  }

  sampleMs = millis() - start;
}

// When the I2C readings fail, the battery isn't treated as flat: that would put
// the board in the low-battery sleep for good on a fault it can't see past
static bool batteryVoltageKnown(void) {
  return batteryRead;
}

void printVoltages(void) {
  if (!powerInitOk) {
    Serial.println("Power: no readings, the PowerFeather SDK didn't initialize");
    return;
  }
  Serial.printf("Solar: %.2f V, %.0f mA\n", getSolarVoltage(), supplyCurrentMa);
  Serial.printf("Battery: %.3f V%s, %.1f mA, %d%%\n", getBatteryVoltage(), batteryRead ? "" : " (no reading)",
                batteryCurrentMa, chargePercent);
  Serial.printf("Power readings took %lu ms\n", (unsigned long)sampleMs);
}

#endif

float getSolarVoltage(void) {
  return solarVoltage;
}

float getBatteryVoltage(void) {
  return batteryVoltage;
}

bool isBatteryBelowCutoffVoltage(void) {
  return batteryVoltageKnown() && getBatteryVoltage() < BATTERY_CUTOFF_VOLTAGE;
}

bool batteryOkForOta(void) {
  return batteryVoltageKnown() && getBatteryVoltage() >= OTA_MIN_BATTERY_VOLTAGE;
}
