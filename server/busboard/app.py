"""The server: computes each stop's departures for the boards, and logs what it needs to
improve the estimates (archived feeds, the predictions it served, observed departures).

Run with:  uv run uvicorn busboard.app:app --host 0.0.0.0 --port 8080

The boards sync here over LTE (POST /v1/boards/<device>/sync, see boards.py): their telemetry goes into
busboard.db and on to Grafana, and they get the stop's departures back.

Work, all off the request path:
  every realtime_poll_interval_s  fetch the realtime feeds, note departures seen in vehicle positions, log
                                  the positions of buses near the boards' stops (for the WiFi sightings),
                                  compute every stop's departures once into the payloads the boards get
                                  (and every log_interval_s, also log the predictions and archive the feeds)
  every static_check_interval_s   check for a new static feed
  hourly                          prune old logs, measure disk use
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import shutil
import sys
import time

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from . import dashboard
from .archive import EventLog, InputArchive
from .boards import BadSync, BoardRegistry, GrafanaForwarder, board_status_line
from .config import load_config
from .departures import Departure, board_departures, compute_departures
from .drift import DriftModel
from .observe import DepartureObserver
from .payload import build_payload
from .positions import near, parse_fixes
from .realtime import RealtimeFeed, RealtimeSnapshot
from .static_gtfs import StaticFeed, StaticIndex
from .store import Store
from .version import VERSION

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("busboard")
logging.getLogger("httpx").setLevel(logging.WARNING)  # otherwise every 30 s poll is logged

HOUSEKEEPING_INTERVAL_S = 3600
BOARD_STATUS_INTERVAL_S = 60
LOW_DISK_BYTES = 1 << 30

cfg = load_config()
static = StaticFeed(cfg.static_url, cfg.data_dir, cfg.stops)
realtime = RealtimeFeed(cfg.trip_updates_url, cfg.vehicle_positions_url, cfg.realtime_hold_missing_s)
drift = DriftModel(window_s=cfg.drift_window_s) if cfg.drift_correction else None
store = Store(cfg.data_dir / "busboard.db")
events = EventLog(cfg.data_dir)
archive = InputArchive(cfg.data_dir)
GRAFANA = cfg.grafana_enabled and bool(cfg.grafana_url)
grafana = GrafanaForwarder(cfg.grafana_url, cfg.grafana_user, cfg.grafana_token, cfg.grafana_timeout_s,
                           on_error=lambda err: events.write("grafana_error" if err else "grafana_recovered", error=err)
                           ) if GRAFANA else None
boards = BoardRegistry(cfg, store, events, grafana)
observer: DepartureObserver | None = None
started_at = time.time()

_static_name: str | None = None  # archived file name of the static version behind the current index
# Trips in the previous static version that the current one dropped (e.g. a holiday's service the
# morning after). Their buses can linger in the realtime feed as ghosts; that's not a trip_id change.
_retired_trips: frozenset[str] = frozenset()
_last_rt_error: str | None = None
_overdue: dict[str, bool] = {}  # per board, as last pushed (for the board_quiet / board_back events)
_match_dip_logged = False
_last_logged: int | None = None  # when predictions were last logged and the feeds archived
_payloads: dict[str, dict] = {}  # stop code -> the payload last computed
cycle_status: dict = {"at": None, "took_ms": None, "error": None, "logged_rows": None}
_last_position_error: str | None = None


def _index() -> StaticIndex:
    if static.index is None:
        raise HTTPException(503, "static schedule not loaded yet")
    return static.index


def _check_stop(code: str) -> str:
    if code not in cfg.stops:
        raise HTTPException(404, f"stop {code} is not configured")
    if _index().stop_id_for(code) is None:
        raise HTTPException(404, f"stop {code} is not in GP Metro's current GTFS feed")
    return code


def _active_stops() -> list[str]:
    idx = static.index
    return [c for c in cfg.stops if idx and idx.stop_id_for(c)]


def realtime_is_live(now: float | None = None) -> bool:
    fetched = realtime.snapshot.trip_updates_fetched_at
    return bool(fetched) and (now or time.time()) - fetched <= cfg.realtime_max_age_s


def _display_realtime() -> RealtimeSnapshot:
    """The realtime data to build departures from: none at all once the TripUpdate feed has been
    failing for realtime_max_age_s, so old predictions aren't served as if they were current."""
    return realtime.snapshot if realtime_is_live() else RealtimeSnapshot()


