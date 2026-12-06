"""Bus visits to a board's stop, from every source there is, for the WiFi sighting analyzer (sightings_gui.py).

For each scheduled visit of a trip to the board's stop ("pass") in a date range:
  board     what the board showed: at each successful sync, the stop's shown prediction from the server's
            prediction log (logged every log_interval_s, so up to 2 min older than the payload really served)
  server    every logged prediction for the trip (shown on the board or not)
  metro     GP Metro's own TripUpdate time for the stop (arrival, else departure), from the archived feeds
            (every log_interval_s)
  observed  observed_departures: when the stop status in VehiclePosition moved past the stop (30 s polls)
  gps       arrival / closest approach / departure from lat/lon: busboard.db vehicle_positions (30 s, near the
            boards' stops, since that log was deployed) plus the archived feeds (2 min), see gps_visit()
  wifi      the board's sightings of the bus's "Metro <bus>" WiFi, grouped into visits (wake-ups ~90 s apart)

Nothing here writes to busboard.db. Archive extracts are cached per stop and archive day in
<data dir>/analysis-cache/.
"""

from __future__ import annotations

import bisect
import datetime as dt
import gzip
import json
import math
import re
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from google.transit import gtfs_realtime_pb2 as rt

from .archive import InputArchive
from .positions import haversine_m, parse_fixes
from .static_gtfs import StaticIndex, build_index

TZ = ZoneInfo("America/New_York")
ARCHIVE_RADIUS_M = 2500    # fixes kept from the archive around the stop
CACHE_VERSION = 1
QUERY_MARGIN_S = 3600      # predictions made up to this long before the range still count
WIFI_GAP_S = 360           # sightings of one bus further apart than this are separate visits
WIFI_MATCH_S = 20 * 60     # a WiFi visit belongs to the bus's pass nearest in time, within this
TRACK_WINDOW_S = 30 * 60   # GPS fixes this far around a pass's expected time
MAX_SEGMENT_S = 600        # don't interpolate across a gap in a bus's reports longer than this
MAX_PASS_M = 250           # a bus that never came within the radius still "passed" if it got this close
LEAD_BUCKETS_MIN = [(0, 2), (2, 5), (5, 10), (10, 20), (20, 40), (40, 60)]

SOURCES = {"board": "Board", "metro": "GP Metro", "server": "Server", "sched": "Schedule"}
REFERENCES = {
    "gps_arrival": "GPS arrival", "gps_closest": "GPS closest", "gps_departure": "GPS departure",
    "observed": "Observed departure", "wifi_first": "WiFi first", "wifi_peak": "WiFi strongest",
    "wifi_last": "WiFi last",
}


# ---------------------------------------------------------------- GPS geometry

@dataclass(frozen=True)
class FixRow:
    ts: int
    lat: float
    lon: float
    speed: float | None
    trip_id: str | None
    stop_id: str | None
    status: int | None
    source: str  # "log" (vehicle_positions, 30 s) or "archive" (2 min)


@dataclass
class GpsVisit:
    arrival: float | None
    departure: float | None
    closest: float | None
    closest_m: float | None
    method: str        # "radius": crossed the radius; "closest": only got within MAX_PASS_M; "none"
    resolution: str    # "30 s" when the 30 s log covers the visit, else "2 min"
    at_first_fix: bool = False  # already inside the radius at the first fix: the arrival is only a bound


def local_xy(lat: float, lon: float, lat0: float, lon0: float) -> tuple[float, float]:
    """Metres east/north of (lat0, lon0); flat-earth is fine over a few km."""
    k = math.pi / 180 * 6_371_000
    return (lon - lon0) * k * math.cos(math.radians(lat0)), (lat - lat0) * k


def _circle_overlap(ax, ay, bx, by, r) -> tuple[float, float] | None:
    """The fractions [u1, u2] of segment A->B inside the circle of radius r at the origin."""
    dx, dy = bx - ax, by - ay
    a = dx * dx + dy * dy
    c = ax * ax + ay * ay - r * r
    if a == 0:
        return (0.0, 1.0) if c <= 0 else None
    b = 2 * (ax * dx + ay * dy)
    disc = b * b - 4 * a * c
    if disc < 0:
        return None
    s = math.sqrt(disc)
    lo, hi = max((-b - s) / (2 * a), 0.0), min((-b + s) / (2 * a), 1.0)
    return (lo, hi) if lo <= hi else None


