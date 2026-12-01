import json
import sqlite3

from busboard.archive import EventLog, InputArchive, replay_inputs
from busboard.config import EXAMPLE_CONFIG, load_config
from busboard.departures import Departure, compute_departures
from busboard.store import Store

from conftest import local, make_zip, trip_updates, vehicle_positions


def dep(trip, seq, est, sched=None, src=2, drift_s=0):
    d = Departure("20261106", trip, "0:1117", seq, "4", "4", "", "Pulse", False, sched or est, est, src,
                  None, None, False, False, False)
    d.drift_s = drift_s
    return d


def test_event_log(tmp_path):
    log = EventLog(tmp_path)
    log.write("static_index", trips_kept=10, trips_added=2)
    (path,) = (tmp_path / "logs").glob("events-*.jsonl")
    rec = json.loads(path.read_text())
    assert rec["event"] == "static_index" and rec["trips_kept"] == 10


def test_predictions_roundtrip_and_accuracy(tmp_path):
    store = Store(tmp_path / "busboard.db")
    now = local(2026, 11, 6, 17, 55)
    deps = [dep("T_STOP", 2, local(2026, 11, 6, 18, 5), drift_s=30),
            dep("T_ORIGIN", 2, local(2026, 11, 6, 18, 36), src=1)]
    assert store.record_predictions("1117", now, deps, {("T_STOP", 2)}) == 2
    db = sqlite3.connect(tmp_path / "busboard.db")
    assert db.execute("SELECT trip_id, shown, src FROM predictions ORDER BY trip_id").fetchall() == [
        ("T_ORIGIN", 0, 1), ("T_STOP", 1, 2)]

    class Obs:  # an ObservedDeparture
        service_date, trip_id, stop_id, stop_sequence, sched = "20261106", "T_STOP", "0:1117", 2, 0
        departed_after, departed_by, vehicle_id, seen_at_stop = local(2026, 11, 6, 18, 6), local(2026, 11, 6, 18, 7), "V", True

    store.record_departures([Obs], {"0:1117": "1117"}, {"T_STOP": "4"})
    store.record_departures([Obs], {"0:1117": "1117"}, {"T_STOP": "4"})  # duplicates ignored
    assert store.counts_since(now) == {"1117": {"predictions": 2, "observed": 1}}
    acc = store.accuracy(now - 60)["1117"]  # actual 18:06:30, predicted 18:05 11.5 min ahead
    assert acc["n"] == 1 and acc["mae"] == 90 and acc["bias"] == -90
    # The drift model warm-starts from these: raw estimate = logged - drift
    (t,) = store.drift_training(0)
    assert (t["trip_id"], t["raw_est"], t["actual"]) == ("T_STOP", local(2026, 11, 6, 18, 4, 30),
                                                         local(2026, 11, 6, 18, 6, 30))
    store.prune(0)
    assert store.counts_since(0) == {}


def test_replay_inputs(tmp_path):
    data = tmp_path / "data"
    archive = InputArchive(data)
    zip_path = tmp_path / "gtfs.zip"
    zip_path.write_bytes(make_zip())
    now = local(2026, 11, 6, 17, 55)
    name = archive.save_static(zip_path, '"etag-1"', now - 3600, keep=5)
    # A second save of the same version is a no-op
    assert archive.save_static(zip_path, '"etag-1"', now, keep=5) == name
    tu = trip_updates({"T_STOP": {2: local(2026, 11, 6, 18, 8)}, "T_ORIGIN": {1: local(2026, 11, 6, 18, 34)}})
    vp = vehicle_positions({"T_STOP": ("2645", now - 20)})
    archive.save_snapshot(now, {"ts": now, "static": name, "static_version": '"etag-1"'},
                          {"TripUpdate.pb": tu, "VehiclePosition.pb": vp})
    assert archive.last_saved == now and archive.days() == ["20261106"]
    assert archive.measure() > 0

    cfg = load_config(EXAMPLE_CONFIG)
    ((snap, index, rt, stops),) = list(replay_inputs(archive, cfg, stops_filter=["1117"]))
    assert snap.ts == now and stops == ["1117"]
    deps = {d.trip_id: d for d in compute_departures(index, rt, "1117", now, window_ahead_s=3600, past_grace_s=60,
                                                     stale_vehicle_s=900)}
    assert deps["T_STOP"].est == local(2026, 11, 6, 18, 8) and deps["T_STOP"].vehicle_age_s == 20
    assert deps["T_ORIGIN"].origin_delay_s == 240