def _stop_name(idx: StaticIndex, code: str) -> str:
    stop_id = idx.stop_id_for(code)
    return idx.stop_display_name(stop_id) if stop_id else code


def _compute(idx: StaticIndex, rt: RealtimeSnapshot, code: str, now: int, learn: bool = False) -> list[Departure]:
    """A stop's departures, drift-corrected. learn: also hand the raw estimates to the drift model."""
    deps = compute_departures(
        idx, rt, code, now,
        window_ahead_s=cfg.window_ahead_s, past_grace_s=cfg.past_grace_s,
        stale_vehicle_s=cfg.stale_vehicle_s, block_layover_s=cfg.block_layover_s,
    )
    if drift is None:
        return deps
    if learn:
        drift.record(idx, deps, now)
    return drift.correct(idx, [dataclasses.replace(d) for d in deps], now)


def _payload(code: str, now: int, deps: list[Departure] | None = None) -> dict:
    idx = _index()
    if deps is None:
        deps = _compute(idx, _display_realtime(), code, now)
    return build_payload(code, _stop_name(idx, code), board_departures(deps, cfg.payload_rows), now, idx.tz,
                         live=realtime_is_live(now))


def _board_payload(code: str, now: int) -> dict | None:
    """The payload a board gets: the one last computed for its stop, or computed now (e.g. just
    after startup). None when the stop isn't one we can serve."""
    if code in _payloads:
        return _payloads[code]
    if code not in cfg.stops or static.index is None or static.index.stop_id_for(code) is None:
        return None
    try:
        return _payload(code, now)
    except Exception:
        log.exception("payload for board stop %s failed", code)
        return None


def trip_match_rate() -> tuple[int, int]:
    """(realtime trips found in the static feed, realtime trips). A drop means the feeds disagree,
    e.g. trip_ids changed in a new nightly build we haven't downloaded yet."""
    if static.index is None:
        return 0, 0
    trips = [t for t in realtime.snapshot.trips if t not in _retired_trips]
    return sum(1 for t in trips if t in static.index.trips), len(trips)


# ---- background work -------------------------------------------------------

async def _every(interval_s: float, fn, name: str, first_delay_s: float = 0):
    """Run fn in a thread on a fixed cadence (a slow run doesn't push the schedule back, an overrun
    starts the next one straight away)."""
    await asyncio.sleep(first_delay_s)
    next_at = time.monotonic()
    while True:
        try:
            await asyncio.to_thread(fn)
        except Exception:
            log.exception("%s failed", name)
        next_at += interval_s
        delay = next_at - time.monotonic()
        if delay < 0:
            next_at, delay = time.monotonic(), 0
        await asyncio.sleep(delay)


def _on_static_index(previous: StaticIndex | None, reason: str):
    """Archive the static version behind the current index and log what changed."""
    global _static_name, _retired_trips
    idx = static.index
    if idx is None:
        return
    try:
        _static_name = archive.save_static(static.zip_path, idx.version, static.fetched_at, cfg.static_versions_kept)
    except OSError:
        log.exception("could not archive static feed")
    fields = {
        "reason": reason, "version": idx.version, "archived_as": _static_name, "trips": len(idx.trips),
        "service_dates": [idx.first_date, idx.last_date], "missing_stops": idx.missing_stop_codes,
        "visits": {c: len(idx.visits.get(idx.stop_id_for(c) or "", ())) for c in cfg.stops},
    }
    if previous is not None and previous is not idx:
        old, new = set(previous.trips), set(idx.trips)
        _retired_trips = frozenset(old - new)
        # Whether trip_ids survive the nightly rebuild (an open question about this feed)
        fields.update(previous_version=previous.version, trips_kept=len(old & new),
                      trips_added=len(new - old), trips_removed=len(old - new))
    events.write("static_index", **fields)


def _static_tick():
    previous = static.index
    if static.refresh():
        _on_static_index(previous, "refresh")
    elif static.last_error:
        events.write("static_error", error=static.last_error)


