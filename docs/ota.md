# Over-the-air firmware updates

## Overview

The boards sync over LTE, which is too slow and metered for a ~1 MB firmware image. So an update is *requested* over
LTE and *downloaded* over a local WiFi network, in practice a phone hotspot brought to the stop. WiFi's only other use
is the scan for buses' WiFi (a scan, never a connection) on each daytime wake-up, which ends before the OTA check starts.

1. **Release.** `tools/release-firmware.sh <serial> busboard@<vps>` builds the firmware for that board from a clean
   tree and uploads the image and its checksum to the server (`data/firmware/<device>/`).
2. **Ask for it.** In the server's config, set the board's wanted version and an end to the update window, then deploy:

   ```toml
   [boards.devices."departure-board-001"]
   fw = "1.1.0"                            # the version release-firmware.sh printed
   ota_until = 2026-12-06T18:00:00-05:00   # stop trying after this
   ```
3. **The board finds out** at its next LTE sync (within 6 min, or 30 min when its stop is idle). From then on, every
   wake-up that doesn't sync looks for a known WiFi network (`WIFI_CREDENTIALS` in `credentials.h`) once the screen is
   drawn. Turn the hotspot on near the board; it joins within ~90 s.
4. **It downloads and checks the image** (size and SHA-256 from the LTE sync), syncs once over WiFi so the server
   gets its buffered telemetry and sees "downloaded", and reboots into the new firmware.
5. **The new firmware has to prove itself** with a successful LTE sync on that first boot. If it can't sync, crashes,
   or hangs, the board goes back to the old firmware and won't try that version again.
6. **Done** when the board reports the new `fw`: the server stops asking, and the dashboard's Boards row shows it.

What you'll see on the dashboard (Boards row and "Needs attention"): the wanted version, the OTA state (requested,
downloaded, applied, failed, rolled back) with the last error, and a problem if the image isn't uploaded, was built
for different hardware, the window closed first, or the board gave up or rolled back.

If it fails:
- **No hotspot in range:** nothing happens. Each miss costs a WiFi scan (~2 s), and the board stops looking when
  `ota_until` passes.
- **A download or check fails:** it retries on the next wake-ups, up to 3 times per window. Setting a new `ota_until`
  re-arms it.
- **The new firmware fails its first sync:** the board rolls back. To try again, fix the bug and release a new version;
  the board refuses one that has already rolled back.
- **Power is lost mid-download:** the old firmware is untouched, and the next wake-up counts it as a failed attempt.

## Technical details

### Flash layout

Each board keeps its core's default partition table; OTA only needs two app slots, and `Update.h` writes whichever
one isn't running.

