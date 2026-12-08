# E-Ink Display

The board uses a Good Display **GDEM075T41WT**, a 7.5" black/white, wide-temperature e-paper panel.

Product page: https://www.good-display.com/product/700.html

## Specs

| | |
| - | - |
| Model | GDEM075T41WT (Good Display serial 100750T4MW) |
| Size | 7.5" |
| Colors | Black / white |
| Resolution | 800 x 480 (124 DPI) |
| Driver IC | UC8179 |
| Interface | SPI, 3.3V supply and logic |
| Operating temperature | -25°C to 50°C (the product page also lists -20°C to 50°C in one place) |
| Full refresh time | 4 s, tested at 25°C ambient |
| Partial / fast refresh | Not listed on the product page |

The product page also notes that dense graphics can look grainy at 30-50°C, and that the screen flickers several times during a full refresh. Both are normal for this panel.

## Firmware

- **Driver class:** there's no GxEPD2 driver class specifically for this panel, so the firmware uses `GxEPD2_750_GDEY075T7` (also 800x480 with a UC8179). Full refreshes use the waveform stored in the panel itself (OTP), so they get this panel's own wide-temperature timing. That's why a full refresh takes about 4 s, not the 1.2 s GxEPD2 lists for the GDEY075T7.
- **Partial refresh is untested on this panel.** GxEPD2's fast partial mode for the GDEY075T7 forces the controller's temperature setting to 110 to select a fast waveform from OTP. It's unknown whether this panel's OTP has one, and forcing the temperature turns off temperature compensation, which matters in the cold. Bench test it (including near freezing) before relying on it.
- **Refresh timing:** GxEPD2 prints how long each refresh takes to serial, e.g. `_Update_Full : 4xxxxxx` (in microseconds).
- **What's drawn:** the firmware gets the stop's departures as JSON in each LTE sync with the board server (`POST /v1/boards/<device>/sync`, see `server/README.md`) and draws them as text with the Adafruit GFX FreeSans fonts, in portrait (`setRotation(3)`). The layout is in `drawScreen()` in `display-driver.cpp`.

## Wiring

From the `EPD_*_PIN` defines in `src/departure-board/board-config.h`. The two boards use the same header positions
except CS: on the PowerFeather, D11 is GPIO45, a strapping pin, so CS moves to D12.

The panel connects to the board through an adapter board:
- **Departure board 1 (Adafruit Feather):** a Waveshare e-Paper Driver HAT (pins SCLK, DIN, CS, DC, RST, BUSY), with its PWR pin tied high so the display is always powered.
- **Departure board 2 (PowerFeather):** a Good Display DESPI-C02 (pins SCK, SDI, CS, D/C, RES, BUSY, GND, 3.3V).

The full wiring for each board, generated from `board-config.h`, is in [electricalTopology.md](electricalTopology.md).

| Display | Adafruit ESP32-S3 Feather | ESP32-S3 PowerFeather V2 |
| - | - | - |
| CS | D11 (GPIO 11) | **D12** (GPIO 12) |
| DC | D10 (GPIO 10) | D10 (GPIO 18) |
| RST | D9 (GPIO 9) | D9 (GPIO 17) |
| BUSY | D6 (GPIO 6) | D6 (GPIO 16) |
| SCK | SCK (GPIO 36) | SCK (GPIO 39) |
| MOSI / DIN | MO (GPIO 35) | MO (GPIO 40) |
