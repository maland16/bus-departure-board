# Departure board server

Builds each stop's list of upcoming departures from GP Metro's GTFS feeds and serves it as a small JSON payload
to the e-ink boards, which sync over LTE. It also watches vehicle positions to see when buses actually leave each stop, and logs its
predictions next to those departures, so the estimates can keep being improved.

- `GET /`: status dashboard: are the boards syncing, are the feeds fresh, is logging keeping up, per-stop departures,
  accuracy and drift correction, and recent events.
- `GET /stops/1117/departures`: the stop's payload as last computed (the boards get it from their sync, see below).
  Add `?debug=1` for every computed field.
- `GET /health`: the same status as JSON (503 if the schedule isn't loaded or TripUpdates are over 5 min old).

Every 30 s the server fetches the realtime feeds and computes every stop's departures once; board syncs are answered
from those payloads. Every 2 min it also logs the predictions and archives the raw feeds.

## How departures are worked out

For each scheduled visit to the stop, the first rule that applies:

| `src` | Meaning |
| - | - |
| 2 | The realtime feed predicts this stop. Matched on `stop_sequence`, since some trips visit the stop twice |
| 1 | No prediction for this stop: the schedule is shifted by the delay at the nearest stop that has one, preferring an earlier stop (usually the first) |
| 0 | Schedule only |

- If the trip's bus hasn't reported its position in 15 minutes, its prediction is ignored. These "ghost" buses appear
  wildly late in the feed.
- At timepoints, a departure is never shown earlier than scheduled: buses wait there, even when the feed says
  otherwise. This doesn't apply where a trip ends.
- Trips that drop out of the feed for a poll keep their last prediction for 2 minutes.
- If a trip has no usable TripUpdate but its bus is reporting its position, the delay is taken from where the bus is
  (its report time minus its scheduled time at the stop it's at or heading to). If the bus is already past this
  stop, the departure is dropped.
- Estimates allow for buses waiting at timepoints the bus hasn't reached yet, which the feed doesn't model (it can show
  a bus as 12 min early for a whole trip). A trip that hasn't started is never shown early, and a trip with no bus
  assigned yet has its lateness capped at 10 minutes, since that lateness is inherited through the block and can run away.
- **Drift correction** (`drift_correction`, on): buses leave a steady ~1 min later than GP Metro predicts, by an amount
  that varies by route and place but not with how far ahead the prediction was made. For each route, direction and
  stop, the server learns that offset from actual departures (from vehicle positions) over the last 3 hours, and
  shifts predictions by it, scaled down until a few departures have been seen, capped at 5 minutes and faded out in the
  last 3 minutes before a departure, where the feed is already good. Feed glitches (errors over 10 min) and vaguely
  known departures aren't learned from. It never moves a departure before its scheduled time at a timepoint. Learned
  state is rebuilt from `busboard.db` on restart; the dashboard and `/health` show the corrections.
- Optional, off by default (`block_propagation`): a trip can't start before its bus finishes the previous trip on the
  same block. Re-measure with `busboard.accuracy` before turning it on.
- Departures more than 60 s in the past are dropped.

GP Metro's feeds: the static zip is rebuilt nightly with a rolling ~30-day `calendar_dates.txt`. Realtime predictions
are absolute times. About a quarter of trips have no headsign, so the trip's last stop name is used instead.

## Accuracy against actual departures

Each realtime poll (every 30 s), the server tracks every bus on a trip that serves a watched stop. GP Metro's vehicles
report the stop they're at or heading to, so a stop is departed once the bus reports a later one. Each departure goes
into `observed_departures` in `busboard.db`, with the window it happened in (`departed_after`, `departed_by`). The
dashboard shows each stop's mean absolute error for predictions made 5-20 minutes ahead over the last 24 hours.

To test a change to the estimates against real outcomes, replay the archive through it:

```sh
rsync -a busboard@<vps>:busboard/data/ data-vps/               # data-vps/ is gitignored; no --delete
uv run python -m busboard.accuracy data-vps                     # by minutes before departure
uv run python -m busboard.accuracy data-vps --by src            # or --by stop / route
uv run python -m busboard.accuracy data-vps --config trial.toml # e.g. with block_propagation = true
uv run python -m busboard.accuracy data-vps --rows acc.jsonl    # every scored prediction
```

Actual departures come from the live observations where available (30 s resolution). Otherwise they're worked out
from the archived vehicle positions (2 min resolution). Stops added to the config later can be scored on older
archives too, since predictions only need the realtime feeds.

## Logs

Everything is under `data/` on the server (`~/busboard/data`):

| Path | What | Kept |
| - | - | - |
| `busboard.db` `predictions` | Every 2 min, each stop's departures up to 60 min ahead, as served (`est` includes the drift correction, `drift_s` says how much), with `shown` (in the payload) and debug columns: `src`, `stop_sequence`, `vehicle_id`, `vehicle_age_s`, `rt_updates`, `origin_delay_s`, `ref_stop_sequence`, `timepoint_wait_s`, `held_at_timepoint`, `from_vehicle`, `stale_vehicle` | 30 days |
| `busboard.db` `observed_departures` | When buses actually left each watched stop | 30 days |
| `busboard.db` `telemetry` | Every board wake-up record, as uploaded (see "The boards") | 30 days |
| `busboard.db` `bus_sightings` | Buses whose WiFi a board saw: `device`, `stop_code`, `t`, `bus`, `rssi`, `channel` (see "The boards") | 30 days |
| `busboard.db` `vehicle_positions` | Every poll (30 s), lat/lon, speed (m/s), bearing, trip, stop and status of the buses within `position_log_radius_m` (1500 m) of a board's stop, one row per report, for comparing with the WiFi sightings | 30 days |
| `archive/YYYYMMDD/HHMMSS/` | Both realtime feeds every 2 min (gzipped, ~10 MB/day), for replaying | 30 days |
| `archive/static/` | Every static feed version seen | 60 versions |
| `logs/events-YYYYMMDD.jsonl` | Startup, static rebuilds (incl. how many trip IDs survived), feed and Grafana errors and recoveries, trip-ID match dips (with a sample of unmatched IDs) | 30 days |

Archive directories, event log names and their timestamps are in the server's local time: UTC on the VPS.

Live accuracy, straight from the database (no replay needed):

```sql
-- Mean absolute error by minutes ahead, last 7 days
SELECT (a - p.ts) / 300 * 5 AS min_ahead, COUNT(*), AVG(ABS(p.est - a)) / 60.0 AS mae_min
FROM predictions p JOIN (SELECT *, (departed_after + departed_by) / 2 AS a FROM observed_departures
                         WHERE departed_after IS NOT NULL AND departed_by - departed_after <= 180) o
  USING (service_date, trip_id, stop_code, stop_sequence)
WHERE p.ts > strftime('%s', 'now') - 7 * 86400 AND a > p.ts GROUP BY 1 ORDER BY 1;
```

## The boards

Each board syncs over LTE with `POST /v1/boards/<device>/sync` (header `X-Board-Token`), see `busboard/boards.py` and
[docs/lte.md](../docs/lte.md). The request carries its buffered per-wake telemetry; the response is the stop's payload
(below) plus `ctl`:

```json
{"v":1,"now":...,"deps":[...],"ctl":{"sync_in":360,"ota":null,"bus_scan":true}}
```

- `sync_in`: seconds until the next sync (`[boards] default_sync_interval_s`, or `idle_sync_interval_s` when the stop
  has nothing within `idle_lookahead_s`; the firmware caps it at 1350 s, see `config.example.toml`).
- `ota`: `null`, or `{"ver","hw","url","sha256","size","until"}` when the board should run other firmware (below).
- `bus_scan`: whether the board scans for buses' WiFi (`bus_scan` in its `[boards.devices]` table, on by default).

Boards, their tokens and their stops are in `config.toml` (`[boards.devices]`). The stop is only set there: a
board learns it from each sync, so moving one is a config change and a deploy. Telemetry rows go into `busboard.db` (`telemetry`)
and, with `[grafana] enabled`, are forwarded to Grafana Cloud from a background thread, except records over 50 min
old, which Grafana Cloud would refuse (field reference in [docs/dataSchema.md](../docs/dataSchema.md)). The dashboard's **Boards** section shows each board's last sync, power,
LTE signal and firmware; `/health` has the same as JSON; `/v1/boards/<device>/payload` shows what a board would get.

**Quiet boards.** A board is *overdue* when, in service hours (04:00-23:00 in the feed's timezone), it hasn't synced
for three of the intervals it was last given plus 2 min (20 min normally, ~70 min on idle syncs). Only service hours
count, so the night's sleep doesn't, and a board that's still quiet at 23:00 stays overdue overnight and after 04:00
until it syncs: the end and start of service never clear it. `/health` lists it under `problems`. Every minute the
server pushes a `board_status` point per board to Grafana (`in_service`, `overdue`, `last_sync_age_s`; in Prometheus
`board_status_overdue{device=...}` etc.), and Grafana's alert emails when `overdue` goes to 1 and again when it's
back to 0. The event log gets `board_quiet` / `board_back`. `alert = false` in a board's `[boards.devices]` table
(for one on the bench) keeps its `overdue` at 0 and its silence off `/health`. Unlike `diagnostics`, `board_status` stops only when the server
does, so its absence in Grafana means the server (or the VPS) is down.

**Bus WiFi sightings.** GP Metro buses broadcast WiFi named "Metro <bus>". On every daytime wake-up (90 s) the board
scans for them and reports the buses in range, with signal strength and channel. The server stores each one in
`busboard.db` `bus_sightings`, with the stop the board is configured for and the time the scan ended. These are buses
actually seen at the stop, to compare with predictions and `observed_departures` (by `vehicle_id`, if the SSID's
number is the bus's vehicle id). It's a sample, not a full log: a bus is in range for maybe 20-60 s, and the board
looks once every 90 s. The dashboard shows each board's sightings over the last 24 h. Grafana gets `bus_seen`,
`bus_scan_ms` and `wifi_networks` for each wake-up. To stop the scans (each costs ~1.5 s of WiFi on sync wake-ups),
set `bus_scan = false` for the board. The board picks this up at its next sync.

### Firmware updates

Boards download new firmware over a local WiFi network (a phone hotspot) when their sync asks them to; the whole
flow is in [docs/ota.md](../docs/ota.md). From this repo:

1. `tools/release-firmware.sh <serial> busboard@<vps>` builds that board's image from a clean tree (`--dev` for a bench build) and uploads the
   image and its `.json` (sha256, size, `hw`) to `data/firmware/<device>/` on the host.
2. Set `fw` to the version it printed and `ota_until` (a date-time with its UTC offset) under that board's
   `[boards.devices."<device>"]`, then deploy.

`ctl.ota` is only sent while `ota_until` hasn't passed, the image is uploaded, and its `hw` matches the hardware the
board reports. The board fetches it from `GET /v1/boards/<device>/firmware/<ver>.bin` (token-checked, since the image
holds that board's credentials). The dashboard's Boards row shows the OTA state and last error; "Needs attention"
says when an update isn't being offered and why, or when the board gave up or rolled back. Events: `board_ota`,
`ota_download`, `ota_applied`.

### Payload (schema v1)

```json
{"v":1,"now":1794070000,"tz":-18000,"live":true,"stop":"1117","name":"Congress St + Center St",
 "deps":[{"r":"4","h":"Metro Pulse","t":1794070420,"s":1794070380,"src":2}, ...],"alerts":[]}
```

| Field | Meaning |
| - | - |
| `now` | Epoch s. In a sync response, the time of the request (the board sets its clock from it); in `/stops/<code>/departures`, when it was computed |
| `tz` | The stop's UTC offset at `now` in seconds (-18000 = EST), for showing clock times without DST rules on the board |
| `live` | `false` when GP Metro's realtime feed has been down for 10 min: every time is the schedule |
| `deps` | Up to 12 departures, soonest first, excluding trips that end here. 12 rather than 8 so a board that syncs every few minutes still has rows left as buses leave |
| `r`, `h` | Route and headsign |
| `t`, `s` | Estimated and scheduled departure (epoch s) |
| `src` | 2 = predicted for this stop, 1 = estimated from another stop, 0 = schedule only |

New fields may be added within v1; boards should ignore ones they don't know.

## Running

```sh
cd server
cp config.example.toml config.toml   # first time only: config.toml holds this machine's settings and isn't in git
uv sync
uv run pytest
uv run uvicorn busboard.app:app --port 8080     # BUSBOARD_CONFIG=... to use another config file
```

## Deploying

```sh
BUSBOARD_CONFIG=server/config.vps.toml server/deploy/deploy.sh busboard@<vps>
```

The host is required (or `BUSBOARD_HOST=user@host`); `BUSBOARD_CONFIG` picks the local config file to upload as the
host's `config.toml` (default `server/config.toml`).

The server's version comes from the newest `server-vX.Y.Z` tag; the dashboard and `/health` show it
([docs/versioning.md](../docs/versioning.md)).

This copies `server/` to `~/busboard`, installs `uv` if needed, enables lingering, and runs it as a systemd **user**
service on port 8080.

### On a VPS

The boards reach the server from the public internet, so it runs on a small VPS (any Debian/Ubuntu box with 1 GB RAM
and a public IPv4 address; the modem's data connection is IPv4-only). One-time setup as root:

```sh
adduser --disabled-password --gecos '' busboard
mkdir -p ~busboard/.ssh && cp ~/.ssh/authorized_keys ~busboard/.ssh/ && chown -R busboard: ~busboard/.ssh
apt update && apt install -y rsync unattended-upgrades ufw
ufw allow 22/tcp && ufw allow 8080/tcp && ufw enable
loginctl enable-linger busboard
```

Then from this repo:

1. Give the VPS its own config: `cp server/config.toml server/config.vps.toml` (gitignored). Add `[grafana]` (enabled,
   url, user, token) and a `[boards.devices."departure-board-<serial>"]` entry with a long random token
   (`openssl rand -hex 24`). `deploy.sh` uploads `$BUSBOARD_CONFIG` (default `server/config.toml`) as the host's `config.toml`.
2. `BUSBOARD_CONFIG=server/config.vps.toml server/deploy/deploy.sh busboard@<vps>`, then `curl http://<vps>:8080/health`.
3. Add a DNS A record (e.g. `busboard.<your domain>`) and put the name, port 8080 and token in the board's
   `credentials.h` (`BOARD_SERVER_HOST`, `BOARD_SERVER_PORT`) and the token in its `board-id-<serial>.h`
   (`BOARD_TOKEN`, from `src/board-id-example.h`).

The service runs on 8080 as an unprivileged user. To serve on :80 instead, add
`net.ipv4.ip_unprivileged_port_start=80` under `/etc/sysctl.d/`, change `--port` in `deploy/busboard.service`, and open
80 in the firewall. Nothing on the home network is exposed; the only writable route is the token-checked sync, and the
dashboard, `/health` and departures are readable by anyone who knows the address.

#### Host metrics (Grafana Alloy)

The VPS sends its own CPU, memory, disk and network metrics to Grafana Cloud with Grafana Alloy, labelled like
Grafana Cloud's Linux Server integration (`job="integrations/node_exporter"`, `instance=<hostname>`). Set up as root:

```sh
mkdir -p /etc/apt/keyrings && curl -fsSL https://apt.grafana.com/gpg.key | gpg --dearmor -o /etc/apt/keyrings/grafana.gpg
echo "deb [signed-by=/etc/apt/keyrings/grafana.gpg] https://apt.grafana.com stable main" > /etc/apt/sources.list.d/grafana.list
apt-get update && apt-get install -y alloy
```

Copy `deploy/alloy/config.alloy` to `/etc/alloy/config.alloy` and append the credentials to `/etc/default/alloy`
(`chmod 600`): `GCLOUD_PROM_URL` (the `[grafana]` url's host + `/api/prom/push`), `GCLOUD_PROM_USER` and
`GCLOUD_PROM_TOKEN` (the same user and token as `[grafana]`). Then `systemctl enable --now alloy`. Alloy uses about
200 MB of RAM.

Logs: `ssh busboard@<vps> journalctl --user -u busboard -f`. Requests from internet scanners (404s, "Invalid HTTP
request received") are normal on a public port.

Startup takes ~2 s on the VPS while the static feed is indexed.