def gps_visit(points: list[tuple[float, float, float]], radius_m: float, anchor: float | None = None,
              max_pass_m: float = MAX_PASS_M, max_segment_s: float = MAX_SEGMENT_S) -> GpsVisit:
    """When a bus was at the stop, from its fixes (t, x, y) in metres from the stop, in time order.

    Between two fixes the bus is assumed to drive straight at constant speed. The arrival is when that
    path first enters the radius and the departure when it last leaves it. A bus seen every 2 min at
    10 m/s jumps 1.2 km between fixes, so a pass that cuts a corner may never come within the radius;
    then the closest point of the path counts as both, if it's within max_pass_m. With visits of more
    than one stop in the fixes, the one nearest `anchor` wins."""
    if not points:
        return GpsVisit(None, None, None, None, "none", "")
    intervals: list[list[float]] = []
    best = (math.inf, None)  # (distance, time) of the closest approach
    for i, (t, x, y) in enumerate(points):
        d = math.hypot(x, y)
        if d < best[0]:
            best = (d, t)
        if d <= radius_m and (i == 0 or points[i - 1][0] < t - max_segment_s):
            intervals.append([t, t])  # inside, with no usable segment leading here
        if i == 0:
            continue
        ta, xa, ya = points[i - 1]
        if t - ta > max_segment_s or t == ta:
            continue
        dx, dy = x - xa, y - ya
        a = dx * dx + dy * dy
        u = 0.0 if a == 0 else min(1.0, max(0.0, -(xa * dx + ya * dy) / a))
        dc = math.hypot(xa + u * dx, ya + u * dy)
        if dc < best[0]:
            best = (dc, ta + u * (t - ta))
        ov = _circle_overlap(xa, ya, x, y, radius_m)
        if ov:
            intervals.append([ta + ov[0] * (t - ta), ta + ov[1] * (t - ta)])
    closest_m, closest = best
    if intervals:
        intervals.sort()
        merged = [intervals[0]]
        for lo, hi in intervals[1:]:
            if lo - merged[-1][1] <= 180:
                merged[-1][1] = max(merged[-1][1], hi)
            else:
                merged.append([lo, hi])
        def off_anchor(iv):
            if anchor is None or iv[0] <= anchor <= iv[1]:
                return 0
            return min(abs(anchor - iv[0]), abs(anchor - iv[1]))
        lo, hi = min(merged, key=off_anchor)
        return GpsVisit(lo, hi, closest, closest_m, "radius", "", at_first_fix=lo == points[0][0])
    if closest is not None and closest_m <= max_pass_m:
        return GpsVisit(closest, closest, closest, closest_m, "closest", "")
    return GpsVisit(None, None, closest, None if closest is None else closest_m, "none", "")


def distance_at(fixes: list[FixRow], t: float, lat0: float, lon0: float, max_gap_s: float = 300) -> float | None:
    """The bus's distance from (lat0, lon0) at time t, interpolated between its fixes."""
    ts = [f.ts for f in fixes]
    i = bisect.bisect_left(ts, t)
    if i < len(fixes) and fixes[i].ts == t:
        return haversine_m(fixes[i].lat, fixes[i].lon, lat0, lon0)
    if i == 0 or i == len(fixes):
        near = fixes[0] if i == 0 else fixes[-1]
        return haversine_m(near.lat, near.lon, lat0, lon0) if abs(near.ts - t) <= max_gap_s / 2 else None
    a, b = fixes[i - 1], fixes[i]
    if b.ts - a.ts > max_gap_s:
        return None
    u = (t - a.ts) / (b.ts - a.ts)
    return haversine_m(a.lat + u * (b.lat - a.lat), a.lon + u * (b.lon - a.lon), lat0, lon0)


# ---------------------------------------------------------------- WiFi