def _refresh_realtime():
    global _last_rt_error, _match_dip_logged
    realtime.refresh()
    if realtime.last_error != _last_rt_error:  # log changes, not every failed poll
        events.write("realtime_error" if realtime.last_error else "realtime_recovered", error=realtime.last_error)
        _last_rt_error = realtime.last_error
    matched, total = trip_match_rate()
    dipped = total >= 20 and matched / total < 0.9
    if dipped and not _match_dip_logged:
        unmatched = [t for t in realtime.snapshot.trips
                     if static.index and t not in static.index.trips and t not in _retired_trips]
        events.write("trip_match_dip", matched=matched, total=total, static_version=static.index.version,
                     unmatched_sample=unmatched[:20])
    _match_dip_logged = dipped
    if dipped and time.time() - static.last_check > 600:
        log.warning("only %d/%d realtime trips are in the static feed; re-downloading it", matched, total)
        previous = static.index
        if static.refresh(force=True):
            _on_static_index(previous, "trip_match_dip")


def _observe_departures(idx: StaticIndex, now: int):
    """Record when buses actually left the watched stops (ground truth for accuracy and drift)."""
    global observer
    stop_codes = {idx.stop_id_for(c): c for c in _active_stops()}
    if observer is None or observer.stop_ids != set(stop_codes):
        observer = DepartureObserver(set(stop_codes))
    seen = observer.update(idx, realtime.snapshot.vehicles_by_trip)
    if drift:
        for o in seen:
            drift.resolve(o)
        drift.prune(now)
    if seen:
        routes = {o.trip_id: idx.routes[idx.trips[o.trip_id].route_id].short_name
                  for o in seen if o.trip_id in idx.trips and idx.trips[o.trip_id].route_id in idx.routes}
        store.record_departures(seen, stop_codes, routes)
    observer.forget_older_than(now - 2 * 3600)


def _log_positions(idx: StaticIndex):
    """Store the fixes of buses near the boards' stops, to compare with the boards' WiFi sightings."""
    global _last_position_error
    error = None
    try:
        centers = [idx.stop_coords[sid] for sid in {idx.stop_id_for(b.stop) for b in cfg.boards.values() if b.stop}
                   if sid in idx.stop_coords]
        if centers and cfg.position_log_radius_m > 0:
            store.record_positions(near(parse_fixes(realtime.snapshot.vehicle_positions_raw), centers,
                                        cfg.position_log_radius_m))
    except Exception as e:  # a bad feed or a full disk mustn't cost the boards their departures
        error = f"{type(e).__name__}: {e}"
        if error != _last_position_error:
            log.exception("could not log vehicle positions")
    if error != _last_position_error:
        events.write("position_log_error" if error else "position_log_recovered", error=error)
        _last_position_error = error


def _archive_feeds(idx: StaticIndex, now: int):
    snap = realtime.snapshot
    meta = {
        "ts": now, "static": _static_name, "static_version": idx.version, "stops": _active_stops(),
        "trip_updates_fetched_at": snap.trip_updates_fetched_at,
        "trip_updates_header_ts": snap.trip_updates_header_ts,
        "vehicle_positions_fetched_at": snap.vehicle_positions_fetched_at,
        "vehicle_positions_header_ts": snap.vehicle_positions_header_ts,
    }
    try:
        archive.save_snapshot(now, meta, {"TripUpdate.pb": snap.trip_updates_raw,
                                          "VehiclePosition.pb": snap.vehicle_positions_raw})
    except OSError:
        log.exception("could not archive the realtime feeds")


def _cycle():
    """Fetch realtime data, then compute and (every log_interval_s) log every stop's departures."""
    global _payloads, _last_logged
    start = time.monotonic()
    error = None
    try:
        _refresh_realtime()
        idx = static.index
        if idx is None:
            error = "static schedule not loaded"
            return
        now = int(time.time())
        _observe_departures(idx, now)
        _log_positions(idx)
        log_due = _last_logged is None or now - _last_logged >= cfg.log_interval_s - cfg.realtime_poll_interval_s / 2
        rt = _display_realtime()
        live = realtime_is_live(now)
        payloads, logged = {}, 0
        for code in _active_stops():
            try:
                deps = _compute(idx, rt, code, now, learn=log_due)
                shown = board_departures(deps, cfg.payload_rows)
                payloads[code] = build_payload(code, _stop_name(idx, code), shown, now, idx.tz, live=live)
                if log_due:
                    logged += store.record_predictions(
                        code, now,
                        [d for d in deps if not d.ends_here and not d.canceled and now <= d.est <= now + cfg.log_ahead_s],
                        {(d.trip_id, d.stop_sequence) for d in shown})
            except Exception:
                # One stop's odd data mustn't cost every other stop its update
                log.exception("departures failed for stop %s", code)
        _payloads = payloads
        if log_due:
            _archive_feeds(idx, now)
            _last_logged = now
            cycle_status["logged_rows"] = logged
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        raise
    finally:
        cycle_status.update(at=time.time(), took_ms=int((time.monotonic() - start) * 1000), error=error)


