import time

import pytest
from google.transit import gtfs_realtime_pb2 as rt

from busboard.positions import Fix, haversine_m, near, parse_fixes
from busboard.store import Store


def position_feed(vehicles: list[dict], header_ts=1000) -> bytes:
    """vehicles: dicts with id, ts, lat, lon and optionally trip, speed, bearing, stop_id, status."""
    msg = rt.FeedMessage()
    msg.header.gtfs_realtime_version = "2.0"
    msg.header.timestamp = header_ts
    for v in vehicles:
        e = msg.entity.add()
        e.id = v["id"]
        e.vehicle.vehicle.id = v["id"]
        if v.get("trip"):
            e.vehicle.trip.trip_id = v["trip"]
        if "ts" in v:
            e.vehicle.timestamp = v["ts"]
        if "lat" in v:
            e.vehicle.position.latitude = v["lat"]
            e.vehicle.position.longitude = v["lon"]
            if "speed" in v:
                e.vehicle.position.speed = v["speed"]
            if "bearing" in v:
                e.vehicle.position.bearing = v["bearing"]
        if "stop_id" in v:
            e.vehicle.stop_id = v["stop_id"]
            e.vehicle.current_status = v.get("status", 2)
    return msg.SerializeToString()


def test_parse_fixes_keeps_vehicles_without_a_trip():
    data = position_feed([
        {"id": "1404", "trip": "T1", "ts": 990, "lat": 43.6563, "lon": -70.261, "speed": 11, "bearing": 90,
         "stop_id": "0:586", "status": 1},
        {"id": "2027", "lat": 43.65, "lon": -70.25},  # deadheading: no trip, no timestamp
        {"id": "999", "trip": "T2", "ts": 995},  # no position: skipped
    ])
    fixes = parse_fixes(data)
    assert [f.vehicle_id for f in fixes] == ["1404", "2027"]
    a, b = fixes
    assert (a.trip_id, a.ts, a.speed, a.bearing, a.stop_id, a.status) == ("T1", 990, 11, 90, "0:586", 1)
    assert a.lat == pytest.approx(43.6563) and a.lon == pytest.approx(-70.261)
    assert (b.trip_id, b.ts, b.speed, b.bearing, b.stop_id, b.status) == (None, 1000, None, None, None, None)
    assert parse_fixes(None) == [] and parse_fixes(b"") == []


def test_haversine_and_near():
    # 0.001 deg latitude is ~111 m
    assert haversine_m(43.0, -70.0, 43.001, -70.0) == pytest.approx(111.2, abs=0.5)
    fixes = [Fix("a", 1, None, 43.0005, -70.0, None, None, None, None),
             Fix("b", 1, None, 43.02, -70.0, None, None, None, None),
             Fix("c", 1, None, 43.1001, -70.0, None, None, None, None)]
    assert [f.vehicle_id for f in near(fixes, [(43.0, -70.0)], 100)] == ["a"]
    assert [f.vehicle_id for f in near(fixes, [(43.0, -70.0), (43.1, -70.0)], 100)] == ["a", "c"]


def test_store_keeps_each_report_once_and_prunes(tmp_path):
    store = Store(tmp_path / "busboard.db")
    now = int(time.time())
    f1 = Fix("1404", now - 60, "T1", 43.65, -70.26, 5.0, 90.0, "0:586", 2)
    f2 = Fix("1404", now - 30, "T1", 43.651, -70.26, 0.0, 90.0, "0:586", 1)
    old = Fix("2027", now - 40 * 86400, None, 43.65, -70.26, None, None, None, None)
    assert store.record_positions([f1, old]) == 2
    assert store.record_positions([f1, f2]) == 1  # f1 is still in the next poll's feed
    assert store.record_positions([]) == 0
    store.prune(30)
    rows = store._db.execute("SELECT vehicle_id, ts, trip_id, speed, status FROM vehicle_positions ORDER BY ts").fetchall()
    assert [tuple(r) for r in rows] == [("1404", now - 60, "T1", 5.0, 2), ("1404", now - 30, "T1", 0.0, 1)]


def test_static_index_keeps_stop_coords(index):
    assert index.stop_coords["0:1117"] == pytest.approx((43.6563, -70.2610))
    assert "1:1117" not in index.stop_coords  # the parent station has none
