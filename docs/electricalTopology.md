# Electrical Topology

The electrical design is based around a 10 watt solar panel, 1 large LiFePo4 cell, a charge controller, and a 3.3 V
rail that powers the ESP32, the e-ink display and the LTE modem. There are two builds of the board that share the
panel, cell, display and modem and differ in the microcontroller board, how the cell is charged and the display's
adapter board:

| | Departure board 1: [Adafruit ESP32-S3 Feather](#adafruit-esp32-s3-feather-build) | Departure board 2: [ESP32-S3 PowerFeather V2](#esp32-s3-powerfeather-v2-build) |
| - | - | - |
| Charger | wagiminator LiFePO4 power board (CN3058E, linear) | On the PowerFeather: BQ25628E (buck), with the panel's maintain voltage set by the firmware |
| 3.3 V rail | Separate TPS63020 buck-boost module | On the PowerFeather: TPS631013 buck-boost, 1 A, on the 3V3 pin |
| Battery & panel readings | Resistor dividers into A0/A1 | MAX17260 fuel gauge (cell) and the charger's ADC (panel), over I2C |
| Display adapter | Waveshare e-Paper Driver HAT, PWR tied high | Good Display DESPI-C02 |
| Build profile (`sketch.yaml`) | `feather_esp32s3` (default) | `powerfeather_v2` |

```mermaid
graph TD;

    A["10W 6V nominal solar panel"] --> B["Charge controller"];
    subgraph ide1 [Waterproof enclosure]
    B <--> D["LiFePo4 Cell"]
    B --> R["3.3V regulator"]
    R -->|"Regulated 3.3V"| C[ESP32, E-Ink Display, SIM7080G LTE module];
    C -->|"Battery & Solar voltage sensing"| B
    end
```

The pins for each board are `#define`s in [board-config.h](../src/departure-board/board-config.h); a board without a
section there doesn't build. Each board's wiring drawing and header checklist below are generated from it by
[tools/schematics/draw_schematics.py](../tools/schematics/draw_schematics.py): for each `sketch.yaml` profile it gets
the board macro and pin names from arduino-cli and compiles `board-config.h` on the host, so the drawings show what
the firmware drives. After changing a pin, rerun it (setup is in its docstring); the pre-commit hook from
`tools/install-git-hooks.sh` refuses a commit that leaves them stale. What the firmware doesn't know (adapter
boards, the charger) is in the script. The display's wiring is also in [display.md](display.md) and the modem's in
[lte.md](lte.md).

### Solar Power

10W was chosen as a conservative target for powering through long stretches of cold, overcast, short winter days.

### Battery Storage

Both builds use a Gotion IFR32135-15Ah: a 32140-size LiFePO4 cell, 15 Ah nominal.

LiFePo4 was chosen due to its relatively high power density, safety, and availability. Here are some other options I explored and their pros/cons as relevant to this application:
- Sealed Lead Acid
    - Pros: Robust proven extremely stable chemistry, practically no safety risks, inexpensive, low temp charging and happy to be float charged off of solar
    - Cons: Low power/capacity density, higher voltage
- LiPo
    - Pros: Power density is great, lots of available form factors, cell configurations, and management circuits
    - Cons: Safety concerns around operating in an enclosure that will be exposed to sun on hot days. Performance suffers in cold weather (can't be charged or discharged too far below freezing)
- LTO
    - Pros: Incredible stability & robustness while maintaining decent power density. Can be charged/discharged below freezing.
    - Cons: Pricey! Low cell voltage makes it hard to design around, and management circuits are not widely available.

LiFePo4 strikes a good balance between a lot of the factors listed above. It has decent stability, can be discharged below freezing, is widely available, and there are management chips that are designed around it (see below). It isn't technically supposed to be charged below freezing, but it will be operating at quite low current and I'm not worried about a little bit of lithium plating/degradation.

The cell's 2.5-3.65 V range straddles 3.3 V, so the 3.3 V rail needs a buck-boost regulator rather than an LDO: for
most of its charge the cell sits at 3.2-3.3 V, below what an LDO needs to make 3.3 V. Both builds use one.

### LTE module

The ModuleFun SIM7080G module runs from the 3.3 V rail in both builds: its VCC pin goes straight to the modem's VBAT (rated
2.7-4.8 V, no regulator on the module) and its UART is level-shifted to VCC. LTE-M transmit bursts draw up to
~0.5 A for tens of milliseconds, so the rail must hold up through them; a rise in `brownout_count` in telemetry
after the modem went in would point at the regulator. The firmware never runs WiFi (OTA updates) during an LTE sync,
so the two radios don't transmit on the rail together ([ota.md](ota.md)). Wiring and power modes are in [lte.md](lte.md).

## Adafruit ESP32-S3 Feather build

Departure board 1, the deployed one ([V1-internals.jpg](V1-internals.jpg)). The panel charges the cell through
wagiminator's [LiFePO4_Power_Board_LS_3V3](https://github.com/wagiminator/Power-Boards/tree/master/LiFePO4_Power_Board_LS_3V3),
whose CN3058E is a linear charger, set to 1 A: the panel is on its **VIN**, the cell on **BAT**, and its **VOUT**
feeds a TPS63020 buck-boost module that makes the 3.3 V rail. The rail goes into the Feather's **3V** pin, bypassing
the Feather's own regulator; the Feather's BAT/JST input and its LiPo charger are unused. The firmware reads the cell
and panel voltages through two resistor dividers into ADC pins. The display is on a Waveshare e-Paper Driver HAT,
whose **PWR** pin (its power switch) is tied high so the display is always powered.

### Wiring

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="schematics/adafruit-feather-dark.svg">
  <img alt="Adafruit ESP32-S3 Feather build wiring" src="schematics/adafruit-feather.svg">