@dataclass
class WifiVisit:
    bus: str
    sightings: list[tuple[int, int, int]]  # (t, rssi, channel), time order
    scan_before: float | None = None  # the board's last scan before the first sighting (bus not seen)
    scan_after: float | None = None   # its first scan after the last sighting (bus not seen)
    distance_first_m: float | None = None  # how far the bus was (GPS) at the first sighting

    @property
    def first(self) -> int:
        return self.sightings[0][0]

    @property
    def last(self) -> int:
        return self.sightings[-1][0]

    @property
    def peak(self) -> tuple[int, int]:
        """(t, rssi) of the strongest sighting."""
        t, rssi, _ = max(self.sightings, key=lambda s: (s[1], -s[0]))
        return t, rssi

    @property
    def n(self) -> int:
        return len(self.sightings)


def group_sightings(rows: list[tuple[str, int, int, int]], gap_s: int = WIFI_GAP_S) -> list[WifiVisit]:
    """rows: (bus, t, rssi, channel). One visit per bus per run of sightings no more than gap_s apart."""
    by_bus: dict[str, list] = defaultdict(list)
    for bus, t, rssi, ch in rows:
        by_bus[bus].append((t, rssi, ch))
    out = []
    for bus, ss in by_bus.items():
        ss.sort()
        cur = [ss[0]]
        for s in ss[1:]:
            if s[0] - cur[-1][0] > gap_s:
                out.append(WifiVisit(bus, cur))
                cur = []
            cur.append(s)
        out.append(WifiVisit(bus, cur))
    return sorted(out, key=lambda v: v.first)


def bracket_scans(visit: WifiVisit, scans: list[float]) -> None:
    """Set the board's scans just before and after the visit (when the bus wasn't seen)."""
    i = bisect.bisect_left(scans, visit.first - 1)
    visit.scan_before = scans[i - 1] if i > 0 else None
    j = bisect.bisect_right(scans, visit.last + 1)
    visit.scan_after = scans[j] if j < len(scans) else None


# ---------------------------------------------------------------- passes

Trace = list[tuple[float, float]]  # (when the prediction was made, predicted time)


@dataclass
class Pass:
    stop_code: str
    service_date: str
    trip_id: str
    stop_sequence: int
    route: str
    headsign: str
    sched: int
    vehicle_id: str | None = None
    board: Trace = field(default_factory=list)
    server: Trace = field(default_factory=list)
    metro: Trace = field(default_factory=list)
    observed: tuple[int | None, int] | None = None  # (departed_after, departed_by)
    gps: GpsVisit | None = None
    track: list[tuple[float, float, float | None, str, bool]] = field(default_factory=list)  # (t, m, speed, src, this trip)
    wifi: list[WifiVisit] = field(default_factory=list)

    @property
    def key(self) -> tuple[str, str, str, int]:
        return self.stop_code, self.service_date, self.trip_id, self.stop_sequence

    @property
    def observed_mid(self) -> float | None:
        if not self.observed:
            return None
        after, by = self.observed
        return by if after is None else (after + by) / 2

    def ref(self, name: str) -> float | None:
        """The time of a reference event (REFERENCES)."""
        g, w = self.gps, self.wifi[0] if self.wifi else None
        return {
            "gps_arrival": g and g.arrival, "gps_closest": g and g.closest, "gps_departure": g and g.departure,
            "observed": self.observed_mid, "wifi_first": w and w.first, "wifi_peak": w and w.peak[0],
            "wifi_last": w and w.last, "sched": self.sched,
        }.get(name)

    def trace(self, source: str) -> Trace:
        if source == "sched":
            return []
        return getattr(self, source)

    def shown_at(self, source: str, t: float) -> float | None:
        """The source's prediction in effect at time t (the latest made at or before t)."""
        if source == "sched":
            return self.sched
        tr = self.trace(source)
        i = bisect.bisect_right([p[0] for p in tr], t)
        return tr[i - 1][1] if i else None

    @property
    def anchor(self) -> float:
        """Best guess of when the bus was at the stop, before the GPS is worked out."""
        return self.observed_mid or (self.metro[-1][1] if self.metro else None) or self.sched


