#!/usr/bin/env python3
"""Draw the wiring schematics and header checklists in docs/electricalTopology.md.

The pins come from the firmware itself, not from this script. For each build profile in
src/departure-board/sketch.yaml, arduino-cli gives the board's ARDUINO_* macro, its build
flags and its variant (the core's pins_arduino.h); a small probe program is compiled on this
machine with board-config.h and prints the pins and power settings. Header labels (D12, RX,
A0, ...) come from the variant. What the firmware doesn't know (the display adapter, the
charger board) is in BOARDS below.

Writes docs/schematics/<board>.svg (and <board>-dark.svg, for GitHub's dark themes) and the tables between the
"<!-- generated: <profile> pins -->" markers in docs/electricalTopology.md.

Needs arduino-cli with the esp32 core and both profiles' platforms installed (any firmware
build does that), g++, and schemdraw. Setup, once (uv, as for the server):

    cd tools/schematics
    uv venv .venv && uv pip install --python .venv/bin/python -r requirements.txt

Then, from anywhere:

    tools/schematics/.venv/bin/python tools/schematics/draw_schematics.py           # regenerate
    tools/schematics/.venv/bin/python tools/schematics/draw_schematics.py --check   # exit 1 if stale

tools/install-git-hooks.sh installs a pre-commit hook that runs --check when board-config.h,
sketch.yaml or these files are part of a commit.
"""

import argparse
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import textwrap
from dataclasses import dataclass, field
from pathlib import Path

import schemdraw
import schemdraw.elements as elm

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
FW = ROOT / "src" / "departure-board"
DOC = ROOT / "docs" / "electricalTopology.md"
OUT_DIR = ROOT / "docs" / "schematics"

# ---- What the firmware doesn't know -------------------------------------------

WAVESHARE_HAT = {
    "title": "Waveshare e-Paper Driver HAT",
    "pins": {"SCK": "SCLK", "MOSI": "DIN", "CS": "CS", "DC": "DC", "RST": "RST", "BUSY": "BUSY"},
    "vcc": "VCC", "gnd": "GND",
    "pwr": "PWR",  # the HAT's power switch input: tied to VCC (always on)
}
DESPI_C02 = {
    "title": "Good Display DESPI-C02",
    "pins": {"SCK": "SCK", "MOSI": "SDI", "CS": "CS", "DC": "D/C", "RST": "RES", "BUSY": "BUSY"},
    "vcc": "3.3V", "gnd": "GND",
    "pwr": None,
}

BOARDS = {
    # sketch.yaml profile: the hardware around the board
    "feather_esp32s3": {
        "svg": "adafruit-feather.svg",
        "title": "Departure board 1: Adafruit ESP32-S3 Feather",
        "subtitle": "wagiminator LiFePO4 board (CN3058E linear charger) and a TPS63020 buck-boost into the Feather's 3V pin",
        "display": WAVESHARE_HAT,
        # The core's variant doesn't name this board's D pins; on its silkscreen Dn is GPIOn
        "header_d_pins": (5, 6, 9, 10, 11, 12, 13),
        "cell": "IFR32135, 15 Ah",
        "notes": ["3V is fed by the TPS63020: the Feather's own regulator, BAT/JST and LiPo charger are unused."],
        "legend": [],
    },
    "powerfeather_v2": {
        "svg": "powerfeather-v2.svg",
        "title": "Departure board 2: ESP32-S3 PowerFeather V2",
        "subtitle": "Charger, fuel gauge and 3.3 V regulator are on the PowerFeather; the display and modem run from its 3V3 pin",
        "display": DESPI_C02,
        "header_d_pins": (),
        "cell": None,  # from BATTERY_CAPACITY_MAH
        "notes": [],
        "legend": ["The 3V3 pin's 1 A is shared by the ESP32, display and modem TX bursts (~0.5 A): if it sags, the "
                   "modem's VCC moves to the cell (VBAT)."],
    },
}

# ESP32-S3 facts
STRAPPING_GPIOS = {0, 3, 45, 46}
ADC2_GPIOS = set(range(11, 21))
RTC_GPIOS = set(range(0, 22))
# Variant names for pins a board uses itself
BOARD_OWN_PINS = {"INT": "charger interrupt", "ALARM": "fuel gauge alarm", "LED": "LED", "BTN": "button",
                  "SDA1": "board I2C", "SCL1": "board I2C", "EN": "FeatherWing enable"}