def _housekeeping():
    store.prune(cfg.retention_days)
    archive.prune(cfg.archive_days)
    events.prune(max(cfg.retention_days, cfg.archive_days))
    archive.measure()
    dashboard.invalidate()


@contextlib.asynccontextmanager
async def lifespan(_app: FastAPI):
    log.info("busboard %s", VERSION)
    events.write("startup", version=VERSION, stops=cfg.stops)
    if await asyncio.to_thread(static.load_cached):
        _on_static_index(None, "startup_cache")
    await asyncio.to_thread(_static_tick)
    if drift and static.index is not None:
        # Pick up where the last run left off instead of re-learning for hours after each restart
        rows = await asyncio.to_thread(store.drift_training, int(time.time()) - cfg.drift_window_s)
        log.info("drift model warm start: %d samples", drift.warm_start(static.index, rows))
    tasks = [
        asyncio.create_task(_every(cfg.realtime_poll_interval_s, _cycle, "realtime cycle")),
        asyncio.create_task(_every(cfg.static_check_interval_s, _static_tick, "static refresh",
                                   first_delay_s=cfg.static_check_interval_s)),
        asyncio.create_task(_every(HOUSEKEEPING_INTERVAL_S, _housekeeping, "housekeeping", first_delay_s=60)),
        asyncio.create_task(_every(BOARD_STATUS_INTERVAL_S, _board_status, "board status")),
    ]
    yield
    for t in tasks:
        t.cancel()


