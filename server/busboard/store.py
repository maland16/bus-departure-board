"""The prediction log: what the server predicted for each stop, and when buses actually left (SQLite).

data/busboard.db
  predictions           every log_interval_s, each stop's departures up to log_ahead_s ahead, as served
                        (est includes the drift correction; est - drift_s is the raw estimate), with the
                        Departure's debug fields. `shown`: the row was in the boards' payload.
  observed_departures   when buses actually left the watched stops, from vehicle positions (observe.py)
  telemetry             one row per board wake-up, uploaded in batches at each LTE sync (boards.py); the
                        common numbers as columns, everything as JSON in `raw`
  bus_sightings         buses whose WiFi ("Metro <bus>") a board saw in a wake-up's scan, at the stop it was
                        configured for. `t` is when the scan ended (board clock unless t_from_board is 0);
                        `bus` is the SSID after "Metro ", expected to be the bus number (VehiclePosition id)
  vehicle_positions     lat/lon fixes of buses near the boards' stops, every poll (positions.py); one row per
                        report (vehicle_id, ts), speed in m/s
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path

from .departures import Departure

SCHEMA = """
CREATE TABLE IF NOT EXISTS predictions (
  ts INTEGER NOT NULL, stop_code TEXT NOT NULL, service_date TEXT NOT NULL, trip_id TEXT NOT NULL,
  stop_sequence INTEGER, route TEXT, sched INTEGER, est INTEGER, src INTEGER, shown INTEGER,
  drift_s INTEGER, timepoint_wait_s INTEGER, held_at_timepoint INTEGER, stale_vehicle INTEGER,
  from_vehicle INTEGER, block_delay_s INTEGER, vehicle_id TEXT, vehicle_age_s INTEGER, rt_updates INTEGER,
  origin_delay_s INTEGER, ref_stop_sequence INTEGER
);
CREATE INDEX IF NOT EXISTS predictions_ts ON predictions(stop_code, ts);
CREATE INDEX IF NOT EXISTS predictions_trip ON predictions(service_date, trip_id);
CREATE TABLE IF NOT EXISTS observed_departures (
  service_date TEXT NOT NULL, trip_id TEXT NOT NULL, stop_code TEXT NOT NULL, stop_sequence INTEGER NOT NULL,
  stop_id TEXT, route TEXT, sched INTEGER, departed_after INTEGER, departed_by INTEGER NOT NULL,
  vehicle_id TEXT, seen_at_stop INTEGER,
  PRIMARY KEY (service_date, trip_id, stop_code, stop_sequence)
);
CREATE INDEX IF NOT EXISTS observed_by ON observed_departures(departed_by);
CREATE TABLE IF NOT EXISTS telemetry (
  device TEXT NOT NULL, t INTEGER NOT NULL, received_at INTEGER NOT NULL, synced INTEGER, sync_result INTEGER,
  fw TEXT, battery_mv INTEGER, solar_mv INTEGER, chip_temp_dc INTEGER, awake_ms INTEGER, refresh_ms INTEGER,
  display_result INTEGER, display_mode INTEGER, http_code INTEGER, lte_total_ms INTEGER, lte_rsrp INTEGER,
  lte_rssi INTEGER, lte_psm INTEGER, lte_cold_boot INTEGER, wake_count INTEGER, crash_count INTEGER, raw TEXT
);
CREATE INDEX IF NOT EXISTS telemetry_device_t ON telemetry(device, t);
CREATE TABLE IF NOT EXISTS bus_sightings (
  device TEXT NOT NULL, stop_code TEXT, t INTEGER NOT NULL, bus TEXT NOT NULL, rssi INTEGER, channel INTEGER,
  received_at INTEGER NOT NULL, t_from_board INTEGER,
  PRIMARY KEY (device, t, bus)
);
CREATE INDEX IF NOT EXISTS bus_sightings_stop_t ON bus_sightings(stop_code, t);
CREATE TABLE IF NOT EXISTS vehicle_positions (
  vehicle_id TEXT NOT NULL, ts INTEGER NOT NULL, trip_id TEXT, lat REAL NOT NULL, lon REAL NOT NULL, speed REAL,
  bearing REAL, stop_id TEXT, status INTEGER,
  PRIMARY KEY (vehicle_id, ts)
);
CREATE INDEX IF NOT EXISTS vehicle_positions_ts ON vehicle_positions(ts);
"""

# A board re-sends its records when it didn't get the sync's response, even if the server stored them:
# one row per (device, t, wake_count). Earlier databases may already hold duplicates, so they go first.
TELEMETRY_DEDUPE = """
DELETE FROM telemetry WHERE rowid NOT IN (SELECT MIN(rowid) FROM telemetry GROUP BY device, t, wake_count);
CREATE UNIQUE INDEX telemetry_record ON telemetry(device, t, wake_count);
"""

# Departure fields stored as-is (the rest of the columns are filled in by record_predictions)
DEPARTURE_COLUMNS = [
    "service_date", "trip_id", "stop_sequence", "route", "sched", "est", "src", "drift_s", "timepoint_wait_s",
    "held_at_timepoint", "stale_vehicle", "from_vehicle", "block_delay_s", "vehicle_id", "vehicle_age_s",
    "rt_updates", "origin_delay_s", "ref_stop_sequence",
]
COLUMNS = ["ts", "stop_code", "shown", *DEPARTURE_COLUMNS]

SIGHTING_COLUMNS = ["device", "stop_code", "t", "bus", "rssi", "channel", "received_at", "t_from_board"]

POSITION_COLUMNS = ["vehicle_id", "ts", "trip_id", "lat", "lon", "speed", "bearing", "stop_id", "status"]

TELEMETRY_COLUMNS = ["device", "t", "received_at", "synced", "sync_result", "fw", "battery_mv", "solar_mv",
                     "chip_temp_dc", "awake_ms", "refresh_ms", "display_result", "display_mode", "http_code",
                     "lte_total_ms", "lte_rsrp", "lte_rssi", "lte_psm", "lte_cold_boot", "wake_count", "crash_count",
                     "raw"]


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute("PRAGMA synchronous = NORMAL")  # WAL keeps this safe across power cuts
            self._db.execute("PRAGMA journal_size_limit = 67108864")  # don't leave a huge WAL behind (64 MB)
            self._db.executescript(SCHEMA)
            if not self._db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'telemetry_record'").fetchone():
                self._db.executescript(TELEMETRY_DEDUPE)
            self._db.commit()

    # ---- writing
    def record_predictions(self, stop_code: str, ts: int, departures: list[Departure], shown: set[tuple]) -> int:
        """shown: (trip_id, stop_sequence) of the departures in the boards' payload."""
        values = []
        for d in departures:
            row = [ts, stop_code, int((d.trip_id, d.stop_sequence) in shown)]
            for c in DEPARTURE_COLUMNS:
                x = getattr(d, c)
                row.append(int(x) if isinstance(x, bool) else x)
            values.append(row)
        if values:
            with self._lock, self._db:
                self._db.executemany(
                    f"INSERT INTO predictions ({','.join(COLUMNS)}) VALUES ({','.join('?' * len(COLUMNS))})", values)
        return len(values)

    def record_departures(self, departures: list, stop_codes: dict[str, str], routes: dict[str, str]) -> None:
        """departures: ObservedDeparture list; stop_codes: stop_id -> code; routes: trip_id -> route."""
        if not departures:
            return
        with self._lock, self._db:
            self._db.executemany(
                "INSERT OR IGNORE INTO observed_departures (service_date, trip_id, stop_code, stop_sequence, stop_id,"
                " route, sched, departed_after, departed_by, vehicle_id, seen_at_stop) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [(o.service_date, o.trip_id, stop_codes.get(o.stop_id, o.stop_id), o.stop_sequence, o.stop_id,
                  routes.get(o.trip_id), o.sched, o.departed_after, o.departed_by, o.vehicle_id, int(o.seen_at_stop))
                 for o in departures],
            )

    def record_telemetry(self, rows: list[dict]) -> list[dict]:
        """rows: expanded wake records from boards.wake_rows(). Returns the ones that were new: a board
        that missed a sync's response sends the same records again."""
        sql = (f"INSERT OR IGNORE INTO telemetry ({','.join(TELEMETRY_COLUMNS)})"
               f" VALUES ({','.join('?' * len(TELEMETRY_COLUMNS))})")
        new = []
        with self._lock, self._db:
            for r in rows:
                values = [r.get(c) for c in TELEMETRY_COLUMNS[:-1]] + [json.dumps(r, separators=(",", ":"))]
                if self._db.execute(sql, values).rowcount:
                    new.append(r)
        return new

    def record_sightings(self, rows: list[dict]) -> None:
        """rows: from boards.sighting_rows(), for the wake records record_telemetry() found new."""
        if not rows:
            return
        with self._lock, self._db:
            self._db.executemany(
                f"INSERT OR IGNORE INTO bus_sightings ({','.join(SIGHTING_COLUMNS)})"
                f" VALUES ({','.join('?' * len(SIGHTING_COLUMNS))})",
                [[r.get(c) for c in SIGHTING_COLUMNS] for r in rows])

    def record_positions(self, fixes: list) -> int:
        """fixes: positions.Fix list. A vehicle's report stays in the feed until its next one, so the
        same (vehicle_id, ts) comes back on later polls and is stored once. Returns the rows added."""
        if not fixes:
            return 0
        with self._lock, self._db:
            before = self._db.total_changes
            self._db.executemany(
                f"INSERT OR IGNORE INTO vehicle_positions ({','.join(POSITION_COLUMNS)})"
                f" VALUES ({','.join('?' * len(POSITION_COLUMNS))})",
                [[getattr(f, c) for c in POSITION_COLUMNS] for f in fixes])
            return self._db.total_changes - before

    def prune(self, retention_days: int) -> None:
        cutoff = int(time.time()) - retention_days * 86400
        with self._lock, self._db:
            self._db.execute("DELETE FROM predictions WHERE ts < ?", (cutoff,))
            self._db.execute("DELETE FROM observed_departures WHERE departed_by < ?", (cutoff,))
            self._db.execute("DELETE FROM telemetry WHERE received_at < ?", (cutoff,))
            self._db.execute("DELETE FROM bus_sightings WHERE received_at < ?", (cutoff,))
            self._db.execute("DELETE FROM vehicle_positions WHERE ts < ?", (cutoff,))

    # ---- reading
    def accuracy(self, since: int, lo_s: int = 300, hi_s: int = 1200, max_uncertainty_s: int = 90) -> dict[str, dict]:
        """Per stop: error of predictions made lo_s..hi_s before the observed departure. Each logged
        prediction counts once."""
        q = """
        SELECT p.stop_code, COUNT(*) AS n, AVG(ABS(p.est - a)) AS mae, AVG(p.est - a) AS bias,
               AVG(ABS(p.est - a) <= 120) AS w2
        FROM (SELECT p.stop_code, p.est, p.ts, (o.departed_after + o.departed_by) / 2 AS a
              FROM predictions p JOIN observed_departures o
                ON o.service_date = p.service_date AND o.trip_id = p.trip_id AND o.stop_code = p.stop_code
               AND o.stop_sequence = p.stop_sequence
              WHERE p.ts >= :since AND o.departed_after IS NOT NULL AND o.departed_by - o.departed_after <= :unc * 2
             ) p
        WHERE a - p.ts >= :lo AND a - p.ts < :hi
        GROUP BY p.stop_code
        """
        with self._lock:
            rows = self._db.execute(q, {"since": since, "unc": max_uncertainty_s, "lo": lo_s, "hi": hi_s}).fetchall()
        return {r["stop_code"]: dict(r) for r in rows}

    def drift_training(self, since: int) -> list[dict]:
        """Past raw predictions (logged estimate minus the drift applied) with their observed departure,
        to warm-start the drift model after a restart."""
        with self._lock:
            return [dict(r) for r in self._db.execute(
                """SELECT p.ts, p.service_date, p.trip_id, p.stop_code, p.stop_sequence, p.src,
                          p.est - COALESCE(p.drift_s, 0) AS raw_est,
                          (o.departed_after + o.departed_by) / 2 AS actual
                   FROM predictions p JOIN observed_departures o
                     ON o.service_date = p.service_date AND o.trip_id = p.trip_id AND o.stop_code = p.stop_code
                    AND o.stop_sequence = p.stop_sequence
                   WHERE p.ts >= ? AND p.src IN (1, 2) AND o.departed_after IS NOT NULL
                     AND o.departed_by - o.departed_after <= 180""", (since,))]

    def counts_since(self, since: int) -> dict[str, dict]:
        """Per stop: predictions logged and departures observed since `since`."""
        out: dict[str, dict] = {}
        with self._lock:
            for r in self._db.execute("SELECT stop_code, COUNT(*) FROM predictions WHERE ts >= ? GROUP BY 1", (since,)):
                out.setdefault(r[0], {"predictions": 0, "observed": 0})["predictions"] = r[1]
            for r in self._db.execute(
                    "SELECT stop_code, COUNT(*) FROM observed_departures WHERE departed_by >= ? GROUP BY 1", (since,)):
                out.setdefault(r[0], {"predictions": 0, "observed": 0})["observed"] = r[1]
        return out

    def latest_telemetry(self, device: str) -> dict | None:
        """The newest wake record of a board (expanded, from `raw`), and its newest synced one as
        "last_sync" (the LTE readings live there)."""
        with self._lock:
            row = self._db.execute("SELECT raw FROM telemetry WHERE device = ? ORDER BY t DESC LIMIT 1",
                                   (device,)).fetchone()
            sync = self._db.execute("SELECT raw FROM telemetry WHERE device = ? AND synced = 1 ORDER BY t DESC LIMIT 1",
                                    (device,)).fetchone()
        if row is None:
            return None
        out = json.loads(row["raw"])
        out["last_sync"] = json.loads(sync["raw"]) if sync else None
        return out

    def telemetry_counts_since(self, since: int) -> dict[str, dict]:
        """Per device: wake-ups recorded, syncs, failed syncs, display refreshes since `since`."""
        out: dict[str, dict] = {}
        with self._lock:
            for r in self._db.execute(
                    """SELECT device, COUNT(*) AS wakes, SUM(synced) AS syncs,
                              SUM(synced AND sync_result != 1) AS failed_syncs,
                              SUM(display_result = 1) AS refreshes, MAX(awake_ms) AS max_awake_ms
                       FROM telemetry WHERE t >= ? GROUP BY device""", (since,)):
                out[r["device"]] = {"wakes": r["wakes"], "syncs": r["syncs"] or 0, "failed_syncs": r["failed_syncs"] or 0,
                                    "refreshes": r["refreshes"] or 0, "max_awake_ms": r["max_awake_ms"]}
        return out

    def sightings_since(self, since: int) -> dict[str, dict]:
        """Per device: sightings and distinct buses since `since`, and the latest sighting."""
        out: dict[str, dict] = {}
        with self._lock:
            for r in self._db.execute(
                    """SELECT device, COUNT(*) AS n, COUNT(DISTINCT bus) AS buses FROM bus_sightings
                       WHERE t >= ? GROUP BY device""", (since,)):
                out[r["device"]] = {"sightings": r["n"], "buses": r["buses"], "last": None}
            for device in out:
                last = self._db.execute(
                    "SELECT t, bus, rssi, channel FROM bus_sightings WHERE device = ? ORDER BY t DESC, rssi DESC LIMIT 1",
                    (device,)).fetchone()
                out[device]["last"] = dict(last) if last else None
        return out

    def size_bytes(self) -> int:
        return sum(p.stat().st_size for p in self.path.parent.glob(self.path.name + "*") if p.is_file())