@dataclass(frozen=True)
class StopInfo:
    code: str
    stop_id: str
    name: str
    latlon: tuple[float, float] | None


@dataclass
class Analysis:
    device: str
    stop_code: str  # the board's stop
    stops: dict[str, StopInfo]  # the board's stop first, then the extra stops
    start: int
    end: int
    radius_m: float
    passes: list[Pass]
    unmatched_wifi: list[tuple[WifiVisit, dict]]  # with the bus's trip/route/distance when known
    scans: list[float]
    syncs: list[int]
    notes: list[str]


def errors(passes: list[Pass], source: str, ref: str) -> list[tuple[float, float, Pass]]:
    """(lead s, error s, pass) for each prediction the source made before the reference event.
    error = prediction - reference, like every difference in the analyzer: > 0 the source said later
    than the bus came (the bus was early on it). The schedule counts once per pass, at lead 0."""
    out = []
    for p in passes:
        r = p.ref(ref)
        if r is None:
            continue
        if source == "sched":
            out.append((0.0, p.sched - r, p))
            continue
        for t, est in p.trace(source):
            if t <= r:
                out.append((r - t, est - r, p))
    return out


def summarize(passes: list[Pass], source: str, ref: str) -> list[dict]:
    """Per lead bucket: n, median |error|, median error (bias), share more than 2 / 5 min off."""
    errs = errors(passes, source, ref)
    rows = []
    buckets = [(None, None)] if source == "sched" else LEAD_BUCKETS_MIN
    for lo, hi in buckets:
        e = [x for lead, x, _ in errs if lo is None or lo * 60 <= lead < hi * 60]
        if not e:
            rows.append({"bucket": "all" if lo is None else f"{lo}-{hi}", "n": 0})
            continue
        ae = sorted(abs(x) for x in e)
        rows.append({"bucket": "all" if lo is None else f"{lo}-{hi}", "n": len(e), "median_abs_s": median(ae),
                     "bias_s": median(sorted(e)), "over2": sum(x > 120 for x in ae) / len(e),
                     "over5": sum(x > 300 for x in ae) / len(e)})
    return rows


def median(xs: list[float]) -> float:
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


# ---------------------------------------------------------------- loading

def connect(data_dir: Path) -> sqlite3.Connection:
    db = sqlite3.connect(data_dir / "busboard.db")
    db.row_factory = sqlite3.Row
    return db


def devices(data_dir: Path) -> dict[str, str]:
    """Device -> the stop of its latest sighting (or "" if it has none)."""
    with connect(data_dir) as db:
        out = {r[0]: "" for r in db.execute("SELECT DISTINCT device FROM telemetry")}
        for r in db.execute("SELECT device, stop_code FROM bus_sightings b WHERE t = "
                            "(SELECT MAX(t) FROM bus_sightings WHERE device = b.device)"):
            out[r[0]] = r[1] or ""
    return out


def local_day_range(first: dt.date, last: dt.date) -> tuple[int, int]:
    """Epoch seconds from the start of `first` to the end of `last`, in the stop's time zone."""
    a = dt.datetime.combine(first, dt.time(), TZ)
    b = dt.datetime.combine(last + dt.timedelta(days=1), dt.time(), TZ)
    return int(a.timestamp()), int(b.timestamp())


class StaticCache:
    """Built static indexes by archived zip name (building one takes ~1 s)."""

    def __init__(self):
        self._indexes: dict[tuple[str, str], StaticIndex] = {}

    def get(self, archive: InputArchive, stop_codes: list[str], until: int) -> tuple[StaticIndex | None, str]:
        """The newest archived static version from before `until`."""
        cutoff = dt.datetime.fromtimestamp(until).strftime("%Y%m%d-%H%M%S")
        zips = sorted(archive.static_dir.glob("*.zip"))
        before = [z for z in zips if z.name[:15] <= cutoff] or zips[:1]
        if not before:
            return None, ""
        z = before[-1]
        key = (z.name, tuple(stop_codes))
        if key not in self._indexes:
            self._indexes = {k: v for k, v in self._indexes.items() if k[0] == z.name}
            self._indexes[key] = build_index(z.read_bytes(), list(stop_codes), z.name)
        return self._indexes[key], z.name