# No /docs, /redoc or /openapi.json: the server is on the open internet, and they'd list every endpoint
app = FastAPI(title="busboard", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


# ---- status ----------------------------------------------------------------

def problems(now: float | None = None) -> list[str]:
    """What's wrong right now, worst first (empty: all good)."""
    now = now or time.time()
    out = []
    idx = static.index
    if idx is None:
        out.append("The static schedule isn't loaded, so the boards get no departures.")
    fetched = realtime.snapshot.trip_updates_fetched_at
    if not realtime_is_live(now):
        out.append("GP Metro's TripUpdate feed hasn't been fetched for "
                   f"{'ever' if not fetched else f'{int(now - fetched) // 60} min'}: the boards show the schedule only.")
    elif realtime.last_error:
        out.append(f"The last realtime fetch failed: {realtime.last_error}")
    if cycle_status["at"] and now - cycle_status["at"] > 3 * cfg.realtime_poll_interval_s + 60:
        out.append(f"The update cycle hasn't run for {int(now - cycle_status['at'])} s.")
    out += board_problems(now)
    matched, total = trip_match_rate()
    if total >= 20 and matched / total < 0.9:
        out.append(f"Only {matched}/{total} realtime trips are in the static feed.")
    if idx is not None and idx.missing_stop_codes:
        out.append(f"Stops not in the current static feed: {', '.join(idx.missing_stop_codes)}.")
    if static.last_error:
        out.append(f"The last static feed check failed: {static.last_error}")
    free = shutil.disk_usage(cfg.data_dir).free if cfg.data_dir.exists() else None
    if free is not None and free < LOW_DISK_BYTES:
        out.append(f"Only {free / 1e9:.1f} GB of disk left.")
    return out


def board_sync_limit_s(b) -> int:
    """How long a board can go without syncing before it's a problem: three of the intervals it was
    last given (the idle one included), so a failed sync or two isn't."""
    return 3 * max(cfg.boards_default_sync_interval_s, (b.last_ctl or {}).get("sync_in", 0)) + 120


def in_service_hours(now: float) -> bool:
    """Whether the boards are awake (they sleep overnight), in the feed's timezone: the server's own
    clock is UTC on the VPS."""
    return dashboard.in_service_hours(now, static.index.tz if static.index else None)


def board_silence_s(b, now: float) -> float:
    """How long a board has been quiet when it should have been syncing: the service hours since its
    last sync (or the server's start, if it hasn't synced since). The nights don't count, so it doesn't
    grow while the boards sleep, and one that was quiet when service ended stays quiet until it syncs."""
    since = b.last_sync_at if b.last_sync_at is not None else started_at
    return dashboard.service_seconds(since, now, static.index.tz if static.index else None)


def board_overdue(b, now: float) -> bool:
    """Quiet for longer than it should be (never, for a board with alert = false)."""
    return b.cfg.alert and board_silence_s(b, now) > board_sync_limit_s(b)


def _board_status():
    """Every minute: a board_status point per board to Grafana, whose alert emails when `overdue` goes
    to 1 and again when it's back to 0 (boards with alert = false always push 0), and a board_quiet /
    board_back event when that changes. A board quiet at 23:00 stays overdue overnight: only a sync
    clears it, so the night doesn't send a false "resolved"."""
    now = time.time()
    in_service = in_service_hours(now)
    lines = []
    for name, b in boards.boards.items():
        overdue = board_overdue(b, now)
        was = _overdue.get(name, False)
        if overdue and not was:
            events.write("board_quiet", device=name, silent_s=round(board_silence_s(b, now)),
                         last_sync_age_s=round(now - b.last_sync_at) if b.last_sync_at else None)
        elif was and not overdue:
            events.write("board_back", device=name, in_service=in_service,
                         last_sync_age_s=round(now - b.last_sync_at) if b.last_sync_at else None)
        _overdue[name] = overdue
        lines.append(board_status_line(name, now, in_service, overdue,
                                       now - b.last_sync_at if b.last_sync_at else None))
    if GRAFANA:
        grafana.push(lines)


def board_problems(now: float) -> list[str]:
    out = []
    if GRAFANA and grafana.last_error:
        out.append(f"Telemetry isn't reaching Grafana: {grafana.last_error}")
    for name, b in boards.boards.items():
        if not b.cfg.stop:
            out.append(f"Board {name} has no `stop` in config, so it gets no departures.")
        elif b.cfg.stop not in cfg.stops:
            out.append(f"Board {name} is configured for stop {b.cfg.stop}, which isn't in `stops`.")
        if not board_overdue(b, now):
            continue
        if b.last_sync_at is None:
            out.append(f"Board {name} hasn't synced since the server started.")
        else:
            out.append(f"Board {name} hasn't synced for {int(now - b.last_sync_at) // 60} min.")
    out += boards.ota_problems(int(now))
    return out


@app.get("/", response_class=HTMLResponse)
def status_page():
    return dashboard.render(sys.modules[__name__])


# ---- boards ----------------------------------------------------------------

@app.post("/v1/boards/{device}/sync")
async def board_sync(device: str, request: Request):
    """A board's LTE sync: its wake-up records in, the stop's departures and control fields out."""
    board = boards.get(device)
    if board is None:
        raise HTTPException(404, "unknown board")
    if not board.check_token(request.headers.get("X-Board-Token")):
        raise HTTPException(401, "bad token")
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "body is not JSON")
    if not isinstance(body, dict) or body.get("device") not in (None, device):
        raise HTTPException(400, "device mismatch")
    now = int(time.time())
    try:
        rows = await asyncio.to_thread(boards.ingest, device, body, now)
    except BadSync as e:
        raise HTTPException(400, str(e))
    board.last_request_bytes = int(request.headers.get("content-length") or 0)
    # The stop is set here, in config, not on the board
    stop = board.cfg.stop
    payload = _board_payload(stop, now)
    if payload is None:
        # Still answer: the telemetry is in, and the board keeps whatever departures it had
        payload = {"v": 1, "now": now, "tz": 0, "live": False, "stop": stop, "name": "", "deps": [], "alerts": []}
    ctl = boards.control(device, payload, now)
    log.info("board %s synced: %d wake records, fw %s, next in %d s", device, len(rows), board.fw, ctl["sync_in"])
    # The cached payload's "now" is when it was computed (up to a poll interval ago); the board sets its
    # clock from this field, so it gets the time of the request
    return JSONResponse({**payload, "now": now, "ctl": ctl})


