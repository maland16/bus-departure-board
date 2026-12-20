## Telemetry reference

Every wake-up is recorded on the board (`src/departure-board/wake-log.cpp`, RTC memory, up to 16 records) and uploaded
at the next LTE sync in the sync request (`board-sync.cpp`). The server (`server/busboard/boards.py`) stores each
record in `busboard.db` (`telemetry` table) and, when `[grafana]` is enabled, forwards it to Grafana Cloud as the
`diagnostics` measurement, tagged with `device` and `fw` (git short hash of the firmware, `-dirty` if built with
uncommitted changes, `unknown` if `tools/update-git-version.sh` hasn't been run), timestamped with the board's clock.
So telemetry arrives about one sync (6 min) late, but nothing is lost while the board can't reach the server.
A board that didn't get a sync's response sends the same records again; the server stores and forwards each
record once (one row per device, `t` and `wake_count`).

Records more than 50 min old when they arrive aren't forwarded, because Grafana Cloud rejects samples that old: in
practice that's the night's last wake-up (23:00), which goes up with the 04:00 sync. They're still in `busboard.db`;
`/health` counts them (`grafana.skipped_old`).

The server also pushes its own `board_status` measurement (tagged `device`, server time, every minute, whether or not
the board is syncing): `in_service` (1 from 04:00 to 23:00 local), `overdue` (1 when the board has gone quiet in
service hours, see server/README.md "Quiet boards") and `last_sync_age_s`.

The request uses short keys to keep the cellular payload small; the mapping is `WAKE_FIELDS` / `LTE_FIELDS` /
`OTA_FIELDS` in `boards.py`. Full names:

| Field | Meaning |
| - | - |
| `solar_v`, `battery_v` | Voltages sampled at boot (sent as mV, `sv`/`bv`). Adafruit Feather boards read them through resistor dividers. PowerFeather boards read the panel from the charger's ADC and the cell from the fuel gauge; `solar_v` is then whatever supplies the board, USB's ~4.9 V on the bench |
| `chip_temp_c` | ESP32 internal temperature, reads a few degrees above the enclosure air (sent as 0.1 °C, `tc`) |
| `display_mode` | What's on the screen, see below (`dm`) |
| `display_result` | What this wake-up did to the screen, see below (`dr`) |
| `synced` | 1 when this wake-up did an LTE sync |
| `sync_result` | 0 no sync, 1 ok, 2 modem didn't answer, 3 no network, 4 no data connection, 5 HTTP failed, 6 bad response, 7 no usable SIM (`sy`) |
| `http_code` | Status of the sync request (negative = transport error, 0 = no sync) (`hc`) |
| `sync_in_s` | The interval the server asked for in that sync (`si`) |
| `time_since_last_update_s` | Age of the departures the board has: seconds since the server generated them (`da`) |
| `refresh_ms` | The e-paper refresh this wake-up (0 = skipped) (`rf`) |
| `awake_ms` | The whole wake-up, boot to deep sleep (`aw`) |
| `wake_count` | Boots since power-on. Dropping back to a low number means power was lost (`wc`) |
| `crash_count`, `last_crash_reason` | Panics/watchdog resets since power-on, and the `reset_reason` value of the latest one (`cc`, `lc`) |
| `brownout_count` | Brownout resets since power-on (`bc`) |
| `reset_reason` | Why this boot happened (ESP-IDF `esp_reset_reason_t`: 1 power-on, 3 software, 4 panic, 5 interrupt WDT, 6 task WDT, 7 other WDT, 8 deep sleep wake, 9 brownout) (`rr`) |
| `heap_min` | Lowest free heap this boot (bytes) (`hm`) |
| `ota_state` | 0 none, 1 requested, 2 downloading, 3 applied, 4 failed, 5 rolled back, 6 downloaded (see [ota.md](ota.md)) (`ot`) |
| `t_from_board` | 1 when the point's timestamp is the board's clock, 0 when the server had to stamp it (clock not set yet) |

LTE fields, on wake-ups that synced (the `lte` object in the request):

| Field | Meaning |
| - | - |
| `lte_wake_ms` | PWRKEY pulse (or power-on) until the modem answered `AT` (`wk`); on a cold boot, until it settled (answered without a break for 5 s, or said it was registered, since the 12-20 change), so up to ~5 s more than before the 12-18 settle change |
| `lte_register_ms` | Until registered on the network (`rg`) |
| `lte_cell_ms` | After registering, until `AT+CSQ` showed the cell's signal; it gives up and carries on at 15 s (`cl`) |
| `lte_pdp_ms` | Until the data connection was up (`pd`) |
| `lte_http_ms`, `lte_total_ms` | The HTTP exchange / the whole modem session (`ht`, `tt`) |
| `lte_cold_boot` | 1 when the modem was powered on (or hard reset) and wasn't registered yet, so it got the cold-boot configuration (`cb`). A modem that powered on and registered by itself from its saved settings reads 0, as does a modem off overnight that the morning's 1 s PSM wake-up pulse powers on: tell those apart from PSM wakes by `lte_wake_ms` (~3.7-4 s from PSM, ~7-12 s after a power-on pulse, settle included) and `lte_register_ms` (~7 s when it registered from scratch) |
| `lte_psm` | 1 when the network granted power saving mode (`psm`) |
| `lte_rssi`, `lte_ber` | From `AT+CSQ` (dBm, bit error rate index; always 99, "unknown", on LTE-M) (`rssi`, `ber`) |
| `lte_rsrp`, `lte_rsrq`, `lte_sinr`, `lte_band` | From `AT+CPSI?` (dBm, dB, dB, LTE band) (`rsrp`, `rsrq`, `sinr`, `band`) |
| `lte_operator`, `lte_cell`, `lte_tac` | MCC+MNC, cell id, tracking area (strings: in `busboard.db` only, not Grafana) (`op`, `cell`, `tac`) |
| `modem_v` | The modem's own supply reading, `AT+CBC` (sent as mV, `mv`) |
| `lte_bytes_tx`, `lte_bytes_rx` | Request and response sizes (`tx` is 0 when the TCP connect failed) (`tx`, `rx`) |
| `sync_failures_before` | Syncs in a row that failed before this one (`fb`) |
| `lte_forced_resets` | Modem cold boots forced by repeated failures since power-on (`fr`) |
| `lte_hard_reset` | 1 when this sync began with a hard reset of the modem (PWRKEY held 16 s, [lte.md](lte.md)) (`hd`) |
| `lte_hard_resets` | Modem hard resets since power-on (`hr`) |

OTA fields, on wake-ups that tried an OTA download over WiFi (the `oa` object, [ota.md](ota.md)):

| Field | Meaning |
| - | - |
| `ota_err` | 0 downloaded and verified, else the `ota_err` code from ota.md (1 = no known WiFi in range) (`er`) |
| `ota_wifi_ms`, `ota_wifi_rssi` | WiFi scan + join time, and the joined network's RSSI in dBm (0 = none found) (`wf`, `ws`) |
| `ota_download_ms`, `ota_kb` | The image download, and how much of it arrived (`dm`, `kb`) |

Bus WiFi fields, on wake-ups that scanned for buses' WiFi networks ("Metro <bus>"): every daytime wake-up except the
one whose night sync ran past 04:00 and a new OTA image's first boot (the `bw` object; `bus-wifi.cpp`):

| Field | Meaning |
| - | - |
| `bus_scan_ms` | How long the scan took, from turning WiFi on to the scan's end (`ms`). It overlaps the e-paper refresh on wake-ups without a sync. On sync wake-ups it runs before the modem wakes. In fw 1bca3ec it ran until the results were collected after the refresh, ~5 s, and the sightings' times were up to ~4 s late |
| `wifi_networks` | Networks of any kind found (`n`) |
| `bus_seen` | How many "Metro ..." networks were found (the length of `b`; the board keeps the 4 strongest) |
| `bus_scan_at_ms` | When the scan ended, in ms from boot (`at`; busboard.db only) |

Each bus in `b` (`[bus, rssi, channel]`: the SSID after "Metro ", at most 7 printable ASCII characters, other bytes
sent as `?`; dBm; WiFi channel) becomes a row in `busboard.db` `bus_sightings`, timed `t + bus_scan_at_ms / 1000`,
with the board's configured stop. The sightings themselves don't go to Grafana.

**`display_mode`**: 0 none, 1 live data, 2 night time (no longer used), 3 unavailable (low battery or stale data)

**`display_result`**: 0 departures not drawn (none yet, the unavailable screen, a wake-up that rebooted into an OTA image) or drawn before that wake-up's sync (the night's last one), 1 refreshed, 2 unchanged (refresh skipped), 3 the sync's HTTP request failed, 4 bad data from server. After a failed sync (3 or 4) the board still redraws from the last departures it has, which shows up in `refresh_ms`. Syncs that failed before the HTTP request (modem, network, data connection) show 1 or 2 here; `sync_result` says why.

Times are 32-bit on the board since 2026-12-01; before that `lte_*_ms` wrapped past 65.5 s (a 72 s failed session
read 6293) and `ota_download_ms` stopped at 65535.

Gone: the WiFi-era fields (`rssi`, `wifi_connect_ms`, `wifi_failures_before_connect`, `prev_awake_ms`, the `ssid`
tag); `download_ms` (it was always `lte_http_ms`), `modem_mv` in Grafana (`modem_v` is the same reading) and the
`network` measurement (it repeated the `lte_*` fields), all three since 2026-12-01.