PIN_MACROS = ["EPD_CS_PIN", "EPD_DC_PIN", "EPD_RST_PIN", "EPD_BUSY_PIN",
              "LTE_RX_PIN", "LTE_TX_PIN", "LTE_PWRKEY_PIN", "LTE_STATUS_PIN", "SCK", "MOSI"]

PROBE = r"""
#include <cstdio>
#include "board-config.h"
#define P(name) printf(#name "=%d\n", (int)(name))
#define F(name) printf(#name "=%g\n", (double)(name))
int main() {
  printf("BOARD_NAME=%s\n", BOARD_NAME);
  P(EPD_CS_PIN); P(EPD_DC_PIN); P(EPD_RST_PIN); P(EPD_BUSY_PIN);
  P(LTE_RX_PIN); P(LTE_TX_PIN); P(LTE_PWRKEY_PIN); P(LTE_STATUS_PIN);
  P(SCK); P(MOSI);
#if defined(BOARD_POWER_ADC_DIVIDERS)
  printf("POWER=adc_dividers\n");
  P(BATTERY_ADC_PIN); F(BATTERY_DIVIDER_TOP_OHMS); F(BATTERY_DIVIDER_BOTTOM_OHMS);
  P(SOLAR_ADC_PIN); F(SOLAR_DIVIDER_TOP_OHMS); F(SOLAR_DIVIDER_BOTTOM_OHMS);
#elif defined(BOARD_POWER_POWERFEATHER)
  printf("POWER=powerfeather\n");
  P(BATTERY_CAPACITY_MAH); P(BATTERY_CHARGE_CURRENT_MA); F(SOLAR_MAINTAIN_VOLTAGE);
#else
  printf("POWER=unknown\n");
#endif
  return 0;
}
"""


# ---- Reading board-config.h ---------------------------------------------------

@dataclass
class Board:
    profile: str
    hw: dict
    values: dict
    variant_names: dict = field(default_factory=dict)  # gpio -> [names]

    @property
    def name(self):
        return self.values["BOARD_NAME"]

    @property
    def power(self):
        return self.values["POWER"]

    def pin(self, macro):
        return int(self.values[macro])

    def num(self, macro):
        return float(self.values[macro])

    def header(self, gpio):
        """The header pin's silkscreen name for a GPIO, or None."""
        names = self.variant_names.get(gpio, [])
        for n in names:
            if re.fullmatch(r"D\d+", n):
                return n
        if gpio in self.hw["header_d_pins"]:
            return f"D{gpio}"
        for n, label in (("TX", "TX"), ("RX", "RX"), ("SCK", "SCK"), ("MOSI", "MO"), ("MISO", "MI")):
            if n in names:
                return label
        for n in names:
            if re.fullmatch(r"A[0-5]", n):
                return n
        return None

    def label(self, gpio):
        h = self.header(gpio)
        return f"{h} / IO{gpio}" if h else f"IO{gpio}"

    def own_pins(self):
        """[(name, gpio, use)] for the pins the board uses itself."""
        out = []
        for name, use in BOARD_OWN_PINS.items():
            for gpio, names in self.variant_names.items():
                if name in names:
                    out.append((name, gpio, use))
        return sorted(out, key=lambda t: t[1])


def run(cmd, **kw):
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if r.returncode:
        sys.exit(f"{' '.join(map(str, cmd[:4]))} ... failed:\n{r.stdout}{r.stderr}")
    return r.stdout


def load_board(profile, board_config):
    props = {}
    for line in run(["arduino-cli", "compile", "--show-properties", "--profile", profile, str(FW)]).splitlines():
        k, _, v = line.partition("=")
        props[k] = v
    variant = Path(props["build.variant.path"])
    defines = [f"-DARDUINO_{props['build.board']}"]
    defines += [f for f in shlex.split(props.get("build.extra_flags", "")) if f.startswith("-D")]

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        shutil.copy(board_config, tmp / "board-config.h")
        (tmp / "probe.cpp").write_text(PROBE)
        run(["g++", "-std=c++17", "-w", *defines, "-I", str(HERE / "stubs"), "-I", str(variant), "-I", str(tmp),
             str(tmp / "probe.cpp"), "-o", str(tmp / "probe")])
        out = run([str(tmp / "probe")])
    values = dict(line.split("=", 1) for line in out.splitlines())

    names = {}
    for name, gpio in re.findall(r"static\s+const\s+uint8_t\s+(\w+)\s*=\s*(\d+)\s*;",
                                 (variant / "pins_arduino.h").read_text()):
        names.setdefault(int(gpio), []).append(name)

    board = Board(profile, BOARDS[profile], values, names)
    check_pins(board)
    return board


