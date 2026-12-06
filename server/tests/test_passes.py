import datetime as dt
import json

import pytest

from busboard import passes as P
from busboard.archive import InputArchive
from busboard.positions import Fix
from busboard.store import Store

from google.transit import gtfs_realtime_pb2 as rt

from conftest import local, make_zip
from test_positions import position_feed

STOP = (43.6563, -70.2610)  # 0:1117 in conftest's feed


def metro_feed(trip_id: str, vehicle: str, stops: list[tuple[int, str, int]]) -> bytes:
    """GP Metro's TripUpdate for one trip: stops (stop_sequence, stop_id, arrival time)."""
    msg = rt.FeedMessage()
    msg.header.gtfs_realtime_version = "2.0"
    e = msg.entity.add()
    e.id = trip_id
    e.trip_update.trip.trip_id = trip_id
    e.trip_update.vehicle.id = vehicle
    for seq, sid, t in stops:
        stu = e.trip_update.stop_time_update.add()
        stu.stop_sequence, stu.stop_id = seq, sid
        stu.arrival.time = t
        stu.departure.time = t + 20
    return msg.SerializeToString()


# ---- GPS geometry

def test_gps_visit_interpolates_entering_and_leaving_the_radius():
    # Driving east along y=0 at 10 m/s, fixes 30 s apart: x = -300, 0 (at the stop), +300
    v = P.gps_visit([(0, -300, 0), (30, 0, 0), (60, 300, 0)], radius_m=30)
    assert v.method == "radius" and not v.at_first_fix
    assert v.arrival == pytest.approx(27) and v.departure == pytest.approx(33) and v.closest == 30


def test_gps_visit_dwell_and_already_there():
    v = P.gps_visit([(0, -300, 0), (30, -10, 0), (60, 10, 0), (90, 10, 0), (120, 400, 0)], radius_m=30)
    assert v.arrival == pytest.approx(30 - 30 * 20 / 290) and v.departure == pytest.approx(90 + 30 * 20 / 390)
    v = P.gps_visit([(0, 5, 0), (30, 400, 0)], radius_m=30)
    assert v.at_first_fix and v.arrival == 0


def test_gps_visit_falls_back_to_the_closest_point_between_sparse_fixes():
    # 2 min apart, cutting the corner 100 m from the stop: never inside 30 m
    v = P.gps_visit([(0, -600, 100), (120, 600, 100)], radius_m=30)
    assert v.method == "closest" and v.closest == pytest.approx(60) and v.closest_m == pytest.approx(100)
    assert v.arrival == v.departure == v.closest
    assert P.gps_visit([(0, -600, 400), (120, 600, 400)], radius_m=30).method == "none"
    # A gap in the reports is not driven through
    assert P.gps_visit([(0, -600, 0), (900, 600, 0)], radius_m=30).method == "none"
    assert P.gps_visit([], radius_m=30).method == "none"


def test_gps_visit_picks_the_visit_nearest_the_anchor():
    pts = [(0, -300, 0), (30, 0, 0), (60, 300, 0), (600, 300, 0), (630, 0, 0), (660, -300, 0)]
    assert P.gps_visit(pts, 30, anchor=640).arrival == pytest.approx(627)
    assert P.gps_visit(pts, 30, anchor=0).arrival == pytest.approx(27)


def test_distance_at_interpolates_and_gives_up_across_gaps():
    lat0, lon0 = STOP
    fs = [P.FixRow(0, lat0 - 0.001, lon0, None, None, None, None, "log"),
          P.FixRow(60, lat0 + 0.001, lon0, None, None, None, None, "log"),
          P.FixRow(1000, lat0, lon0, None, None, None, None, "log")]
    assert P.distance_at(fs, 30, lat0, lon0) == pytest.approx(0, abs=1)
    assert P.distance_at(fs, 15, lat0, lon0) == pytest.approx(55.6, abs=1)
    assert P.distance_at(fs, 500, lat0, lon0) is None
    assert P.distance_at(fs, -1000, lat0, lon0) is None


# ---- WiFi

def test_group_sightings_splits_on_gaps_and_brackets_scans():
    rows = [("1404", 100, -80, 6), ("1404", 190, -60, 6), ("2027", 150, -70, 1), ("1404", 1000, -75, 1)]
    vs = P.group_sightings(rows)
    assert [(v.bus, v.first, v.last, v.n) for v in vs] == [("1404", 100, 190, 2), ("2027", 150, 150, 1),
                                                          ("1404", 1000, 1000, 1)]
    assert vs[0].peak == (190, -60)
    P.bracket_scans(vs[0], [10.0, 100.0, 190.0, 280.0])
    assert (vs[0].scan_before, vs[0].scan_after) == (10.0, 280.0)
    P.bracket_scans(vs[2], [10.0, 1000.0])
    assert (vs[2].scan_before, vs[2].scan_after) == (10.0, None)


# ---- errors

def test_errors_and_summary():
    p = P.Pass("1117", "20261106", "T", 2, "4", "", sched=1000, board=[(0, 1100), (500, 1180)],
               metro=[(400, 1150)], observed=(1190, 1210))
    assert p.ref("observed") == 1200 and p.ref("gps_arrival") is None
    assert p.shown_at("board", 499) == 1100 and p.shown_at("board", 600) == 1180 and p.shown_at("metro", 100) is None
    assert P.errors([p], "board", "observed") == [(1200, -100, p), (700, -20, p)]
    assert P.errors([p], "sched", "observed") == [(0, -200, p)]
    assert P.errors([p], "board", "wifi_first") == []
    rows = {r["bucket"]: r for r in P.summarize([p], "board", "observed")}
    assert rows["10-20"]["n"] == 1 and rows["10-20"]["median_abs_s"] == 20 and rows["10-20"]["over2"] == 0
    assert rows["20-40"]["bias_s"] == -100 and rows["0-2"]["n"] == 0