| Board | Scheme | App slots | Bootloader |
| - | - | - | - |
| Feather ESP32-S3 | TinyUF2 8 MB (the FQBN's default) | `ota_0`/`ota_1`, 2 MB each, plus a 256 KB `uf2` factory app | Adafruit's TinyUF2 (double-reset into UF2 drag-and-drop) |
| PowerFeather V2 | `default_8MB` | `app0`/`app1`, 3.2 MB each | ESP-IDF stock |

The image is ~1.13 MB, so the Feather has ~0.9 MB of headroom. The partition table can't change over the air, so if
either board ever needs a different table, that's a USB flash.

### Rollback

The firmware does its own rollback, because TinyUF2's bootloader isn't built with ESP-IDF's
`CONFIG_BOOTLOADER_APP_ROLLBACK_ENABLE` (Adafruit's configs don't set it, and it's off by default). The same code
works with the PowerFeather's stock bootloader, which does have rollback.

1. Before rebooting into the new image, the old one stores the partition it's running from (`prev`) and state 6.
2. The new image's first boot (state 6, `ver` = its own `FW_VERSION`, running from a slot other than `prev`): state
   3 and `boots` = 1. It skips the low-battery cutoff (the battery was checked minutes ago) and the night-time path
   (the clock is unset after the restart anyway), and syncs over LTE, retrying up to 3 times about 20 s apart.
3. If a sync succeeds, the image is confirmed: `boots` = 0, plus `esp_ota_mark_app_valid_cancel_rollback()` for
   bootloaders that track it.
4. If every sync fails, it records error 10, sets the boot partition back to `prev` (`esp_ota_set_boot_partition`)
   and restarts.
5. If it resets before confirming (crash, watchdog, brownout), the next boot finds state 3 with `boots` = 1 and rolls
   back the same way (error 11).
6. A rolled-back version is kept as `bad` and never tried again. A stock bootloader may get there first (it aborts a
   pending image on the second boot); the old image then finds state 3 or 6 for a version that isn't running, from
   its own `prev` slot, and records the same.
7. `verifyRollbackLater()` returns true, so Arduino doesn't mark a new image valid at boot on bootloaders with
   rollback. Any image that isn't a new, unconfirmed one marks itself valid at boot, which covers the old image after
   a firmware rollback on a stock bootloader.

The new image never deep-sleeps before it's confirmed.

### OTA state (NVS namespace `ota`)

Kept in NVS rather than RTC memory, because `RTC_DATA_ATTR` is re-initialised by the restart into the new image.
Written only when something changes.

| Key | Meaning |
| - | - |
| `ver`, `hw`, `url`, `sha`, `size`, `until` | The request, as last received in `ctl.ota` |
| `st` | `ota_state` (below) |
| `err` | The last error (below) |
| `n` | Failed attempts in the current window |
| `bad` | A version that rolled back; requests for it are ignored |
| `prev`, `boots` | The slot to roll back to, and how many times the new image has booted without confirming |

`ota_state` (telemetry `ot`, and `ota.st` in the sync body). Values 0-4 keep their earlier meanings.

| Value | State |
| - | - |
| 0 | None |
| 1 | Requested: looking for WiFi on wake-ups without a sync |
| 2 | Downloading (only seen if the board reset mid-download; counted as error 12 at the next boot) |
| 3 | Applied: the new image is running and confirming (or confirmed, until the server stops asking) |
| 4 | Failed: 3 failed attempts this window; a new `until` re-arms it |
| 5 | Rolled back: the new image didn't confirm; this version won't be tried again |
| 6 | Downloaded: the image is in the other slot and the board is rebooting into it |

`ota_err`:

| Value | Error | Counts as an attempt |
| - | - | - |
| 1 | No known WiFi network in range | No |
| 2 | Couldn't join the network | Yes |
| 3 | TCP connect to the server failed | Yes |
| 4 | HTTP status other than 200 | Yes |
| 5 | Size doesn't match `ctl.ota.size` | Yes |
| 6 | SHA-256 doesn't match `ctl.ota.sha256` | Yes |
| 7 | Flash write / `Update` error | Yes |
| 8 | Download took longer than its budget (180 s; 1.1 MB takes ~45 s on home WiFi, ~1 min on a phone hotspot) | Yes |
| 9 | Built for other hardware (`hw` mismatch) | No (refused outright) |
| 10 | The new image couldn't sync, so it rolled back | Rolls back |
| 11 | The new image reset before confirming (bootloader rollback) | Rolls back |
| 12 | The board reset during the download | Yes |

### When the board tries

On every wake-up where all of these hold:
- no LTE sync this wake-up, so the modem is idle (WiFi and LTE transmitting together on the 3.3 V rail risk a
  brownout);
- daytime;
- the screen has been drawn, so an update never delays the display;
- state 1 and `now < until`, using the clock set by the last sync;
- `batteryOkForOta()` (battery-driver: at least 3.1 V on the Feather; the PowerFeather will use its fuel gauge);
- fewer than 3 failed attempts this window.

Each attempt:
1. A fast active scan (~120 ms per channel), then join the strongest network in `WIFI_CREDENTIALS` (15 s timeout).
2. `GET <url>` with `X-Board-Token`. A `url` starting with `/` goes to `BOARD_SERVER_HOST:BOARD_SERVER_PORT`; a full
   URL is used as is.
3. Stream the body into the inactive slot (`Update.h`), hashing it with SHA-256 as it arrives. Check the size and the
   hash before `Update.end()`; on a mismatch, `Update.abort()`. The task watchdog is fed throughout.
4. Set state 6 and run a normal sync over WiFi (the same hand-written HTTP POST, on a `WiFiClient`). This uploads the
   wake records the restart would otherwise wipe, including this wake-up's own (recorded first, since it never reaches
   deep sleep) and tells the server the image is downloaded.
5. Turn WiFi off and `ESP.restart()`.

On a failure, the board records the error, adds one to `n` (where the error counts), and turns WiFi off. The
attempt's numbers (scan and join ms, RSSI, error, download ms, KB) go into that wake-up's record as `oa`.

### Protocol

Sync request body (`board-sync.cpp`), new and changed fields:

```json
{"v":1, "device":"departure-board-001", "fw":"1.1.0", "hw":"ADAFRUIT_FEATHER_ESP32S3_NOPSRAM",
 "ota":{"ver":"def5678","st":1,"err":1,"n":0}, ...}
```

`hw` is the core's `build.board` (`ARDUINO_BOARD`). `ota` is present while the state isn't 0.

`ctl.ota` in the response, or `null`:

```json
{"ver":"def5678", "hw":"ADAFRUIT_FEATHER_ESP32S3_NOPSRAM", "url":"/v1/boards/departure-board-001/firmware/def5678.bin",
 "sha256":"9f2c…", "size":1093456, "until":1796598000}
```

The server sends it only when the board's `fw` is set in config and differs from what the board reports, the image
and its `.json` exist, the image's `hw` matches the board's, and `now < ota_until`.

`GET /v1/boards/<device>/firmware/<ver>.bin` (header `X-Board-Token`) serves the image. It's token-checked because the
image contains that board's token (`board-id-<serial>.h`) and `credentials.h` (WiFi passwords). Each request is logged as an `ota_download`
event.

### Server side

- **Firmware store:** `data/firmware/<device>/<ver>.bin` plus `<ver>.json` (`{ver, hw, sha256, size, built_at, profile}`).
  It's per device because the board's token is compiled into each image. `deploy.sh` never touches `data/`.
- **Config:** `fw` and `ota_until` (a TOML date-time with an offset) per board. Without `ota_until`, nothing is offered.
- **Events:** `board_ota` when the board's reported OTA state changes, `ota_download`, and `ota_applied` when its `fw`
  becomes the wanted one.
- **Problems:**
  - the wanted image isn't uploaded;
  - it was built for different hardware;
  - the window closed before the update;
  - the board gave up (4) or rolled back (5).

### Releasing

The version comes from the newest `fw-vX.Y.Z` tag, so tag first ([versioning.md](versioning.md)). A change that isn't in
git (`credentials.h`, `board-id-<serial>.h`) doesn't change the version: to send one over the air, use `--dev`.

```sh
tools/release-firmware.sh 002 busboard@<vps>              # clean tree only; prints the fw/ota_until lines to add
tools/release-firmware.sh --dev 002 busboard@<vps>        # bench: uncommitted changes, version 1.1.0-dev.<commits>.d<MMDDHHMMSS>
tools/release-firmware.sh --define OTA_TEST_FAIL_CONFIRM --dev ...   # test builds (see below)
tools/release-firmware.sh --no-upload ...                 # build and write the files locally only
```

The board is its serial: `src/departure-board/board-id-<serial>.h` holds its token and names its sketch.yaml profile
(`BOARD_PROFILE`), so it's always built for its own hardware. `hw` comes from the profile's `build.board`. The `.json`
is uploaded last, so the server never offers a half-copied image. The local copies are
`src/departure-board/build/release/<serial>-<ver>.bin` and `.json` (every board's are in that one directory); on the
server they're `<ver>.bin` and `<ver>.json` in the board's own directory.

### Security (plain HTTP for now)

- **Integrity:** the SHA-256 and size arrive in the LTE sync, separately from the image. Corruption, or tampering on
  the WiFi network, is caught before the image is committed, and the bootloader also checks the image's own embedded
  hash.
- **Exposure:** over plain HTTP, the board token is visible to anyone on the WiFi network. That's acceptable for your
  own hotspot.
- **Moving to HTTPS later:** give the VPS a DNS name with TLS, have the server send a full `https://` URL, and add a
  CA bundle to the firmware. The protocol doesn't change.

### Bench tests

1. **Happy path:** release a `--dev` build, set `fw`/`ota_until`, and watch it download over WiFi, reboot, confirm,
   and the server clear `ctl.ota`.
2. **Bad hash:** edit the `.json` so the sha256 is wrong. The board refuses with error 6, and after 3 tries goes to
   state 4.
3. **`--define OTA_TEST_FAIL_CONFIRM`:** the image treats every sync as failed, so it rolls back with error 10 and
   state 5.
4. **`--define OTA_TEST_PANIC_AT_BOOT`:** the image crashes on its unconfirmed first boot, so the bootloader rolls
   back (error 11).
5. **Power pulled mid-download:** the old image boots, and the next wake-up records error 12.
6. **Brownouts:** watch `brownout_count` during downloads.

### Running Feather and PowerFeather V2 boards side by side

- **The OTA path is the same on both:** each board keeps its own default partition table and bootloader, the
  firmware does the rollback itself, and `hw` gating means neither gets the other's image.
- **Swapping a board means a USB flash anyway**, since it's new hardware.
- **Still to do for the PowerFeather** (not OTA-specific):
  - ~~Board pins~~ (done: `board-config.h`, the same header positions except the e-paper's CS on D12, since D11 is
    GPIO45 there, a strapping pin).
  - Battery and solar: the driver is in `battery-driver.cpp` (PowerFeather-SDK charger and fuel gauge readings, charger set
    up on every boot). Still to do: telemetry for the new readings (battery current, charge %), and a guard against
    a charger reset between wake-ups.
  - ~~Build profile~~ (done: `powerfeather_v2` in `sketch.yaml`, `Revision=V2,USBMode=default`). The
    PowerFeather-SDK library goes in it with the battery driver.
  - Power: check LiFePO4 support on V2 (`Generic_LFP`), and whether the 1 A 3V3 buck-boost handles modem and WiFi
    peaks (or feed the modem from VBAT).