def check_pins(b):
    """Refuse to draw wiring the board can't take."""
    used = {m: b.pin(m) for m in PIN_MACROS if b.pin(m) >= 0}
    if b.power == "adc_dividers":
        used.update(BATTERY_ADC_PIN=b.pin("BATTERY_ADC_PIN"), SOLAR_ADC_PIN=b.pin("SOLAR_ADC_PIN"))
    own = {gpio: name for name, gpio, _ in b.own_pins()}
    problems = []
    seen = {}
    for macro, gpio in used.items():
        if gpio in seen:
            problems.append(f"{macro} and {seen[gpio]} are both GPIO{gpio}")
        seen[gpio] = macro
        if gpio in own:
            problems.append(f"{macro} is GPIO{gpio}, the board's own {own[gpio]} pin")
        if gpio in STRAPPING_GPIOS:
            problems.append(f"{macro} is GPIO{gpio}, a strapping pin")
    if b.power == "unknown":
        problems.append("board-config.h defines no BOARD_POWER_* mode")
    if problems:
        sys.exit(f"{b.profile} ({b.name}): " + "; ".join(problems))


def kohm(ohms):
    return f"{ohms / 1000:g}k"


# ---- Drawing helpers ----------------------------------------------------------

RAIL = "#c0392b"    # regulated 3.3 V
RAW = "#d35400"     # panel and cell, unregulated
SENSE = "#7d3c98"   # divider outputs into the ADC
SIGNAL = "#1f4e9a"  # logic signals
INK = "#222222"
MUTED = "#666666"

# The SVGs have no background, so each board also gets a <name>-dark.svg for GitHub's dark
# themes (the doc picks one with <picture>). Light colour -> dark colour, GitHub's dark palette.
# "black" is schemdraw's default for lines, symbols and text.
DARK = {"black": "#e6edf3", INK: "#e6edf3", MUTED: "#9198a1", SIGNAL: "#58a6ff",
        RAIL: "#ff7b72", RAW: "#ffa657", SENSE: "#d2a8ff"}


def to_dark(svg):
    """Recolour an SVG drawn in the light palette for a dark background."""
    def swap(m):
        return m.group(1) + DARK.get(m.group(2), m.group(2))
    return re.sub(r'((?:fill|stroke)(?:="|:))(black|#[0-9a-fA-F]{6})', swap, svg)


LIGHT_BG, DARK_BG = "#ffffff", "#0d1117"  # GitHub's light and dark page backgrounds


def with_background(svg, color, pad=14):
    """Put the drawing on an opaque panel, padded. GitHub picks the light or dark copy itself
    (<picture> in the doc), and doesn't always pick the one matching its theme: with its own
    background, whichever copy it shows stays readable."""
    m = re.match(r'<svg ([^>]*?)height="([\d.]+)pt" width="([\d.]+)pt" viewBox="([-\d.]+) ([-\d.]+) ([\d.]+) ([\d.]+)"', svg)
    if not m:
        sys.exit("unexpected SVG header from schemdraw: update with_background()")
    attrs, x, y, w, h = m.group(1), *(float(v) for v in m.group(4, 5, 6, 7))
    x, y, w, h = x - pad, y - pad, w + 2 * pad, h + 2 * pad
    head = (f'<svg {attrs}height="{h:g}pt" width="{w:g}pt" viewBox="{x:g} {y:g} {w:g} {h:g}">'
            f'<rect x="{x:g}" y="{y:g}" width="{w:g}" height="{h:g}" rx="8" fill="{color}" />')
    return head + svg[m.end() + 1:]

# Rows (y, drawing units) shared by the MCU's right side and the peripherals
ROW = {"SCK": 8.4, "MOSI": 7.8, "CS": 7.2, "DC": 6.6, "RST": 6.0, "BUSY": 5.4,
       "TX": 3.6, "RX": 3.0, "PWR": 2.4, "STATUS": 1.8}
EPD_SIGNALS = [("SCK", "SCK", True), ("MOSI", "MOSI", True), ("CS", "EPD_CS_PIN", True),
               ("DC", "EPD_DC_PIN", True), ("RST", "EPD_RST_PIN", True), ("BUSY", "EPD_BUSY_PIN", False)]