def archive_utc_offset(archive: InputArchive) -> int:
    """The archive's folders are named in the server's local time (UTC on the VPS): its offset from UTC
    in seconds, read from the first snapshot's name and timestamp."""
    for day in sorted(archive.root.glob("[0-9]" * 8)):
        for snap in sorted(p for p in day.iterdir() if p.is_dir()):
            try:
                ts = json.loads((snap / "meta.json").read_text())["ts"]
                named = dt.datetime.strptime(day.name + snap.name, "%Y%m%d%H%M%S").replace(tzinfo=dt.UTC)
            except (OSError, ValueError, KeyError):
                continue
            return round((named.timestamp() - ts) / 900) * 900
    return 0


def archive_days(start: int, end: int, offset_s: int) -> list[str]:
    """The archive folder names (YYYYMMDD) that can hold snapshots from [start, end]."""
    d = dt.datetime.fromtimestamp(start + offset_s, dt.UTC).date()
    last = dt.datetime.fromtimestamp(end + offset_s, dt.UTC).date()
    out = []
    while d <= last:
        out.append(d.strftime("%Y%m%d"))
        d += dt.timedelta(days=1)
    return out


def extract_archive_day(archive: InputArchive, day: str, stops: list[tuple[str, float, float]],
                        cache_dir: Path | None) -> dict[str, list[dict]]:
    """One archive day folder, reduced to what the analysis needs, per stop ((stop_id, lat, lon)):
    stop_id -> [{ts, fixes: [[vehicle, ts, trip, lat, lon, speed, stop_id, status]] within ARCHIVE_RADIUS_M,
                 metro: [[trip, seq, arrival, departure, vehicle]] for the stop}] per snapshot.
    Cached per stop and day; the folder is parsed once for all the stops not cached yet."""
    day_dir = archive.root / day
    if not day_dir.is_dir():
        return {sid: [] for sid, _, _ in stops}
    n = sum(1 for p in day_dir.iterdir() if p.is_dir())

    def cache_path(sid):
        return cache_dir / f"{re.sub(r'[^A-Za-z0-9_-]', '_', sid)}-{day}.json.gz" if cache_dir else None

    out: dict[str, list[dict]] = {}
    for sid, _, _ in stops:
        try:
            data = json.loads(gzip.decompress(cache_path(sid).read_bytes()))
            if data.get("version") == CACHE_VERSION and data.get("n") == n:
                out[sid] = data["snaps"]
        except (AttributeError, OSError, ValueError):
            pass
    todo = [s for s in stops if s[0] not in out]
    if not todo:
        return out
    for sid, _, _ in todo:
        out[sid] = []
    for snap in archive.snapshots(day, day):
        fixes = parse_fixes(snap.read("VehiclePosition.pb"))
        metro: dict[str, list] = defaultdict(list)
        tu = snap.read("TripUpdate.pb")
        if tu:
            wanted = {sid for sid, _, _ in todo}
            msg = rt.FeedMessage()
            msg.ParseFromString(tu)
            for e in msg.entity:
                if not e.HasField("trip_update"):
                    continue
                for stu in e.trip_update.stop_time_update:
                    if stu.stop_id in wanted:
                        metro[stu.stop_id].append([e.trip_update.trip.trip_id, stu.stop_sequence,
                                                   stu.arrival.time or None, stu.departure.time or None,
                                                   e.trip_update.vehicle.id or None])
        for sid, lat0, lon0 in todo:
            near = [[f.vehicle_id, f.ts, f.trip_id, f.lat, f.lon, f.speed, f.stop_id, f.status]
                    for f in fixes if haversine_m(f.lat, f.lon, lat0, lon0) <= ARCHIVE_RADIUS_M]
            out[sid].append({"ts": snap.ts, "fixes": near, "metro": metro.get(sid, [])})
    for sid, _, _ in todo:
        path = cache_path(sid)
        if path is None:
            continue
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(gzip.compress(json.dumps({"version": CACHE_VERSION, "n": n, "snaps": out[sid]}).encode()))
        except OSError:
            pass
    return out


