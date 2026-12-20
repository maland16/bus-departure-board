# LTE (SIM7080G + Hologram)

The board talks to the server over cellular: a [ModuleFun SIM7080G module](https://www.tindie.com/products/modulefun/sim7080g-lte-mnb-iot-gnss-module-xbee-footprint/)
(LTE-M / NB-IoT, XBee footprint) with a Hologram SIM. The firmware side is `src/departure-board/lte-modem.cpp`
(the modem) and `board-sync.cpp` (the exchange with the server); the server side is `server/busboard/boards.py`.

## Wiring

From the module's Hv1.0 schematic (ModuleFun/MBee-IOT-7080G on GitHub). Pin numbers are the XBee footprint, pins
1-10 down the left with the antenna connectors at the top.

| Module pin | Function | Connects to | Notes |
| - | - | - | - |
| 1 | VCC | 3.3 V rail | Straight into the modem's VBAT (2.7-4.8 V), no regulator on the module. Size the rail for ~0.5 A TX bursts |
| 2 | TXD (module out) | ESP32 RX (`LTE_RX_PIN`: `RX`, GPIO38 on the Feather, GPIO42 on the PowerFeather) | Level-shifted to VCC, so 3.3 V logic |
| 3 | RXD (module in) | ESP32 TX (`LTE_TX_PIN`: `TX`, GPIO39 on the Feather, GPIO44 on the PowerFeather) | |
| 9 | PWR | `LTE_PWRKEY_PIN`: D5 (GPIO5 on the Feather, GPIO15 on the PowerFeather) | Drives an NPN that pulls the modem's PWRKEY low: **active HIGH** from the ESP32. Floats/low safely during deep sleep |
| 10 | GND | GND | |
| 12 | STATUS | `LTE_STATUS_PIN` (optional, -1 = not wired) | Through an inverting LED stage, polarity to confirm on the bench |
| 15 | NETLIGHT | not used | Network LED |
| 19, 20 | ADC, RI | not used | |

There is no DTR or RESET pin. The pins for each board are `#define`s in `board-config.h`. Antennas: u.FL for LTE (needed)
and GNSS (unused). Nano SIM slot on the module.

## What a sync does

1. `lteWake()`: try `AT` (the modem may be awake), then a 1 s PWRKEY pulse (`LTE_PSM_WAKE_PULSE_MS`, wakes it from
   PSM; 300 ms was too short on the bench) and up to 8 s for an answer (`LTE_AT_POLL_MS`), then a 1.5 s pulse
   (power-on). A pulse over 1.2 s on a running modem would power it *off*, which is why the shorter pulse comes first,
   and why the wait after it is long: with 3 s, a modem that was slow to answer got the long pulse, and those syncs all
   failed (`lte_wake_ms` ≥ 7000 in telemetry). The long pulse wakes a modem in PSM too; if the modem is
   still registered afterwards it counts as a PSM wake, not a cold boot, so the configuration isn't rewritten
   (re-sending the band/mode settings makes a registered modem search for the network again). After the long pulse
   the firmware waits for the modem to *settle* (answer AT without a break for 5 s, `LTE_SETTLE_MS`) before it
   sends anything else: the first answer comes mid-boot, and configuring then failed every time the modem answered
   early (board 002, 12-18: 24 of 24 syncs with `lte_wake_ms` 3608, as a false "no SIM" or a 60 s registration
   timeout; 21 of 131 of the rest). The settle ends early once `+CEREG?` (asked every 0.5 s while the modem
   answers) says registered, since a registered modem has finished booting; otherwise it adds ~5 s to the cold boot.
   A modem that settles registered (the configuration is kept in NVRAM) skips the configuration (board 002, 12-18
   to 12-20: 262 of 265 cold boots). Only a modem silent for 15 s gets a second pulse.
2. `lteAttach()`: after a cold boot, write the configuration (below); check the SIM (`+CPIN: READY`, asked again for up to 6 s
   while the modem starts and reads the card, whatever else it answers; without a usable one by then the sync stops
   there as `SYNC_NO_SIM`, 7); wait for `+CEREG` 1/5
   (60 s, or 180 s on the first try after a power-on until the first attach, when the modem scans every band); check PSM is on and read the grant (`+CPSMRDP`); wait for `+CSQ` to
   show the cell's signal, which lags registration by ~3 s after a wake-up (`lte_cell_ms`; it carries on after 15 s
   without one); `AT+CNACT=0,1` for the data connection unless it's still up.
3. `lteReadDiagnostics()`: `AT+CSQ`, `AT+CPSI?`, `AT+CBC` into the telemetry.
4. One `POST /v1/boards/<device>/sync` (plain HTTP, `X-Board-Token` header, JSON): the buffered wake-up records go up,
   the stop's departures and `ctl` (next sync interval, OTA request) come down. The clock is set from the response's
   `now` (the time of the request). TCP is TinyGSM's SIM7080 client; the HTTP request is written by hand, headers and
   body in one `AT+CASEND` where it fits (1 KB chunks).