MCU_X, MCU_W = 11.0, 5.0
MCU_BOT, MCU_TOP = 0.6, 9.0
PERIPH_X, PERIPH_W = 21.0, 3.6
GRID = 0.05  # pins are placed in slots on this grid, so they land at exact coordinates


def ic(x, y_bot, w, y_top, title, left=(), right=(), bottom=()):
    """An Ic box at (x, y_bot)-(x + w, y_top). left/right: [(anchor, label, y)];
    bottom: [(anchor, label, x)]. Pins sit at the given absolute coordinates."""
    h = y_top - y_bot

    # "n/N": slot n of N. With N spanning the whole side, schemdraw's centring pad is 0
    # and slot n sits (n - 1) * GRID from the bottom (left, for the bottom side).
    def slot(offset, length):
        return f"{round(offset / GRID) + 1}/{round(length / GRID) + 1}"

    pins = []
    for anchor, label, y in left:
        pins.append(elm.IcPin(name=label, side="L", slot=slot(y - y_bot, h), anchorname=anchor))
    for anchor, label, y in right:
        pins.append(elm.IcPin(name=label, side="R", slot=slot(y - y_bot, h), anchorname=anchor))
    for anchor, label, px in bottom:
        pins.append(elm.IcPin(name=label, side="B", slot=slot(px - x, w), anchorname=anchor))
    box = elm.Ic(size=(w, h), pins=pins)
    for side in "LRB":
        box.side(side, spacing=GRID, label_size=12, pinlabel_size=11)
    return box.theta(0).anchor("center").at((x + w / 2, y_bot + h / 2)).label(title, "top", fontsize=13)


def wire(d, pts, color=INK, arrow=None):
    """A polyline through absolute points; arrow on the last segment."""
    for i, (a, b) in enumerate(zip(pts, pts[1:])):
        d += elm.Line(arrow=arrow if (arrow and i == len(pts) - 2) else None).at(a).to(b).color(color)


def note(d, xy, lines, size=10, color=MUTED, halign="left", width=110):
    """Lines of text going down from xy; long ones wrap at width characters."""
    x, y = xy
    lines = [part for line in lines for part in (textwrap.wrap(line, width) or [""])]
    for i, text in enumerate(lines):
        d += elm.Label().theta(0).at((x, y - i * 0.38)).label(text, fontsize=size, color=color, halign=halign)


def rail(d, xy, up=0.4):
    """+3V3 flag above xy."""
    x, y = xy
    d += elm.Line().at(xy).to((x, y + up)).color(RAIL)
    d += elm.Vdd().theta(0).at((x, y + up)).label("+3V3", fontsize=11, color=RAIL).color(RAIL)


def ground(d, xy):
    d += elm.Ground().theta(0).at(xy)


def resistor(d, x, y_top, y_bot, value, color):
    """A vertical resistor, its value to the left."""
    d += elm.Resistor().at((x, y_top)).to((x, y_bot)).color(color)
    d += elm.Label().theta(0).at((x - 0.45, (y_top + y_bot) / 2)).label(value, fontsize=11, halign="right")


def cell(d, x, y_top, text, label_x, halign):
    """The LiFePO4 cell, drawn down from y_top (+ on top); returns the y of its − end."""
    d += elm.BatteryCell().at((x, y_top)).down().length(1.5).color(RAW)
    d += elm.Label().theta(0).at((x + 0.45, y_top - 0.45)).label("+", fontsize=13)
    note(d, (label_x, y_top - 0.55), ["LiFePO4 cell", text], size=11, color=INK, halign=halign)
    return y_top - 1.5


def solar(d, plus, minus, label_xy, halign):
    """The panel between two points on one vertical. schemdraw's symbol has its + (long plate) at the end."""
    (x, py), (_, my) = plus, minus
    above = 1 if py > my else -1
    # .to() doesn't steer this element; give it the direction and length
    panel = elm.Solar().at(minus).length(abs(py - my)).color(RAW)
    d += panel.up() if above > 0 else panel.down()
    d += elm.Label().theta(0).at((x - 0.3, py - 0.3 * above)).label("+", fontsize=13, halign="right")
    d += elm.Label().theta(0).at((x - 0.3, my + 0.3 * above)).label("−", fontsize=13, halign="right")
    note(d, label_xy, ["Solar panel", "10 W, 6 V"], size=11, color=INK, halign=halign)