@app.get("/v1/boards/{device}/firmware/{ver}.bin")
def board_firmware(device: str, ver: str, request: Request):
    """A firmware image for an OTA update (docs/ota.md). Token-checked: the image holds the board's credentials."""
    board = boards.get(device)
    if board is None:
        raise HTTPException(404, "unknown board")
    if not board.check_token(request.headers.get("X-Board-Token")):
        raise HTTPException(401, "bad token")
    path = boards.firmware_path(device, ver)
    if path is None:
        raise HTTPException(404, "no such firmware")
    events.write("ota_download", device=device, ver=ver, client=request.client.host if request.client else None)
    log.info("board %s is downloading firmware %s", device, ver)
    return FileResponse(path, media_type="application/octet-stream")


@app.get("/v1/boards/{device}/payload")
def board_payload(device: str):
    """What the board would get back right now (without a token: departures are public anyway).
    Only a preview: it doesn't change what the server remembers telling the board (last_ctl)."""
    board = boards.get(device)
    if board is None:
        raise HTTPException(404, "unknown board")
    now = int(time.time())
    payload = _board_payload(board.cfg.stop, now)
    if payload is None:
        raise HTTPException(404, f"stop {board.cfg.stop} isn't being served")
    return {**payload, "ctl": {"sync_in": boards.sync_interval(payload, now), "ota": None}}


@app.get("/stops/{code}/departures")
def departures_json(code: str, debug: bool = False):
    """The payload as last computed (or computed now if there isn't one yet); debug: every field, now."""
    code = _check_stop(code)
    now = int(time.time())
    if debug:
        deps = _compute(_index(), _display_realtime(), code, now)
        return {"now": now, "live": realtime_is_live(now), "departures": [d.to_dict() for d in deps]}
    return _payloads.get(code) or _payload(code, now)


@app.get("/health")
def health():
    now = time.time()
    snap = realtime.snapshot
    idx = static.index
    matched, total = trip_match_rate()
    ok = idx is not None and snap.trip_updates_fetched_at and now - snap.trip_updates_fetched_at < 300
    body = {
        "ok": bool(ok),
        "version": VERSION,
        "problems": problems(now),
        "uptime_s": round(now - started_at),
        "cycle": {
            "age_s": round(now - cycle_status["at"]) if cycle_status["at"] else None,
            "took_ms": cycle_status["took_ms"], "error": cycle_status["error"],
        },
        "static": {
            "loaded": idx is not None,
            "version": idx.version if idx else None,
            "service_dates": [idx.first_date, idx.last_date] if idx else None,
            "trips": len(idx.trips) if idx else 0,
            "missing_stops": idx.missing_stop_codes if idx else None,
            "last_check_age_s": round(now - static.last_check) if static.last_check else None,
            "error": static.last_error,
        },
        "realtime": {
            "trip_updates_age_s": round(now - snap.trip_updates_fetched_at) if snap.trip_updates_fetched_at else None,
            "trip_updates_feed_lag_s": round(now - snap.trip_updates_header_ts) if snap.trip_updates_header_ts else None,
            "vehicle_positions_age_s": round(now - snap.vehicle_positions_fetched_at) if snap.vehicle_positions_fetched_at else None,
            "trips": total,
            "trips_in_static": matched,
            "vehicles": len(snap.vehicles_by_trip),
            "error": realtime.last_error,
        },
        "logging": {
            "last_logged_age_s": round(now - _last_logged) if _last_logged else None,
            "last_logged_rows": cycle_status["logged_rows"],
            "archive_bytes": archive.size_bytes,
            "db_bytes": store.size_bytes(),
            "disk_free_bytes": shutil.disk_usage(cfg.data_dir).free if cfg.data_dir.exists() else None,
        },
        "drift": _drift_status(now) if drift and idx else "disabled",
        "boards": boards.status(now),
        "grafana": grafana.status() if GRAFANA else "disabled",
    }
    return JSONResponse(body, status_code=200 if ok else 503)


def _drift_status(now: float) -> dict:
    st = drift.status(static.index, int(now))
    biggest = sorted(st.items(), key=lambda kv: -abs(kv[1]["offset_s"]))[:8]
    return {"keys": len(st), "largest_offset_s": {k: v["offset_s"] for k, v in biggest}}