5. `lteSleep()`: in PSM mode nothing is sent; the modem drops into PSM by itself after the network releases the
   connection and the granted active time runs out (T3324: 2 s on Verizon, AT&T's minimum 16 s). At night, or in power-cycle mode, `AT+CPOWD=1`.

A session from PSM takes ~9.5 s (measured at stop 586, 2026-11-30: wake 3.7-4 s, register 0-1 s, cell ~3 s, PDP 0.5 s,
HTTP 1.5 s), 15-30 s from a cold boot; the wake-up it's part of is ~15 s. The task watchdog is 120 s and the driver
feeds it while waiting on the network.

## Modem configuration (written after every cold boot)

```
AT+CNMP=38                               LTE only
AT+CMNB=1                                Cat-M (Hologram's US coverage is Cat-M; NB-IoT is spotty)
AT+CBANDCFG="CAT-M",2,4,12,13,66,71      AT&T, T-Mobile and Verizon bands; fewer bands = faster scans
AT+CGDCONT=1,"IP","hologram"             APN (LTE_APN in credentials.h)
AT+CNCFG=0,1,"hologram"                  the app-layer PDP context uses index 0
AT+CEREG=4                               +CEREG? includes the TAC and cell id (its PSM timer fields echo the
                                         modem's own values; the grant is read from +CPSMRDP)
AT+CEDRXS=0                              no eDRX (this modem firmware answers ERROR; harmless)
AT+CPSMS=1,,,"00100100","00000001"       PSM: periodic TAU 4 h (AT&T's minimum for roamers), active time 2 s;
                                         rewritten on any attach where +CPSMRDP shows other requested timers
AT+CSCLK=0                               no UART sleep (there's no DTR to wake it)
```

## Power modes

- **PSM** (the default when the network grants it, as read from `AT+CPSMRDP`; `lte_psm=1` in telemetry): the modem stays registered and sleeps at
  a few µA between syncs; waking it and sending takes a couple of seconds. Granted means the network gave an active
  time; without an extended T3412 the plain one is the TAU (AT&T, 12-20: `+CPSMRDP: 1,2,3600,16,0,3600`, read as
  not granted before then). The periodic TAU timer (4 h asked) wakes it for
  a tracking-area update even when the board doesn't sync, which is why it's powered off for the night.
- **Power cycle** (`lte_mode=1`, chosen automatically when PSM isn't granted, or after repeated failures): the modem
  is powered off after every sync and cold booted at the next one. Costs more time and power per sync but needs
  nothing from the network.
- Low battery: the modem isn't touched at all.

## Sync schedule and failures

Display wake-ups every 90 s (`DISPLAY_WAKE_SECONDS`); a sync when the server's `sync_in` has elapsed (default 360 s,
`[boards] default_sync_interval_s`; 1350 s when the stop has nothing within 2 h). Bounded to 90..1350 s by the
firmware (`SYNC_INTERVAL_MAX_S`): 1350 s is 15 wake-ups, as many records as the 16-slot wake log can hold for one sync,
and one failed sync after it still leaves the departures under 30 min old. The first wake-up after a power-on
syncs; from then on the schedule (or the backoff below) decides, before the clock has been set as well (it then counts
from power-on).

After a failed sync the board keeps drawing from the departures it has (for up to 30 min, then "Data stale") and retries
at the normal interval; after 3 failures every 15 min, after 6 every 30 min; after 4 the modem is powered off and cold
booted at the next try (`lte_forced_resets`). If the try after that fails too, the next one starts with a **hard
reset** (`lte_hard_reset`, `lte_hard_resets`), and so does every 4th failure after it (~2 h apart) and the try after
one where the modem didn't answer at all; not after failures that show the modem works (no SIM, or a server reply the
board couldn't use). A board that has had no departures since power-on shows the unavailable
screen after its first failed sync ("No SIM card", or "No connection"), rather than whatever the panel showed before.
When the modem doesn't answer at all, no shut-down commands are sent to it (each would wait out its timeout).

## Data use

A sync is about 1.0 KB up (4 wake records; up to ~7 KB with 16 after failed syncs) and 0.9 KB down (measured), ~2.8 KB
on Hologram's meter with TCP overhead. At 6 min during service hours that's ~0.5 MB/day, ~15-20 MB/month. Hologram's
pay-as-you-go rate makes that a dollar or two a month.

## Bench notes

- First attach on a new SIM can take minutes (band scan). Watch the serial log; `LTE: registered (...)` is the
  milestone. Build with `LTE_AT_DEBUG` defined (in `lte-modem.h`) to see every AT exchange.
- Build flags go on the command line, no source edit needed:
  `arduino-cli compile src/departure-board --build-property "compiler.cpp.extra_flags=-DLTE_PSM_DEBUG"` (or
  `-DLTE_AT_DEBUG`, or both separated by a space).
- `LTE_PSM_DEBUG` answers "is it really in PSM?": after attaching it logs `+CPSMS?`, `+CPSMRDP` (requested vs
  network-granted timers), `+CEDRXRDP` and `+CSCLK?`; after a sync it stays awake for up to 90 s before deep sleep
  printing the modem's URCs until `ENTER PSM`, then checks the modem has stopped answering AT. It lengthens that
  wake-up and inflates `awake_ms`, so bench only. (`+CEDRXS?` and `+CSCON` aren't supported by this modem's firmware,
  1951B01SIM7080G-JC.) The registration log line shows the network's PSM grant from `+CPSMRDP` in every build.
- Confirm PSM: `lte_psm` in telemetry, and that the second sync shows `lte_cold_boot=0` with a short `lte_wake_ms`.
  If the PSM wake-up pulse doesn't wake it, lengthen `LTE_PSM_WAKE_PULSE_MS` (keep it under 1.2 s).
- Every attach checks `+CPSMS?` and turns PSM back on if it's off. On the first bench run it was off (`+CPSMS: 0` with
  the factory timers) despite the cold-boot configuration, and the modem simply never slept.