def drawing():
    schemdraw.use("svg")
    d = schemdraw.Drawing(show=False, transparent=False)
    d.config(fontsize=12, lw=1.6)
    return d


def mcu_block(d, b, left):
    right = [(key, b.label(b.pin(macro)), ROW[key]) for key, macro, _ in EPD_SIGNALS]
    right += [("TX", b.label(b.pin("LTE_TX_PIN")), ROW["TX"]), ("RX", b.label(b.pin("LTE_RX_PIN")), ROW["RX"]),
              ("PWR", b.label(b.pin("LTE_PWRKEY_PIN")), ROW["PWR"])]
    if b.pin("LTE_STATUS_PIN") >= 0:
        right.append(("STATUS", b.label(b.pin("LTE_STATUS_PIN")), ROW["STATUS"]))
    return d.add(ic(MCU_X, MCU_BOT, MCU_W, MCU_TOP, b.name, left=left, right=right))


def peripherals(d, b, mcu):
    """The e-paper adapter and the modem, wired to the MCU's right-side pins."""
    disp = b.hw["display"]
    right = [("VCC", disp["vcc"], ROW["MOSI"]), ("GND", disp["gnd"], ROW["CS"])]
    if disp["pwr"]:
        right.append(("PWR", disp["pwr"], ROW["SCK"]))
    epd = d.add(ic(PERIPH_X, 4.8, PERIPH_W, 9.0, disp["title"],
                   left=[(key, disp["pins"][key], ROW[key]) for key, _, _ in EPD_SIGNALS], right=right))

    status = b.pin("LTE_STATUS_PIN") >= 0
    mod_left = [("RXD", "RXD (3)", ROW["TX"]), ("TXD", "TXD (2)", ROW["RX"]), ("PWR", "PWR (9)", ROW["PWR"])]
    if status:
        mod_left.append(("STATUS", "STATUS (12)", ROW["STATUS"]))
    mod = d.add(ic(PERIPH_X, 1.2 if status else 1.8, PERIPH_W, 4.2, "SIM7080G module (ModuleFun)",
                   left=mod_left, right=[("VCC", "VCC (1)", ROW["RX"]), ("GND", "GND (10)", ROW["PWR"])]))

    for key, _, to_periph in EPD_SIGNALS:
        a, z = getattr(mcu, key), getattr(epd, key)
        wire(d, [a, z] if to_periph else [z, a], SIGNAL, arrow="->")
    links = [("TX", "RXD", True), ("RX", "TXD", False), ("PWR", "PWR", True)]
    if status:
        links.append(("STATUS", "STATUS", False))
    for src, dst, to_periph in links:
        a, z = getattr(mcu, src), getattr(mod, dst)
        wire(d, [a, z] if to_periph else [z, a], SIGNAL, arrow="->")
    note(d, (17.0, ROW["PWR"] - 0.35), ["active high (PWRKEY)"])

    # Power: rail flags and grounds to the right of each block
    vx, vy = epd.VCC
    if disp["pwr"]:
        px, py = epd.PWR
        wire(d, [(vx, vy), (vx + 0.9, vy), (vx + 0.9, py)], RAIL)
        wire(d, [(px, py), (vx + 0.9, py)], RAIL)
        d += elm.Dot().at((vx + 0.9, py)).color(RAIL)
        rail(d, (vx + 0.9, py), up=0.2)
        note(d, (vx + 1.1, (vy + py) / 2), ["PWR tied high"])
    else:
        wire(d, [(vx, vy), (vx + 0.9, vy)], RAIL)
        rail(d, (vx + 0.9, vy), up=0.2)
    for blk in (epd, mod):
        gx, gy = blk.GND
        wire(d, [(gx, gy), (gx + 0.5, gy)])
        ground(d, (gx + 0.5, gy))
    vx, vy = mod.VCC
    wire(d, [(vx, vy), (vx + 0.9, vy)], RAIL)
    rail(d, (vx + 0.9, vy), up=0.2)


def legend(d, y, notes, sense=True):
    x = 0.0
    items = [("3.3 V rail", RAIL), ("Panel / cell", RAW), ("Voltage sense", SENSE), ("Signal", SIGNAL), ("Ground", INK)]
    for label, color in items if sense else [i for i in items if i[1] != SENSE]:
        d += elm.Line().at((x, y)).to((x + 0.8, y)).color(color).linewidth(2.5)
        d += elm.Label().theta(0).at((x + 1.0, y)).label(label, fontsize=11, halign="left")
        x += 1.3 + len(label) * 0.17
    note(d, (0.0, y - 0.6), notes, size=11, width=150)


