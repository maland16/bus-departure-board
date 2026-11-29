
### Data downstream to ESP32
- Recent & Upcoming departures (Route #, deviation from schedule, est arrival time)
- Service Alerts
- optional text? Relevant city info?

### Data upstream from ESP32
- Battery voltage (SOC estimate?)
- Solar input voltage (could do current too as a stretch)
- Temperature (battery temp, external temp?)
- Timestamp of last update

## Telemetry reference

Every wake-up is recorded on the board (`src/departure-board/wake-log.cpp`, RTC memory, up to 16 records) and uploaded
at the next LTE sync in the sync request (`board-sync.cpp`). The server (`server/busboard/boards.py`) stores each
record in `busboard.db` (`telemetry` table) and, when `[grafana]` is enabled, forwards it to Grafana Cloud as the
`diagnostics` measurement, tagged with `device` and `fw` (git short hash of the firmware, `-dirty` if built with
uncommitted changes, `unknown` if `tools/update-git-version.sh` hasn't been run), timestamped with the board's clock.
So telemetry arrives about one sync (6 min) late, but nothing is lost while the board can't reach the server.

The request uses short keys to keep the cellular payload small; the mapping is `WAKE_FIELDS` / `LTE_FIELDS` in
`boards.py`. Full names:

| Field | Meaning |
| - | - |
| `solar_v`, `battery_v` | Voltages sampled at boot (sent as mV, `sv`/`bv`) |
| `chip_temp_c` | ESP32 internal temperature, reads a few degrees above the enclosure air (sent as 0.1 °C, `tc`) |
| `display_mode` | What's on the screen, see below (`dm`) |
| `display_result` | What this wake-up did to the screen, see below (`dr`) |
| `synced` | 1 when this wake-up did an LTE sync |
| `sync_result` | 0 no sync, 1 ok, 2 modem didn't answer, 3 no network, 4 no data connection, 5 HTTP failed, 6 bad response (`sy`) |
| `http_code` | Status of the sync request (negative = transport error, 0 = no sync) (`hc`) |
| `sync_in_s` | The interval the server asked for in that sync (`si`) |
| `time_since_last_update_s` | Age of the departures the board has: seconds since the server generated them (`da`) |
| `download_ms`, `refresh_ms` | The HTTP exchange / the e-paper refresh this wake-up (0 = skipped) (`dl`, `rf`) |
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
| `lte_wake_ms` | PWRKEY pulse (or power-on) until the modem answered `AT` (`wk`) |
| `lte_register_ms`, `lte_pdp_ms` | Until registered on the network / until the data connection was up (`rg`, `pd`) |
| `lte_http_ms`, `lte_total_ms` | The HTTP exchange / the whole modem session (`ht`, `tt`) |
| `lte_cold_boot` | 1 when the modem had to be powered on rather than woken from PSM (`cb`) |
| `lte_psm` | 1 when the network granted power saving mode (`psm`) |
| `lte_rssi`, `lte_ber` | From `AT+CSQ` (dBm, bit error rate index) (`rssi`, `ber`) |
| `lte_rsrp`, `lte_rsrq`, `lte_sinr`, `lte_band` | From `AT+CPSI?` (dBm, dB, dB, LTE band) (`rsrp`, `rsrq`, `sinr`, `band`) |
| `lte_operator`, `lte_cell`, `lte_tac` | MCC+MNC, cell id, tracking area (strings; tags on the `network` measurement) (`op`, `cell`, `tac`) |
| `modem_v` | The modem's own supply reading, `AT+CBC` (sent as mV, `mv`) |
| `lte_bytes_tx`, `lte_bytes_rx` | Request and response sizes (`tx`, `rx`) |
| `sync_failures_before` | Syncs in a row that failed before this one (`fb`) |
| `lte_forced_resets` | Modem cold boots forced by repeated failures since power-on (`fr`) |

OTA fields, on wake-ups that tried an OTA download over WiFi (the `oa` object, [ota.md](ota.md)):

| Field | Meaning |
| - | - |
| `ota_err` | 0 downloaded and verified, else the `ota_err` code from ota.md (1 = no known WiFi in range) (`er`) |
| `ota_wifi_ms`, `ota_wifi_rssi` | WiFi scan + join time, and the joined network's RSSI in dBm (0 = none found) (`wf`, `ws`) |
| `ota_download_ms`, `ota_kb` | The image download, and how much of it arrived (`dm`, `kb`) |

A second `network` measurement is written for wake-ups that synced, tagged with `operator`, `band` and `cell`, with
`rssi`, `rsrp`, `rsrq`, `sinr`, `psm`, `cold_boot` and `total_ms` fields.

**`display_mode`**: 0 none, 1 live data, 2 night time (no longer used), 3 unavailable (low battery or stale data)

**`display_result`**: 0 not attempted (no sync this wake-up or night time), 1 refreshed, 2 unchanged (refresh skipped), 3 sync failed, 4 bad data from server. After a failed sync (3 or 4) the board still redraws from the last departures it has, which shows up in `refresh_ms`.

The WiFi-era fields (`rssi`, `wifi_connect_ms`, `wifi_failures_before_connect`, `prev_awake_ms`, the `ssid` tag) are gone.