def load(data_dir: Path, device: str, start: int, end: int, stop_code: str | None = None,
         extra_stops: tuple[str, ...] = (), radius_m: float = 40, statics: StaticCache | None = None,
         progress=None) -> Analysis:
    """Every pass of a bus at the device's stop (and extra_stops, e.g. the one across the street) scheduled
    in [start, end) (epoch s). WiFi sightings go to the bus's pass nearest in time at any of these stops."""
    data_dir = Path(data_dir)
    progress = progress or (lambda frac, text: None)
    notes: list[str] = []
    archive = InputArchive(data_dir)
    qs, qe = start - QUERY_MARGIN_S, end + QUERY_MARGIN_S
    db = connect(data_dir)
    try:
        if not stop_code:
            stop_code = devices(data_dir).get(device) or ""
        if not stop_code:
            raise ValueError(f"no stop known for {device}: it has no sightings; give the stop")
        codes = [stop_code] + [c for c in dict.fromkeys(extra_stops) if c and c != stop_code]

        progress(0.02, "static schedule")
        index, _ = (statics or StaticCache()).get(archive, codes, end)
        stops: dict[str, StopInfo] = {}
        for code in codes:
            sid = index.stop_id_for(code) if index else None
            if sid is None:
                notes.append(f"stop {code} not in an archived static feed: no stop position, so no GPS there")
            stops[code] = StopInfo(code, sid or f"0:{code}", index.stop_names.get(sid, code) if index and sid else code,
                                   index.stop_coords.get(sid) if index and sid else None)

        # ---- the trips and the server's predictions
        progress(0.05, "predictions")
        passes: dict[tuple, Pass] = {}
        pred_ts: list[int] = []
        shown_by_ts: dict[int, dict[tuple, int]] = defaultdict(dict)
        marks = ",".join("?" * len(codes))
        for r in db.execute(f"""SELECT ts, stop_code, service_date, trip_id, stop_sequence, route, sched, est, shown,
                                       vehicle_id FROM predictions
                                WHERE stop_code IN ({marks}) AND ts >= ? AND ts < ? ORDER BY ts""",
                            (*codes, qs, qe)):
            key = (r["stop_code"], r["service_date"], r["trip_id"], r["stop_sequence"])
            p = passes.get(key)
            if p is None:
                p = passes[key] = Pass(*key, route=r["route"] or "", headsign="", sched=r["sched"])
            p.server.append((r["ts"], r["est"]))
            if r["vehicle_id"]:
                p.vehicle_id = r["vehicle_id"]
            if r["stop_code"] == stop_code:
                if not pred_ts or pred_ts[-1] != r["ts"]:
                    pred_ts.append(r["ts"])
                if r["shown"]:
                    shown_by_ts[r["ts"]][key] = r["est"]
        for r in db.execute(f"""SELECT stop_code, service_date, trip_id, stop_sequence, route, sched, departed_after,
                                       departed_by, vehicle_id FROM observed_departures
                                WHERE stop_code IN ({marks}) AND departed_by >= ? AND departed_by < ?""",
                            (*codes, qs, qe)):
            key = (r["stop_code"], r["service_date"], r["trip_id"], r["stop_sequence"])
            p = passes.get(key)
            if p is None:
                p = passes[key] = Pass(*key, route=r["route"] or "", headsign="", sched=r["sched"])
            p.observed = (r["departed_after"], r["departed_by"])
            if r["vehicle_id"]:
                p.vehicle_id = r["vehicle_id"]
        if index:
            for p in passes.values():
                trip = index.trips.get(p.trip_id)
                if trip:
                    p.headsign = trip.headsign
                    if not p.route and trip.route_id in index.routes:
                        p.route = index.routes[trip.route_id].short_name

        # ---- what the board showed: the shown prediction logged last before each successful sync
        progress(0.1, "board syncs")
        syncs = [r[0] for r in db.execute(
            "SELECT t FROM telemetry WHERE device = ? AND sync_result = 1 AND t >= ? AND t < ? ORDER BY t",
            (device, qs, qe))]
        for s in syncs:
            i = bisect.bisect_right(pred_ts, s)
            if not i or s - pred_ts[i - 1] > 300:
                continue  # nothing logged just before: the server was down
            for key, est in shown_by_ts[pred_ts[i - 1]].items():
                passes[key].board.append((s, est))
        scans = []
        for r in db.execute("SELECT t, raw FROM telemetry WHERE device = ? AND t >= ? AND t < ? AND raw LIKE "
                            "'%bus_scan_at_ms%' ORDER BY t", (device, qs, qe)):
            at = json.loads(r["raw"]).get("bus_scan_at_ms")
            if at is not None:
                scans.append(r["t"] + at / 1000)
        scans.sort()

        # ---- GP Metro's predictions and the buses' positions
        fixes: dict[str, dict[int, FixRow]] = defaultdict(dict)
        metro_vehicle: dict[str, str] = {}
        offset = archive_utc_offset(archive)
        days = archive_days(qs, qe, offset)
        wanted_days = set(archive_days(start, min(end, int(time.time())), offset))  # worth a note when missing
        located = [s for s in stops.values() if s.latlon]
        missing = set()
        for i, day in enumerate(days):
            progress(0.15 + 0.7 * i / len(days), f"archive {day}")
            by_stop = extract_archive_day(archive, day, [(s.stop_id, *s.latlon) for s in located],
                                          data_dir / "analysis-cache") if located else {}
            for s in located:
                snaps = by_stop.get(s.stop_id, [])
                if not snaps and day in wanted_days:
                    missing.add(day)
                for snap in snaps:
                    if not qs <= snap["ts"] < qe:
                        continue
                    for vid, ts, trip, lat, lon, speed, sid, status in snap["fixes"]:
                        fixes[vid].setdefault(ts, FixRow(ts, lat, lon, speed, trip, sid, status, "archive"))
                    for trip, seq, arr, dep, vid in snap["metro"]:
                        t = arr or dep
                        if not t:
                            continue
                        for key in ((s.code, d, trip, seq) for d in _service_dates(t)):
                            if key in passes:
                                passes[key].metro.append((snap["ts"], t))
                                if vid:
                                    metro_vehicle[trip] = vid
                                break
        if missing:
            notes.append(f"no archived feeds for {', '.join(sorted(missing))} (archive days): "
                         "no GP Metro predictions or 2 min positions there")
        if located:
            progress(0.86, "30 s position log")
            if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'vehicle_positions'").fetchone():
                n = 0
                for r in db.execute("""SELECT vehicle_id, ts, trip_id, lat, lon, speed, stop_id, status
                                       FROM vehicle_positions WHERE ts >= ? AND ts < ?""", (qs, qe)):
                    fixes[r[0]][r[1]] = FixRow(r[1], r[3], r[4], r[5], r[2], r[6], r[7], "log")
                    n += 1
                if not n:
                    notes.append("no 30 s position log in this range: GPS times come from the 2 min archive")
            else:
                notes.append("this busboard.db has no vehicle_positions table yet: GPS times come from the 2 min archive")
        track_of = {v: [fs[t] for t in sorted(fs)] for v, fs in fixes.items()}

        # ---- per pass: vehicle, GPS visit
        progress(0.9, "GPS")
        trip_vehicle: dict[str, str] = {}
        for v, fs in track_of.items():
            for f in fs:
                if f.trip_id:
                    trip_vehicle.setdefault(f.trip_id, v)
        for p in passes.values():
            p.metro.sort()
            p.vehicle_id = p.vehicle_id or metro_vehicle.get(p.trip_id) or trip_vehicle.get(p.trip_id)
            latlon = stops[p.stop_code].latlon
            if latlon and p.vehicle_id in track_of:
                _gps_for_pass(p, track_of[p.vehicle_id], latlon, radius_m)

        # ---- WiFi
        progress(0.95, "WiFi sightings")
        rows = [tuple(r) for r in db.execute(
            "SELECT bus, t, rssi, channel FROM bus_sightings WHERE device = ? AND t >= ? AND t < ?",
            (device, qs, qe))]
        by_vehicle: dict[str, list[Pass]] = defaultdict(list)
        for p in passes.values():
            if p.vehicle_id:
                by_vehicle[p.vehicle_id].append(p)
        board_latlon = stops[stop_code].latlon
        unmatched = []
        for v in group_sightings(rows):
            bracket_scans(v, scans)
            fs = track_of.get(v.bus)
            if fs and board_latlon:
                v.distance_first_m = distance_at(fs, v.first, *board_latlon)
            peak = v.peak[0]
            # Prefer the board's own stop when the bus served it and the stop across the street close together
            cands = [(abs(_pass_time(p) - peak) + (0 if p.stop_code == stop_code else 60), p)
                     for p in by_vehicle.get(v.bus, ())]
            cands = [c for c in cands if c[0] <= WIFI_MATCH_S]
            if cands:
                min(cands, key=lambda c: c[0])[1].wifi.append(v)
            elif start <= v.first < end:
                unmatched.append((v, _vehicle_info(fs, v.first, index, board_latlon)))

        out = sorted((p for p in passes.values() if start <= p.sched < end),
                     key=lambda p: (p.sched, p.stop_code, p.trip_id))
        if not out:
            notes.append("no predictions or observed departures for these stops in the range")
        progress(1.0, "done")
        return Analysis(device, stop_code, stops, start, end, radius_m, out, unmatched,
                        [s for s in scans if start <= s < end], [s for s in syncs if start <= s < end], notes)
    finally:
        db.close()