def titles(d, b):
    d += elm.Label().theta(0).at((0, 11.0)).label(b.hw["title"], fontsize=18, halign="left")
    note(d, (0, 10.5), [b.hw["subtitle"]], size=12)


# ---- Power side, by power mode ---------------------------------------------------

def draw_adc_dividers(b):
    """Board 1: wagiminator charger (VIN/BAT/VOUT), TPS63020, and dividers into two ADC pins."""
    d = drawing()
    titles(d, b)
    bat_gpio, sol_gpio = b.pin("BATTERY_ADC_PIN"), b.pin("SOLAR_ADC_PIN")
    bat_top, bat_bot = b.num("BATTERY_DIVIDER_TOP_OHMS"), b.num("BATTERY_DIVIDER_BOTTOM_OHMS")
    sol_top, sol_bot = b.num("SOLAR_DIVIDER_TOP_OHMS"), b.num("SOLAR_DIVIDER_BOTTOM_OHMS")

    # Panel: − on top into GND, + at the bottom into VIN (and the panel divider)
    solar(d, plus=(0, 5.9), minus=(0, 8.4), label_xy=(-0.8, 7.35), halign="right")

    chg = d.add(ic(2.0, 7.0, 2.5, 9.0, "wagiminator LiFePO4\n(CN3058E, 1 A)",
                   left=[("GNDin", "GND", 8.4), ("VIN", "VIN", 7.8)], right=[("VOUT", "VOUT", 8.4)],
                   bottom=[("GNDbat", "GND", 2.6), ("BAT", "BAT", 3.85)]))
    wire(d, [(0, 8.4), chg.GNDin])
    wire(d, [(0, 5.9), (0.75, 5.9), (0.75, 7.8), chg.VIN], RAW)

    # The cell under the charger
    bx, by = chg.BAT
    wire(d, [(bx, by), (bx, 5.5)], RAW)
    y_minus = cell(d, bx, 5.5, b.hw["cell"], bx + 0.9, "left")
    wire(d, [(bx, y_minus), (bx, 3.6), (chg.GNDbat[0], 3.6), chg.GNDbat])

    reg = d.add(ic(6.0, 7.6, 2.5, 9.0, "TPS63020\nbuck-boost, 3.3 V",
                   left=[("VIN", "VIN", 8.4)], right=[("VOUT", "VOUT", 8.4)], bottom=[("GND", "GND", 7.25)]))
    wire(d, [chg.VOUT, reg.VIN], RAW)
    ground(d, reg.GND)

    mcu = mcu_block(d, b, left=[("V3", "3V", 8.4), ("GND", "GND", 7.8),
                                ("BATADC", b.label(bat_gpio), 4.6), ("SOLADC", b.label(sol_gpio), 1.6)])

    # 3.3 V rail: the regulator straight into the 3V pin
    wire(d, [reg.VOUT, mcu.V3], RAIL)
    d += elm.Dot().at((9.75, 8.4)).color(RAIL)
    rail(d, (9.75, 8.4))
    gx, gy = mcu.GND
    wire(d, [(gx, gy), (gx - 0.4, gy)])
    ground(d, (gx - 0.4, gy))

    # Cell divider, tapped off the cell's +
    d += elm.Dot().at((bx, 6.0)).color(RAW)
    wire(d, [(bx, 6.0), (8.5, 6.0)], RAW)
    resistor(d, 8.5, 6.0, 4.6, kohm(bat_top), RAW)
    d += elm.Dot().at((8.5, 4.6)).color(SENSE)
    wire(d, [(8.5, 4.6), mcu.BATADC], SENSE)
    resistor(d, 8.5, 4.6, 3.2, kohm(bat_bot), SENSE)
    ground(d, (8.5, 3.2))

    # Panel divider, tapped off the panel's +
    d += elm.Dot().at((0.75, 5.9)).color(RAW)
    wire(d, [(0.75, 5.9), (0.75, 3.0), (7.0, 3.0)], RAW)
    resistor(d, 7.0, 3.0, 1.6, kohm(sol_top), RAW)
    d += elm.Dot().at((7.0, 1.6)).color(SENSE)
    wire(d, [(7.0, 1.6), mcu.SOLADC], SENSE)
    resistor(d, 7.0, 1.6, 0.2, kohm(sol_bot), SENSE)
    ground(d, (7.0, 0.2))

    notes = list(b.hw["notes"])
    adc2 = [b.header(g) or f"IO{g}" for g in (bat_gpio, sol_gpio) if g in ADC2_GPIOS]
    if adc2:
        notes.append(f"{'/'.join(adc2)} {'are ADC2 pins' if len(adc2) > 1 else 'is an ADC2 pin'}: "
                     "sampled once per wake-up, before WiFi starts.")
    note(d, (MCU_X, MCU_BOT - 0.45), notes, size=11)

    peripherals(d, b, mcu)
    bat_ratio, sol_ratio = (bat_top + bat_bot) / bat_bot, (sol_top + sol_bot) / sol_bot
    legend(d, -1.6, [
        f"All grounds are common. Dividers: cell ÷{bat_ratio:.3g} (3.65 V → {round(3.65 / bat_ratio + 1e-9, 2):.2f} V at "
        f"{b.header(bat_gpio)}), panel ÷{sol_ratio:.3g} (~7.5 V open circuit → {round(7.5 / sol_ratio + 1e-9, 2):.2f} V at "
        f"{b.header(sol_gpio)}).",
        "Generated from src/departure-board/board-config.h by tools/schematics/draw_schematics.py.",
        *b.hw["legend"],
    ])
    return d