</picture>

The voltage readings (purple in the drawing):

| Reading | Divider (top / bottom) | Ratio | Feather pin | Full scale at the pin |
| - | - | - | - | - |
| Cell | 100 kΩ / 100 kΩ | ÷2 | A0 (GPIO18) | 3.65 V → 1.83 V |
| Panel | 33 kΩ / 16.5 kΩ | ÷3 | A1 (GPIO17) | ~7.5 V open circuit → 2.5 V |

A0 and A1 are ADC2 pins, which can't be read reliably while WiFi is on, so both are sampled once at the start of each
wake-up, before the bus WiFi scan or an OTA update ([battery-driver.cpp](../src/departure-board/battery-driver.cpp)).
The 100 kΩ dividers draw ~16 µA from the cell continuously, deep sleep included.

### Header checklist

<!-- generated: feather_esp32s3 pins (tools/schematics/draw_schematics.py) -->
| Header pin | GPIO | Connects to |
| - | - | - |
| 3V |  | 3.3 V rail in, from the TPS63020 |
| GND |  | Common ground |
| A0 | 18 | Cell divider (100k / 100k) |
| A1 | 17 | Panel divider (33k / 16.5k) |
| SCK | 36 | E-paper SCLK |
| MO | 35 | E-paper DIN |
| D11 | 11 | E-paper CS |
| D10 | 10 | E-paper DC |
| D9 | 9 | E-paper RST |
| D6 | 6 | E-paper BUSY |
| TX | 39 | Modem RXD (pin 3) |
| RX | 38 | Modem TXD (pin 2) |
| D5 | 5 | Modem PWR (pin 9), active high; an RTC GPIO, so it can be held low through deep sleep |
<!-- end generated -->

## ESP32-S3 PowerFeather V2 build

Departure board 2, the second revision (branch `powerfeather-v2`). The
[PowerFeather V2](https://docs.powerfeather.dev) carries the charger, fuel gauge and 3.3 V regulator itself, so the
separate charger board, regulator and dividers go away: the panel goes to the **VDC** header pin, the cell to the
battery connector, and the display and modem run from the **3V3** header pin. The display connects through a Good
Display DESPI-C02 adapter. Only V2 supports LiFePO4 cells; V1 builds stop with an error.

### Wiring

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="schematics/powerfeather-v2-dark.svg">
  <img alt="ESP32-S3 PowerFeather V2 build wiring" src="schematics/powerfeather-v2.svg">
</picture>

The same header positions as the Feather build except the e-paper's CS: D11 is GPIO45 here, a strapping pin (it
selects the flash voltage at reset), and CS idles high, so CS moves next door to D12. The D pins are on different
GPIOs than on the Adafruit board.

The firmware reads the cell from the fuel gauge and the panel from the charger's ADC, over the board's internal I2C,
through the PowerFeather SDK ([battery-driver.cpp](../src/departure-board/battery-driver.cpp)). It sets the charger up
on every boot, since a power-on or the restart into a new OTA image brings it back to the SDK's defaults (charging off):

| Setting | Value | Why |
| - | - | - |
| Battery type | `Generic_LFP`, 15000 mAh | 3.6 V LiFePO4 charge voltage |
| Charge current | 2000 mA | The charger's maximum; the 10 W panel gives ~2.5 A at the cell's voltage at best |
| Maintain voltage (VINDPM) | 5.5 V | The charger draws less current to hold its input here: near the 6 V panel's maximum power point. To tune from the readings once it's outdoors |

Things to know about this build:
- **The 3V3 pin's 1 A is shared** by the ESP32, the display and the modem's ~0.5 A TX bursts. Whether it holds up is
  still to be checked on the bench (`brownout_count`); the fallback is to feed the modem's VCC from the cell (VBAT
  header pin) instead, which is inside the modem's 2.7-4.8 V range.
- **Low light:** the CN3058E on the Feather build charges with the panel dragged down to ~3.9 V on overcast days. The
  BQ25628E won't pull the panel below its maintain voltage (4.6 V at the lowest), so how the two compare on dark days
  is still to be measured.
- **Charging is from the panel only; USB is for data.** The 5.5 V maintain voltage is above USB's 5 V, so on USB the
  charger takes next to nothing and the board runs on its cell. **Keep the cell connected on the bench:** a board
  without one loses power as soon as the firmware sets up the charger, and stays off until USB is replugged (the
  charger, powered from USB, keeps the setting through the ESP32's resets). With a battery attached, replugging USB
  doesn't reset the ESP32; press RST if a new upload doesn't start.

### Header checklist

<!-- generated: powerfeather_v2 pins (tools/schematics/draw_schematics.py) -->
| Header pin | GPIO | Connects to |
| - | - | - |
| VDC |  | Solar panel + |
| Battery connector |  | LiFePO4 cell |
| 3V3 |  | 3.3 V out to the Good Display DESPI-C02 and the modem's VCC (pin 1) |
| GND |  | Common ground (panel −, display, modem) |
| SCK | 39 | E-paper SCK |
| MO | 40 | E-paper SDI |
| D12 | 12 | E-paper CS |
| D10 | 18 | E-paper D/C |
| D9 | 17 | E-paper RES |
| D6 | 16 | E-paper BUSY |
| TX | 44 | Modem RXD (pin 3) |
| RX | 42 | Modem TXD (pin 2) |
| D5 | 15 | Modem PWR (pin 9), active high; an RTC GPIO, so it can be held low through deep sleep |

Leave these alone: A3 (IO3, strapping), D11 (IO45, strapping), BTN (IO0, strapping), INT (IO5), EN (IO7), ALARM (IO21), LED (IO46, strapping), SDA1 (IO47), SCL1 (IO48).
<!-- end generated -->