def _service_dates(t: int) -> list[str]:
    """Service dates a stop time at t could belong to: that local day, or the one before (trips past midnight)."""
    d = dt.datetime.fromtimestamp(t, TZ).date()
    return [d.strftime("%Y%m%d"), (d - dt.timedelta(days=1)).strftime("%Y%m%d")]


def _pass_time(p: Pass) -> float:
    if p.gps and p.gps.closest is not None and p.gps.method != "none":
        return p.gps.closest
    return p.anchor


def _gps_for_pass(p: Pass, fs: list[FixRow], latlon: tuple[float, float], radius_m: float) -> None:
    anchor = p.anchor
    lat0, lon0 = latlon
    window = [f for f in fs if abs(f.ts - anchor) <= TRACK_WINDOW_S]
    p.track = [(f.ts, haversine_m(f.lat, f.lon, lat0, lon0), f.speed, f.source, f.trip_id == p.trip_id)
               for f in window]
    # The fixes while on this trip, plus the one before so the approach is there when the stop is the
    # trip's first (the bus gets there on its previous trip)
    idx = [i for i, f in enumerate(window) if f.trip_id == p.trip_id]
    if not idx:
        return
    use = window[max(idx[0] - 1, 0): idx[-1] + 1]
    visit = gps_visit([(f.ts, *local_xy(f.lat, f.lon, lat0, lon0)) for f in use], radius_m, anchor)
    if visit.closest is not None:
        lo = (visit.arrival if visit.arrival is not None else visit.closest) - 90
        hi = (visit.departure if visit.departure is not None else visit.closest) + 90
        near_fixes = [f for f in use if lo <= f.ts <= hi]
        visit.resolution = "30 s" if any(f.source == "log" for f in near_fixes) else "2 min"
    p.gps = visit


def _vehicle_info(fs: list[FixRow] | None, t: float, index: StaticIndex | None,
                  latlon: tuple[float, float] | None) -> dict:
    """The bus's trip and route around time t, from its nearest fix within 5 min."""
    if not fs:
        return {}
    f = min(fs, key=lambda f: abs(f.ts - t))
    if abs(f.ts - t) > 300:
        return {}
    info: dict = {"trip_id": f.trip_id, "stop_id": f.stop_id, "status": f.status}
    if index and f.stop_id:
        info["stop"] = f"{f.stop_id.split(':')[-1]} {index.stop_names.get(f.stop_id, '')}".strip()
    if latlon:
        info["distance_m"] = distance_at(fs, t, *latlon)
    if index and f.trip_id in index.trips:
        trip = index.trips[f.trip_id]
        info["headsign"] = trip.headsign
        if trip.route_id in index.routes:
            info["route"] = index.routes[trip.route_id].short_name
    return info