def draw_powerfeather(b):
    """Board 2: the PowerFeather's own charger, fuel gauge and 3V3 regulator."""
    d = drawing()
    titles(d, b)

    mcu = mcu_block(d, b, left=[("V3", "3V3", 8.4), ("VDC", "VDC", 7.2), ("GND", "GND", 6.6),
                                ("BATp", "BAT+ (JST)", 4.6), ("BATm", "BAT− (JST)", 2.2)])

    # Panel into VDC / GND
    solar(d, plus=(4.0, 7.2), minus=(4.0, 4.7), label_xy=(3.0, 6.15), halign="right")
    wire(d, [(4.0, 7.2), mcu.VDC], RAW)
    wire(d, [(4.0, 4.7), (8.0, 4.7), (8.0, 6.6), mcu.GND])
    d += elm.Dot().at((9.5, 6.6))
    ground(d, (9.5, 6.6))

    # The cell on the battery connector
    wire(d, [mcu.BATp, (9.0, 4.6), (9.0, 4.1)], RAW)
    cap = b.pin("BATTERY_CAPACITY_MAH")
    y_minus = cell(d, 9.0, 4.1, f"IFR32135, {cap / 1000:g} Ah", 8.2, "right")
    wire(d, [(9.0, y_minus), (9.0, 2.2), mcu.BATm])

    # 3.3 V rail out of the 3V3 pin
    gx, gy = mcu.V3
    wire(d, [(gx, gy), (gx - 0.6, gy)], RAIL)
    rail(d, (gx - 0.6, gy), up=0.0)

    io = {name: gpio for name, gpio, _ in b.own_pins()}
    notes = [
        f"On the PowerFeather: BQ25628E buck charger (holds VDC at {b.num('SOLAR_MAINTAIN_VOLTAGE'):g} V, up to "
        f"{b.pin('BATTERY_CHARGE_CURRENT_MA') / 1000:g} A), MAX17260 fuel gauge,",
        f"TPS631013 buck-boost to 3V3 (1 A, shared); I2C1 (IO{io.get('SDA1')}/{io.get('SCL1')}), "
        f"INT (IO{io.get('INT')}), ALARM (IO{io.get('ALARM')}).",
        "Leave free: " + leave_free(b) + ".",
    ]
    note(d, (MCU_X, MCU_BOT - 0.45), notes, size=11)

    peripherals(d, b, mcu)
    legend(d, -2.0, ["All grounds are common. "
                     "Generated from src/departure-board/board-config.h by tools/schematics/draw_schematics.py.",
                     *b.hw["legend"]], sense=False)
    return d


def leave_free(b):
    """The header pins to keep off: header strapping pins, then the board's own pins."""
    items = []
    for gpio in sorted(STRAPPING_GPIOS):
        h = b.header(gpio)
        if h:
            items.append(f"{h} (IO{gpio}, strapping)")
    for name, gpio, use in b.own_pins():
        strap = ", strapping" if gpio in STRAPPING_GPIOS else ""
        items.append(f"{name} (IO{gpio}{strap})")
    return ", ".join(items)