- A rise in `brownout_count` after the modem went in means the 3.3 V rail sags under TX bursts.
- Activate the SIM in the Hologram dashboard first; an inactive SIM registers and then gets no data session (`SYNC_NO_PDP`, 4).

### Hard reset

The SIM7080G has no RESET pin. Holding PWRKEY low past its internal reset timer resets it: 12.6 s in SIMCom's Hardware
Design V1.04 (§3.2.1, "The PWRKEY pin has its own reset function"), 15 s in V1.03. The firmware holds it for 16 s
(`LTE_HARD_RESET_HOLD_MS`). It's the last resort after failed syncs (see "Sync schedule and failures"), because nothing
else on the board can take the modem's power away: on 2026-12-17 board 001's modem stopped passing data for 3.5 h,
through a forced power-off and cold boot, until its power was cycled by hand.

The datasheet doesn't say what the modem does while PWRKEY is held that long: past 1.2 s it's a power-off pulse, and
past ~1 s on a modem that's off, a power-on pulse. So the firmware polls AT throughout the hold and logs every change,
then waits for it to settle (answering without a break for 5 s, or registered, at most 20 s after the release). Only a modem silent
for 15 s after its last answer, or not settled by then, gets the power-on pulse (a pulse over 1.2 s to a modem that came back by itself would switch it off).

Bench test (board 002 with its SIM, on USB serial):

    arduino-cli compile --profile powerfeather_v2 src/departure-board \
      --build-property "compiler.cpp.extra_flags=-DLTE_HARD_RESET_TEST"

With `LTE_HARD_RESET_TEST` every sync starts with a hard reset, and does another after the HTTP exchange, on the
modem while it's on and registered (the state a hung modem is in). Watch for, per sync:
- `LTE: hard reset ...: modem answers AT / silent` (the state it was in: in PSM between syncs it's normally silent),
  then the `... ms into the hold:` lines: when it stopped and started answering while PWRKEY was still held.
- `N ms after the release: answers AT` / `stopped answering`, then `settled N ms after the release`, or
  `not settled N ms after the release (silent), powering on` (the reset left it off).
- `LTE: registered after the hard reset` (or `powered on by the hard reset`, then the cold-boot configuration) and a
  normal sync: `lte_hard_reset=1`.
Two starting states are easy to get: off (the first sync after the cell is connected: the modem gets power but stays
off until a PWRKEY pulse; on a board without PSM, before every sync) and on and registered (the test's second reset).
A modem that has really hung can't be made to order on the bench; the field will tell, through `lte_hard_reset` on
the sync that recovers.

Results (board 002, AT&T B12, no PSM, 2026-12-17, 12 resets):
- **On and registered:** it answers AT until 12.6 s into the hold (12622-12634 ms every time), so the hold doesn't
  power it off at 1.2 s as a short pulse would. Then it reboots by itself: answering again at 15 s (still held) or 3 s
  after the release, and registered (+CEREG 0,5) within ~12 s of the release. 6 of 6, no power-on pulse needed.
- **Off:** the hold powers it on (answering at ~3.3 s; the first time after the cell was connected, 6.9 s), then
  resets it at ~13.4 s (the timer seems to count from power-on, ~0.8 s into the press); it answers again ~2.4 s later
  or ~1.2 s after the release. Going on at the first answer failed 2 of 3 times: still booting and not registered, it
  got the cold-boot configuration, and stopped answering for the rest of the sync. Hence the settle: answering
  without a break for 5 s (`LTE_SETTLE_MS`, since 12-18 after a power-on pulse too). With it: 3 of 3, already registered (no configuration needed).
- A single missed AT answer turns up at the same points of every boot (~3.5 s in, ~6.7 s in): most likely the boot
  URCs landing on the reply. The settle just starts over.
- Cost: ~25-28 s from the press to settled, on the syncs that do one.