# ---- loading everything

def make_data_dir(tmp_path) -> tuple[int, int]:
    """A data dir with every source for one pass: T_STOP serves 1117 (seq 2) at 18:05 on 2026-11-06 and
    bus 1404 gets there at 18:08, seen by board b1. Returns (sched, arrive)."""
    store = Store(tmp_path / "busboard.db")
    db = store._db
    sched, arrive = local(2026, 11, 6, 18, 5), local(2026, 11, 6, 18, 8)
    # Server predictions every 2 min; the board shows it
    for k, ts in enumerate(range(arrive - 1200, arrive, 120)):
        db.execute("INSERT INTO predictions (ts, stop_code, service_date, trip_id, stop_sequence, route, sched, est,"
                   " src, shown, vehicle_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                   (ts, "1117", "20261106", "T_STOP", 2, "4", sched, sched + 60 + k * 10, 2, 1, None))
    db.execute("INSERT INTO observed_departures VALUES (?,?,?,?,?,?,?,?,?,?,?)",
               ("20261106", "T_STOP", "1117", 2, "0:1117", "4", sched, arrive + 10, arrive + 40, "1404", 1))
    # The board synced 10 and 4 min before the bus came, and scanned every 90 s
    for t, synced in [(arrive - 600, 1), (arrive - 240, 1), (arrive - 150, 0), (arrive - 60, 0), (arrive + 30, 0)]:
        raw = {"t": t, "bus_scan_at_ms": 2000, "sync_result": synced}
        db.execute("INSERT INTO telemetry (device, t, received_at, synced, sync_result, wake_count, raw)"
                   " VALUES (?,?,?,?,?,?,?)", ("b1", t, t, synced, synced, t, json.dumps(raw)))
    db.execute("INSERT INTO bus_sightings VALUES (?,?,?,?,?,?,?,?)", ("b1", "1117", arrive - 58, "1404", -70, 6, 0, 1))
    db.execute("INSERT INTO bus_sightings VALUES (?,?,?,?,?,?,?,?)", ("b1", "1117", arrive + 32, "1404", -60, 6, 0, 1))
    db.execute("INSERT INTO bus_sightings VALUES (?,?,?,?,?,?,?,?)", ("b1", "1117", arrive - 58, "906", -80, 1, 0, 1))
    db.commit()
    # 30 s position log: driving north through the stop at 3.7 m/s, there at `arrive`
    lat0, lon0 = STOP
    store.record_positions([Fix("1404", arrive + s, "T_STOP", lat0 + s * 0.0001 / 3, lon0, 10.0, 0.0, None, None)
                            for s in (-90, -60, -30, 0, 30, 60)])
    # The archive: the static feed, and GP Metro predicting 18:07 at 17:58
    archive = InputArchive(tmp_path)
    zp = tmp_path / "feed.zip"
    zp.write_bytes(make_zip())
    name = archive.save_static(zp, "v1", local(2026, 11, 6, 6, 0), keep=5)
    archive.save_snapshot(local(2026, 11, 6, 17, 58), {"ts": local(2026, 11, 6, 17, 58), "static": name},
                          {"TripUpdate.pb": metro_feed("T_STOP", "1404", [(1, "0:1112", local(2026, 11, 6, 18, 1)),
                                                                            (2, "0:1117", local(2026, 11, 6, 18, 7))]),
                           "VehiclePosition.pb": position_feed([])})
    store._db.close()
    return sched, arrive


def test_load_puts_every_source_on_the_pass(tmp_path):
    sched, arrive = make_data_dir(tmp_path)
    start, end = P.local_day_range(dt.date(2026, 11, 6), dt.date(2026, 11, 6))
    an = P.load(tmp_path, "b1", start, end, stop_code="1117", radius_m=30)
    assert an.stops["1117"].latlon == pytest.approx(STOP) and an.stops["1117"].name == "Congress St + Center St"
    assert [p.trip_id for p in an.passes] == ["T_STOP"]
    p = an.passes[0]
    assert (p.vehicle_id, p.route, p.headsign) == ("1404", "4", "Falmouth Shaw's")
    assert p.board == [(arrive - 600, sched + 60 + 50), (arrive - 240, sched + 60 + 80)]
    assert p.metro == [(local(2026, 11, 6, 17, 58), local(2026, 11, 6, 18, 7))]
    assert len(p.server) == 10 and p.observed == (arrive + 10, arrive + 40)
    assert p.gps.method == "radius" and p.gps.resolution == "30 s"
    assert p.gps.arrival == pytest.approx(arrive - 8.1, abs=0.2) and p.gps.departure == pytest.approx(arrive + 8.1, abs=0.2)
    assert [(w.first, w.last, w.n) for w in p.wifi] == [(arrive - 58, arrive + 32, 2)]
    w = p.wifi[0]
    assert w.scan_before == arrive - 150 + 2 and w.scan_after is None  # the scan at +30 saw it
    assert w.distance_first_m == pytest.approx(215, abs=2)
    # Bus 906 isn't on any pass here
    assert [(v.bus, info) for v, info in an.unmatched_wifi] == [("906", {})]
    assert an.syncs == [arrive - 600, arrive - 240] and len(an.scans) == 5
    # The board last showed 18:07:20; the bus got within 30 m at 18:07:52: shown 32 s early
    assert P.errors(an.passes, "board", "gps_arrival")[-1][1] == pytest.approx(-32, abs=1)