# ---- Header checklist tables ----------------------------------------------------

def checklist(b):
    disp = b.hw["display"]
    rows = []
    if b.power == "adc_dividers":
        rows += [("3V", "", "3.3 V rail in, from the TPS63020"), ("GND", "", "Common ground")]
        for pin, top, bot, what in (("BATTERY_ADC_PIN", "BATTERY_DIVIDER_TOP_OHMS", "BATTERY_DIVIDER_BOTTOM_OHMS", "Cell"),
                                    ("SOLAR_ADC_PIN", "SOLAR_DIVIDER_TOP_OHMS", "SOLAR_DIVIDER_BOTTOM_OHMS", "Panel")):
            g = b.pin(pin)
            rows.append((b.header(g) or "", str(g), f"{what} divider ({kohm(b.num(top))} / {kohm(b.num(bot))})"))
    else:
        rows += [("VDC", "", "Solar panel +"), ("Battery connector", "", "LiFePO4 cell"),
                 ("3V3", "", f"3.3 V out to the {disp['title']} and the modem's VCC (pin 1)"),
                 ("GND", "", "Common ground (panel −, display, modem)")]
    for key, macro, _ in EPD_SIGNALS:
        g = b.pin(macro)
        rows.append((b.header(g) or "", str(g), f"E-paper {disp['pins'][key]}"))
    pwrkey = b.pin("LTE_PWRKEY_PIN")
    rows += [(b.header(b.pin("LTE_TX_PIN")) or "", str(b.pin("LTE_TX_PIN")), "Modem RXD (pin 3)"),
             (b.header(b.pin("LTE_RX_PIN")) or "", str(b.pin("LTE_RX_PIN")), "Modem TXD (pin 2)"),
             (b.header(pwrkey) or "", str(pwrkey), "Modem PWR (pin 9), active high"
              + ("; an RTC GPIO, so it can be held low through deep sleep" if pwrkey in RTC_GPIOS else ""))]
    if b.pin("LTE_STATUS_PIN") >= 0:
        g = b.pin("LTE_STATUS_PIN")
        rows.append((b.header(g) or "", str(g), "Modem STATUS (pin 12)"))

    lines = ["| Header pin | GPIO | Connects to |", "| - | - | - |"]
    lines += [f"| {h} | {g} | {c} |" for h, g, c in rows]
    free = leave_free(b)
    if free:
        lines += ["", f"Leave these alone: {free}."]
    return "\n".join(lines)


def update_doc(text, boards):
    for b in boards:
        start = f"<!-- generated: {b.profile} pins (tools/schematics/draw_schematics.py) -->"
        end = "<!-- end generated -->"
        pat = re.compile(re.escape(start) + r"\n.*?" + re.escape(end), re.S)
        if not pat.search(text):
            sys.exit(f"{DOC.relative_to(ROOT)} has no '{start}' ... '{end}' block")
        text = pat.sub(lambda _: f"{start}\n{checklist(b)}\n{end}", text)
    return text


# ---- Main -------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--check", action="store_true", help="don't write; exit 1 if anything is out of date")
    ap.add_argument("--board-config", type=Path, default=FW / "board-config.h",
                    help="read the pins from this file instead (for testing)")
    a = ap.parse_args()

    boards = [load_board(p, a.board_config) for p in BOARDS]
    outputs = {}
    for b in boards:
        d = draw_adc_dividers(b) if b.power == "adc_dividers" else draw_powerfeather(b)
        svg = d.get_imagedata("svg").decode()
        outputs[OUT_DIR / b.hw["svg"]] = with_background(svg, LIGHT_BG)
        outputs[OUT_DIR / b.hw["svg"].replace(".svg", "-dark.svg")] = with_background(to_dark(svg), DARK_BG)
    outputs[DOC] = update_doc(DOC.read_text(), boards)

    stale = [p for p, content in outputs.items() if not p.exists() or p.read_text() != content]
    if a.check:
        for p in stale:
            print(f"out of date: {p.relative_to(ROOT)}", file=sys.stderr)
        sys.exit(1 if stale else 0)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for p in stale:
        p.write_text(outputs[p])
        print(f"wrote {p.relative_to(ROOT)}")
    if not stale:
        print("up to date")


if __name__ == "__main__":
    main()
