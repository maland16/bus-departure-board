"""The boards' sync endpoint: auth, telemetry ingestion, line protocol, control fields."""

import dataclasses
import importlib
import os
import re
import sys
import time as _time
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from busboard import boards as boards_mod
from busboard.boards import BadSync, BoardRegistry, influx_lines, sighting_rows, wake_rows
from busboard.config import EXAMPLE_CONFIG, load_config
from busboard.dashboard import in_service_hours
from busboard.realtime import RealtimeSnapshot, parse_trip_updates
from busboard.store import Store

from conftest import local, trip_updates

DEVICE = "departure-board-001"
TOKEN = "change-me"  # as in config.example.toml
IMEI, ICCID = "864000000000123", "89012600000000006789"  # made up, the real lengths


def wake(t, synced=False, **over):
    w = {"t": t, "aw": 5200, "wc": 12, "cc": 0, "bc": 0, "hm": 180000, "rf": 4100, "bv": 3312, "sv": 5900,
         "tc": 215, "hc": 0, "si": 0, "da": 120, "dr": 1, "dm": 1, "sy": 0, "rr": 8, "lc": 0, "ot": 0}
    if synced:
        w.update(sy=1, hc=200, si=360, lte={
            "wk": 320, "rg": 1500, "cl": 2900, "pd": 800, "ht": 2300, "tt": 5000, "cb": 0, "psm": 1, "rssi": -71,
            "ber": 99,
            "rsrp": -95, "rsrq": -10, "sinr": 12, "band": 12, "cell": "1A2B3C", "tac": "1234", "op": "310410",
            "mv": 3290, "tx": 1800, "rx": 900, "fb": 0, "fr": 0, "hd": 1, "hr": 2})
    w.update(over)
    return w


def sync_body(wakes, **over):
    body = {"v": 1, "device": DEVICE, "fw": "abc1234", "mode": 0, "wakes": wakes}
    body.update(over)
    return body


# ---- records

def test_wake_rows_expand_and_timestamp():
    now = 1_800_000_000
    rows = wake_rows(sync_body([wake(now - 300), wake(now - 210, synced=True), wake(0)]), now)
    assert [r["t"] for r in rows] == [now - 300, now - 210, now]  # 0 = clock not set -> received_at
    assert [r["t_from_board"] for r in rows] == [1, 1, 0]
    assert rows[0]["awake_ms"] == 5200 and rows[0]["battery_mv"] == 3312 and rows[0]["synced"] == 0
    assert rows[1]["synced"] == 1 and rows[1]["lte_rsrp"] == -95 and rows[1]["lte_operator"] == "310410"
    assert rows[1]["device"] == DEVICE and rows[1]["fw"] == "abc1234"


def test_wake_rows_without_times_keep_their_order():
    now = 1_800_000_000
    rows = wake_rows(sync_body([wake(0), wake(0), wake(now + 10_000)]), now)  # far future isn't trusted either
    assert [r["t"] for r in rows] == [now - 2, now - 1, now]


@pytest.mark.parametrize("body", [
    {"v": 2, "wakes": []}, {"v": 1, "wakes": "no"}, {"v": 1, "wakes": [{"aw": "fast"}]}, {"v": 1, "wakes": [3]},
    {"v": 1, "wakes": [wake(0)] * 65},
])
def test_bad_sync_bodies(body):
    with pytest.raises(BadSync):
        wake_rows(body, 1_800_000_000)


def test_influx_lines():
    now = 1_800_000_000
    plain, synced = wake_rows(sync_body([wake(now - 90), wake(now, synced=True)]), now)
    lines = influx_lines(plain)
    assert len(lines) == 1
    assert lines[0].startswith(f"diagnostics,device={DEVICE},fw=abc1234 ")
    assert lines[0].endswith(f" {now - 90}000000000")
    fields = dict(f.split("=") for f in lines[0].split(" ")[1].split(","))
    assert fields["battery_v"] == "3.312" and fields["chip_temp_c"] == "21.500" and fields["awake_ms"] == "5200i"
    assert fields["synced"] == "0i" and "lte_rsrp" not in fields and "rssi" not in fields  # no wifi rssi any more

    (line,) = influx_lines(synced)  # one point per wake-up, synced or not
    fields = dict(f.split("=") for f in line.split(" ")[1].split(","))
    assert fields["lte_total_ms"] == "5000i" and fields["lte_cell_ms"] == "2900i" and fields["lte_rsrp"] == "-95i"
    assert fields["modem_v"] == "3.290" and fields["lte_band"] == "12i"
    assert fields["lte_hard_reset"] == "1i" and fields["lte_hard_resets"] == "2i"
    # Not forwarded: the duplicate mV reading, and the strings (operator, cell, TAC: busboard.db has them)
    assert not {"modem_mv", "download_ms", "lte_operator", "lte_cell", "lte_tac"} & set(fields)


def test_influx_lines_leave_out_unknown_signal():
    # A sync that failed before the modem could read the cell: the firmware sends 0s
    failed = wake(10, synced=True, sy=4, hc=0, lte={"rssi": 0, "rsrp": 0, "rsrq": 0, "sinr": 0, "band": 0,
                                                   "cell": "", "psm": 1, "cb": 0, "tt": 5735})
    (diag,) = influx_lines(wake_rows(sync_body([failed]), 1_800_000_000)[0])
    for name in ("lte_rssi", "lte_rsrp", "lte_rsrq", "lte_sinr"):
        assert f"{name}=" not in diag
    assert "lte_total_ms=5735i" in diag
    # SINR 0 is a real reading when RSRP is known
    ok = wake(10, synced=True, lte={"rssi": -70, "rsrp": -100, "rsrq": -12, "sinr": 0})
    (diag,) = influx_lines(wake_rows(sync_body([ok]), 1_800_000_000)[0])
    assert "lte_sinr=0i" in diag


def test_influx_escaping():
    row = wake_rows(sync_body([wake(10, synced=True)], fw="x y,z=1"), 1_800_000_000)[0]
    assert "fw=x\\ y\\,z\\=1 " in influx_lines(row)[0]


def test_old_records_are_kept_but_not_sent_to_grafana(tmp_path):
    # The night's last record (23:00) arrives with the 04:00 sync; Grafana Cloud refuses it, and
    # would refuse the whole batch with it
    class Grafana:
        def __init__(self):
            self.lines, self.skipped_old = [], 0

        def push(self, lines):
            self.lines += lines

    class Events:
        def write(self, *a, **kw):
            pass

    grafana, store = Grafana(), Store(tmp_path / "busboard.db")
    reg = BoardRegistry(load_config(EXAMPLE_CONFIG), store, Events(), grafana)
    now = int(_time.time())
    rows = reg.ingest(DEVICE, sync_body([wake(now - 5 * 3600, synced=True), wake(now - 90), wake(now)]), now)
    assert len(rows) == 3 and store.telemetry_counts_since(0)[DEVICE]["wakes"] == 3
    assert grafana.skipped_old == 1 and len(grafana.lines) == 2
    assert all(not line.endswith(f" {now - 5 * 3600}000000000") for line in grafana.lines)


def bus_scan(*buses, at=2600, n=9):
    """A wake record's bw object: buses as (bus, rssi, channel)."""
    bw = {"ms": 1450, "at": at, "n": n}
    if buses:
        bw["b"] = [list(b) for b in buses]
    return bw


def test_bus_wifi_scan_expands_and_times_sightings():
    now = 1_800_000_000
    rows = wake_rows(sync_body([wake(now - 90, bw=bus_scan(("2104", -71, 6), ("2210", -84, 11), at=4700)),
                                wake(now, bw=bus_scan()), wake(now + 10)]), now)
    assert rows[0]["bus_scan_ms"] == 1450 and rows[0]["wifi_networks"] == 9 and rows[0]["bus_seen"] == 2
    assert rows[1]["bus_seen"] == 0 and rows[1]["bus_sightings"] == []
    assert "bus_seen" not in rows[2]  # didn't scan (night, or older firmware)
    # Timed when the scan ended: boot + 4.7 s
    sightings = sighting_rows(rows[0], "586")
    assert sightings == [
        {"device": DEVICE, "stop_code": "586", "t": now - 90 + 4, "bus": "2104", "rssi": -71, "channel": 6,
         "received_at": now, "t_from_board": 1},
        {"device": DEVICE, "stop_code": "586", "t": now - 90 + 4, "bus": "2210", "rssi": -84, "channel": 11,
         "received_at": now, "t_from_board": 1},
    ]
    assert sighting_rows(rows[1], "586") == [] and sighting_rows(rows[2], "586") == []
    # Grafana gets the counts and the scan time, not the sightings themselves
    fields = dict(f.split("=") for f in influx_lines(rows[0])[0].split(" ")[1].split(","))
    assert fields["bus_seen"] == "2i" and fields["bus_scan_ms"] == "1450i" and fields["wifi_networks"] == "9i"
    assert "bus_sightings" not in fields and "bus_scan_at_ms" not in fields
    assert "bus_seen=" not in influx_lines(rows[2])[0]


def test_bus_ids_are_cleaned_up():
    rows = wake_rows(sync_body([wake(10, bw=bus_scan((" 21\u00e904 ", -70, 1), ("", -60, 1)))]), 1_800_000_000)
    assert [s["bus"] for s in rows[0]["bus_sightings"]] == ["21?04"]  # and a bare "Metro " is skipped


@pytest.mark.parametrize("bw", [
    {"ms": "slow"}, {"b": "2104"}, {"b": [["2104", -70]]}, {"b": [[2104, -70, 6]]}, {"b": [["2104", "-70", 6]]},
    {"b": [["2104", -70, 6]] * 17},
])
def test_bad_bus_wifi_scans(bw):
    with pytest.raises(BadSync):
        wake_rows(sync_body([wake(10, bw=bw)]), 1_800_000_000)


# ---- store

def test_store_telemetry(tmp_path):
    store = Store(tmp_path / "busboard.db")
    now = int(_time.time()) - 2
    rows = wake_rows(sync_body([wake(now - 90), wake(now, synced=True)]), now)
    store.record_telemetry(rows)
    latest = store.latest_telemetry(DEVICE)
    assert latest["t"] == now and latest["last_sync"]["lte_total_ms"] == 5000
    counts = store.telemetry_counts_since(now - 3600)[DEVICE]
    assert counts == {"wakes": 2, "syncs": 1, "failed_syncs": 0, "refreshes": 2, "max_awake_ms": 5200}
    assert store.latest_telemetry("nobody") is None
    store.prune(0)
    assert store.latest_telemetry(DEVICE) is None



def test_resent_records_are_stored_and_forwarded_once(tmp_path):
    # The server stored a sync but the board never got the response (12-02 15:39): the next sync
    # carries the same records again, plus the newer ones
    class Grafana:
        def __init__(self):
            self.lines, self.skipped_old = [], 0

        def push(self, lines):
            self.lines += lines

    class Events:
        def write(self, *a, **kw):
            pass

    grafana, store = Grafana(), Store(tmp_path / "busboard.db")
    reg = BoardRegistry(load_config(EXAMPLE_CONFIG), store, Events(), grafana)
    now = int(_time.time())
    first = [wake(now - 270, wc=10, synced=True), wake(now - 180, wc=11)]
    reg.ingest(DEVICE, sync_body(first), now - 170)
    sent = len(grafana.lines)
    reg.ingest(DEVICE, sync_body(first + [wake(now - 90, wc=12), wake(now, wc=13, synced=True)]), now)
    assert store.telemetry_counts_since(0)[DEVICE]["wakes"] == 4
    assert len(grafana.lines) - sent == 2
    # The same wake count at another time (power was lost in between) is a different record
    reg.ingest(DEVICE, sync_body([wake(now + 90, wc=10)]), now + 95)
    assert store.telemetry_counts_since(0)[DEVICE]["wakes"] == 5


def test_sightings_are_stored_once_with_the_boards_stop(tmp_path):
    class Events:
        def write(self, *a, **kw):
            pass

    store = Store(tmp_path / "busboard.db")
    reg = BoardRegistry(load_config(EXAMPLE_CONFIG), store, Events(), None)
    now = int(_time.time())
    first = [wake(now - 180, wc=11, bw=bus_scan(("2104", -80, 6))), wake(now - 90, wc=12, bw=bus_scan(("2104", -66, 6)))]
    reg.ingest(DEVICE, sync_body(first), now - 80)
    # The response was lost: the same records again, plus a newer one with two buses
    reg.ingest(DEVICE, sync_body(first + [wake(now, wc=13, bw=bus_scan(("2104", -90, 6), ("2210", -75, 1)))]), now)
    seen = store.sightings_since(now - 3600)[DEVICE]
    assert seen["sightings"] == 4 and seen["buses"] == 2
    assert seen["last"] == {"t": now + 2, "bus": "2210", "rssi": -75, "channel": 1}
    import sqlite3
    db = sqlite3.connect(tmp_path / "busboard.db")
    assert {r[0] for r in db.execute("SELECT stop_code FROM bus_sightings")} == {"1117"}  # config.example.toml's
    assert store.sightings_since(now + 60) == {}
    store.prune(0)  # only the first sync's (received 80 s ago) are older than "now"
    assert store.sightings_since(0)[DEVICE]["sightings"] == 2


def test_existing_duplicates_are_removed(tmp_path):
    import sqlite3
    path = tmp_path / "busboard.db"
    Store(path)
    db = sqlite3.connect(path)  # a database from before the unique index, with a re-sent record in it
    db.execute("DROP INDEX telemetry_record")
    for raw in ("first", "again", "other"):
        db.execute("INSERT INTO telemetry (device, t, received_at, wake_count, raw) VALUES (?, ?, 0, ?, ?)",
                   (DEVICE, 100 if raw != "other" else 190, 7 if raw != "other" else 8, raw))
    db.commit()
    db.close()
    Store(path)
    db = sqlite3.connect(path)
    assert [r[0] for r in db.execute("SELECT raw FROM telemetry ORDER BY t")] == ["first", "other"]


# ---- the endpoint

def load_app(tmp_path, monkeypatch, grafana_url=""):
    cfg = tmp_path / "config.toml"
    text = re.sub(r'^data_dir = .*$', f'data_dir = "{tmp_path / "data"}"', EXAMPLE_CONFIG.read_text(), flags=re.M)
    text = re.sub(r"^stops = \[.*?\]", 'stops = ["1117"]', text, flags=re.S | re.M)
    if grafana_url:
        text = text.replace("[grafana]\n", "[grafana]\n", 1)
        text = re.sub(r'(\[grafana\]\n(?:#.*\n)*)enabled = false\nurl = .*', f'\\1enabled = true\nurl = "{grafana_url}"', text)
    cfg.write_text(text)
    monkeypatch.setenv("BUSBOARD_CONFIG", str(cfg))
    if "busboard.app" in sys.modules:
        return importlib.reload(sys.modules["busboard.app"])
    return importlib.import_module("busboard.app")


@pytest.fixture
def app(tmp_path, monkeypatch, index):
    a = load_app(tmp_path, monkeypatch)
    a.static.index = index
    now = local(2026, 11, 6, 17, 55)
    _, trips = parse_trip_updates(trip_updates({"T_STOP": {2: local(2026, 11, 6, 18, 9)}}))
    a.realtime.snapshot = RealtimeSnapshot(trips=trips, trip_updates_fetched_at=now - 30)
    monkeypatch.setattr(a.time, "time", lambda: now)
    monkeypatch.setattr(boards_mod.time, "time", lambda: now)
    a._payloads = {"1117": a._payload("1117", now)}
    return a


def test_sync_auth(app):
    client = TestClient(app.app)
    assert client.post(f"/v1/boards/{DEVICE}/sync", json=sync_body([])).status_code == 401
    assert client.post(f"/v1/boards/{DEVICE}/sync", json=sync_body([]), headers={"X-Board-Token": "nope"}).status_code == 401
    assert client.post("/v1/boards/nobody/sync", json=sync_body([]), headers={"X-Board-Token": TOKEN}).status_code == 404
    r = client.post(f"/v1/boards/{DEVICE}/sync", content=b"{not json", headers={"X-Board-Token": TOKEN})
    assert r.status_code == 400
    r = client.post(f"/v1/boards/{DEVICE}/sync", json={"v": 1, "wakes": "no"}, headers={"X-Board-Token": TOKEN})
    assert r.status_code == 400
    r = client.post(f"/v1/boards/{DEVICE}/sync", json=sync_body([], device="other"), headers={"X-Board-Token": TOKEN})
    assert r.status_code == 400


def test_no_api_docs_on_the_open_internet(app):
    client = TestClient(app.app)
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404, path


def test_sync_round_trip(app):
    client = TestClient(app.app)
    now = int(app.time.time())
    body = sync_body([wake(now - 90), wake(now, synced=True)], modem={"fw": "1951B08", "imei": IMEI, "iccid": ICCID})
    r = client.post(f"/v1/boards/{DEVICE}/sync", json=body, headers={"X-Board-Token": TOKEN})
    assert r.status_code == 200, r.text
    resp = r.json()
    # The payload, as served...
    assert resp["v"] == 1 and resp["stop"] == "1117" and resp["now"] == now
    assert resp["deps"][0]["r"] == "4" and resp["deps"][0]["t"] == local(2026, 11, 6, 18, 9)
    # ...plus control: a bus is due in 14 min, so the normal interval
    assert resp["ctl"] == {"sync_in": 360, "ota": None, "bus_scan": True}
    # The records are stored and the board is known
    assert app.store.telemetry_counts_since(now - 3600)[DEVICE]["wakes"] == 2
    st = app.boards.status(now)[DEVICE]
    assert st["syncs"] == 1 and st["fw"] == "abc1234" and st["last_wakes"] == 2
    # The modem's IDs are only shown cut short: /health and the dashboard are public
    assert st["modem"] == {"fw": "1951B08", "imei": "…0123", "iccid": "…6789"}
    health = client.get("/health")
    assert health.json()["boards"][DEVICE]["last_sync_age_s"] == 0
    assert IMEI not in health.text and ICCID not in health.text
    assert not [p for p in app.problems(now) if "Board" in p]
    # The dashboard shows it
    html = client.get("/").text
    assert DEVICE in html and "310410" in html and "3.31 V batt" in html
    assert IMEI not in html and ICCID not in html


def test_records_are_filed_under_the_urls_device(app):
    """The body's "device" is optional (only a mismatch is refused): the URL says which board it is."""
    client = TestClient(app.app)
    now = int(app.time.time())
    body = sync_body([wake(now - 90, bw=bus_scan(("2104", -71, 6))), wake(now, synced=True)])
    del body["device"]
    r = client.post(f"/v1/boards/{DEVICE}/sync", json=body, headers={"X-Board-Token": TOKEN})
    assert r.status_code == 200, r.text
    counts, sightings = app.store.telemetry_counts_since(now - 3600), app.store.sightings_since(now - 3600)
    assert set(counts) == {DEVICE} and counts[DEVICE]["wakes"] == 2  # none under ""
    assert set(sightings) == {DEVICE} and sightings[DEVICE]["sightings"] == 1


def test_payload_preview_changes_nothing(app):
    """GET .../payload needs no token: it mustn't overwrite what the board was last told (last_ctl
    sets how long it may go quiet before that's a problem)."""
    client = TestClient(app.app)
    now = int(app.time.time())
    board = app.boards.get(DEVICE)
    r = client.get(f"/v1/boards/{DEVICE}/payload")
    assert r.status_code == 200 and r.json()["ctl"] == {"sync_in": 360, "ota": None}
    assert board.last_ctl is None
    client.post(f"/v1/boards/{DEVICE}/sync", json=sync_body([wake(now, synced=True)]), headers={"X-Board-Token": TOKEN})
    told = board.last_ctl
    assert told["sync_in"] == 360
    client.get(f"/v1/boards/{DEVICE}/payload")
    assert board.last_ctl is told


def test_sync_with_bus_sightings_and_scan_switch(app):
    client = TestClient(app.app)
    now = int(app.time.time())
    body = sync_body([wake(now - 90, bw=bus_scan(("2104", -71, 6))), wake(now, synced=True, bw=bus_scan())])
    r = client.post(f"/v1/boards/{DEVICE}/sync", json=body, headers={"X-Board-Token": TOKEN})
    assert r.status_code == 200, r.text
    assert r.json()["ctl"]["bus_scan"] is True
    app.dashboard.invalidate()  # its stats are cached for a minute, and the clock is frozen
    html = client.get("/").text
    assert "1 bus WiFi sightings, 1 buses" in html and "Metro 2104, -71 dBm, ch 6" in html
    bad = sync_body([wake(now + 90, bw={"b": "nope"})])
    assert client.post(f"/v1/boards/{DEVICE}/sync", json=bad, headers={"X-Board-Token": TOKEN}).status_code == 400
    # Switched off in config: the board is told to stop scanning
    import dataclasses
    board = app.boards.get(DEVICE)
    board.cfg = dataclasses.replace(board.cfg, bus_scan=False)
    r = client.post(f"/v1/boards/{DEVICE}/sync", json=sync_body([]), headers={"X-Board-Token": TOKEN})
    assert r.json()["ctl"]["bus_scan"] is False


def test_bus_scan_config(tmp_path):
    text = EXAMPLE_CONFIG.read_text() + '\n[boards.devices."departure-board-002"]\ntoken = "x"\nstop = "586"\nbus_scan = false\n'
    (tmp_path / "c.toml").write_text(text)
    cfg = load_config(tmp_path / "c.toml")
    assert cfg.boards[DEVICE].bus_scan is True and cfg.boards["departure-board-002"].bus_scan is False


def test_sync_now_is_request_time_not_payload_time(app, monkeypatch):
    # The board sets its clock from "now": a payload computed a while back mustn't drag it behind
    client = TestClient(app.app)
    computed = int(app.time.time())
    monkeypatch.setattr(app.time, "time", lambda: computed + 25)
    r = client.post(f"/v1/boards/{DEVICE}/sync", json=sync_body([]), headers={"X-Board-Token": TOKEN})
    assert r.json()["now"] == computed + 25
    assert app._payloads["1117"]["now"] == computed  # the cached payload itself is untouched


def test_sync_idle_interval_and_ota(app, monkeypatch):
    client = TestClient(app.app)
    app._payloads = {}
    app.realtime.snapshot = RealtimeSnapshot()  # schedule only: next bus 18:05 is still within 2 h
    r = client.post(f"/v1/boards/{DEVICE}/sync", json=sync_body([]), headers={"X-Board-Token": TOKEN})
    assert r.json()["ctl"]["sync_in"] == 360

    late = local(2026, 11, 6, 23, 30)  # nothing until the T_NIGHT trip past midnight... which is 1 h away
    monkeypatch.setattr(app.time, "time", lambda: late)
    app._payloads = {"1117": {"v": 1, "now": late, "deps": [{"r": "4", "t": late + 3 * 3600, "s": late, "src": 0}]}}
    r = client.post(f"/v1/boards/{DEVICE}/sync", json=sync_body([]), headers={"X-Board-Token": TOKEN})
    assert r.json()["ctl"]["sync_in"] == 1350
    app._payloads = {"1117": {"v": 1, "now": late, "deps": []}}
    assert client.post(f"/v1/boards/{DEVICE}/sync", json=sync_body([]),
                       headers={"X-Board-Token": TOKEN}).json()["ctl"]["sync_in"] == 1350

HW = "ADAFRUIT_FEATHER_ESP32S3_NOPSRAM"


def upload_image(app, ver, data=b"\xe9firmware", hw=HW):
    import hashlib
    import json
    d = app.cfg.data_dir / "firmware" / DEVICE
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{ver}.bin").write_bytes(data)
    (d / f"{ver}.json").write_text(json.dumps({"ver": ver, "hw": hw, "sha256": hashlib.sha256(data).hexdigest(),
                                               "size": len(data), "built_at": 0, "profile": "feather_esp32s3"}))
    return hashlib.sha256(data).hexdigest()


def test_ota_offer_download_and_outcome(app, monkeypatch):
    client = TestClient(app.app)
    now = int(app.time.time())
    events = []
    monkeypatch.setattr(app.events, "write", lambda event, **f: events.append((event, f)))
    board = app.boards.get(DEVICE)
    monkeypatch.setattr(board, "cfg", board.cfg.__class__(device=DEVICE, token=TOKEN, stop="1117", fw="def5678",
                                                         ota_until=now + 3600))

    def sync(**over):
        r = client.post(f"/v1/boards/{DEVICE}/sync", json=sync_body([], **{"hw": HW, **over}), headers={"X-Board-Token": TOKEN})
        assert r.status_code == 200
        return r.json()["ctl"]["ota"]

    # Wanted, but nothing uploaded yet
    assert sync() is None
    assert any("isn't uploaded" in p for p in app.problems(now))

    sha = upload_image(app, "def5678")
    assert sync(hw=None) is None and "doesn't report its hardware" in board.ota_blocked
    assert sync(hw="ESP32S3_POWERFEATHER_V2") is None and "built for " + HW in board.ota_blocked
    assert sync() == {"ver": "def5678", "hw": HW, "url": f"/v1/boards/{DEVICE}/firmware/def5678.bin",
                      "sha256": sha, "size": 9, "until": now + 3600}
    assert not [p for p in app.problems(now) if "firmware" in p]
    # The window closing shows up without waiting for a sync
    assert any("ota_until has passed" in p for p in app.problems(now + 3600))

    # The download: token-checked, only uploaded versions
    url = f"/v1/boards/{DEVICE}/firmware/def5678.bin"
    assert client.get(url).status_code == 401
    assert client.get(url, headers={"X-Board-Token": "nope"}).status_code == 401
    assert client.get(f"/v1/boards/{DEVICE}/firmware/abc0000.bin", headers={"X-Board-Token": TOKEN}).status_code == 404
    assert client.get(f"/v1/boards/{DEVICE}/firmware/..%2Fx.bin", headers={"X-Board-Token": TOKEN}).status_code == 404
    r = client.get(url, headers={"X-Board-Token": TOKEN})
    assert r.status_code == 200 and r.content == b"\xe9firmware"
    assert ("ota_download", {"device": DEVICE, "ver": "def5678", "client": "testclient"}) in events

    # A half-copied image (size doesn't match its .json) isn't offered
    (app.cfg.data_dir / "firmware" / DEVICE / "def5678.bin").write_bytes(b"\xe9fi")
    assert sync() is None
    upload_image(app, "def5678")

    # The board reports progress (anything but an object is ignored)
    sync(ota={"ver": "def5678", "st": 1, "err": 0, "n": 0})
    assert board.ota == {"ver": "def5678", "st": 1, "err": 0, "n": 0}
    sync(ota="def5678")
    assert board.ota is None
    sync(ota={"ver": "def5678", "st": 1, "err": 0, "n": 0})
    sync(ota={"ver": "def5678", "st": 1, "err": 6, "n": 1})
    assert events[-1][0] == "board_ota" and events[-1][1]["error"] == "sha256 mismatch"
    assert app.dashboard.render(app).count("sha256 mismatch") == 1

    # Rolled back: a problem, but the offer stands (the board ignores it for that version)
    assert sync(ota={"ver": "def5678", "st": 5, "err": 10, "n": 0}) is not None
    assert any("rolled back from firmware def5678: new image couldn't sync" in p for p in app.problems(now))

    # Applied
    assert sync(fw="def5678") is None
    assert ("ota_applied", {"device": DEVICE, "fw": "def5678", "previous": "abc1234"}) in events
    assert not [p for p in app.problems(now) if "firmware" in p]


def test_ota_until_needs_an_offset(tmp_path):
    cfg = tmp_path / "config.toml"
    text = EXAMPLE_CONFIG.read_text().replace("# ota_until = 2026-12-06T18:00:00-05:00",
                                              "ota_until = 2026-12-06T18:00:00-05:00")
    cfg.write_text(text)
    assert load_config(cfg).boards[DEVICE].ota_until == 1796598000
    cfg.write_text(text.replace("ota_until = 2026-12-06T18:00:00-05:00", "ota_until = 2026-12-06T18:00:00"))
    with pytest.raises(ValueError, match="UTC offset"):
        load_config(cfg)


def test_sync_for_unknown_stop_still_takes_telemetry(app, monkeypatch):
    client = TestClient(app.app)
    board = app.boards.get(DEVICE)
    monkeypatch.setattr(board, "cfg", board.cfg.__class__(device=DEVICE, token=TOKEN, stop="999"))
    now = int(app.time.time())
    r = client.post(f"/v1/boards/{DEVICE}/sync", json=sync_body([wake(now)]), headers={"X-Board-Token": TOKEN})
    assert r.status_code == 200
    assert r.json()["deps"] == [] and r.json()["now"] == now and r.json()["ctl"]["sync_in"] == 1350
    assert app.store.telemetry_counts_since(now - 10)[DEVICE]["wakes"] == 1
    assert any("stop 999" in p for p in app.problems(now))


def test_stop_comes_from_config_only(app, monkeypatch):
    client = TestClient(app.app)
    now = int(app.time.time())
    # A stop in the request is ignored; config wins
    r = client.post(f"/v1/boards/{DEVICE}/sync", json=sync_body([], stop="586"), headers={"X-Board-Token": TOKEN})
    assert r.json()["stop"] == "1117" and r.json()["deps"]

    board = app.boards.get(DEVICE)
    monkeypatch.setattr(board, "cfg", board.cfg.__class__(device=DEVICE, token=TOKEN, stop=""))
    r = client.post(f"/v1/boards/{DEVICE}/sync", json=sync_body([], stop="1117"), headers={"X-Board-Token": TOKEN})
    assert r.status_code == 200 and r.json()["deps"] == []
    assert any("has no `stop` in config" in p for p in app.problems(now))

@pytest.fixture
def utc_server_clock():
    """The VPS runs in UTC: the server's local time isn't the boards'."""
    old = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    _time.tzset()
    yield
    if old is None:
        del os.environ["TZ"]
    else:
        os.environ["TZ"] = old
    _time.tzset()


def test_service_hours_are_the_boards_not_the_servers():
    ny = ZoneInfo("America/New_York")
    assert in_service_hours(local(2026, 11, 6, 20, 0), ny)  # 01:00 UTC
    assert not in_service_hours(local(2026, 11, 7, 2, 0), ny)  # 07:00 UTC
    assert not in_service_hours(local(2026, 11, 6, 20, 0), ZoneInfo("UTC"))


def test_board_silence_is_a_problem(app, utc_server_clock):
    daytime = local(2026, 11, 6, 12, 0)
    assert not app.board_problems(daytime)  # just started: too early to complain
    app.started_at = daytime - 3600
    assert any("hasn't synced since the server started" in p for p in app.board_problems(daytime))
    app.boards.get(DEVICE).last_sync_at = daytime - 3600
    assert any("hasn't synced for 60 min" in p for p in app.board_problems(daytime))
    # In the boards' timezone, whatever the server's clock: 20:00 is service, 02:00 is night
    evening = local(2026, 11, 6, 20, 0)
    app.boards.get(DEVICE).last_sync_at = evening - 3600
    assert any("hasn't synced for 60 min" in p for p in app.board_problems(evening))
    # Still quiet when service ended, so still a problem overnight; not if its night sync came in
    assert any("hasn't synced for 420 min" in p for p in app.board_problems(local(2026, 11, 7, 2, 0)))
    app.boards.get(DEVICE).last_sync_at = local(2026, 11, 6, 23, 0)
    assert not app.board_problems(local(2026, 11, 7, 2, 0))  # asleep at night


def test_the_night_doesnt_count_as_quiet(app, utc_server_clock):
    board = app.boards.get(DEVICE)
    app.started_at = local(2026, 11, 6, 12, 0)
    board.last_sync_at = local(2026, 11, 6, 23, 0)  # the night's last sync, then asleep until ~04:00
    assert not app.board_overdue(board, local(2026, 11, 7, 2, 0))
    assert not app.board_overdue(board, local(2026, 11, 7, 4, 10))  # the first sync may still be coming
    assert app.board_overdue(board, local(2026, 11, 7, 4, 21))  # 3 x 360 s + 120 s after 04:00
    assert any("hasn't synced for 321 min" in p for p in app.board_problems(local(2026, 11, 7, 4, 21)))


class Pushed:
    def __init__(self):
        self.lines = []
        self.last_error = None

    def push(self, lines):
        self.lines += lines


def test_board_status_goes_overdue_and_back(app, monkeypatch, utc_server_clock):
    pushed, evs = Pushed(), []
    monkeypatch.setattr(app, "GRAFANA", True)
    monkeypatch.setattr(app, "grafana", pushed)
    monkeypatch.setattr(app.events, "write", lambda event, **fields: evs.append((event, fields)))
    board = app.boards.get(DEVICE)

    def tick(now):
        monkeypatch.setattr(app.time, "time", lambda: now)
        pushed.lines.clear()
        app._board_status()
        return next(line for line in pushed.lines if line.startswith(f"board_status,device={DEVICE} "))

    t0 = local(2026, 11, 6, 14, 37)
    board.last_sync_at = t0
    assert tick(t0 + 60) == f"board_status,device={DEVICE} in_service=1i,overdue=0i,last_sync_age_s=60i {t0 + 60}000000000"
    assert "overdue=1i" in tick(t0 + 21 * 60)  # 3 x 360 s + 120 s = 20 min
    assert "overdue=1i" in tick(t0 + 22 * 60)
    assert evs == [("board_quiet", {"device": DEVICE, "silent_s": 21 * 60, "last_sync_age_s": 21 * 60})]
    board.last_sync_at = t0 + 130 * 60
    assert "overdue=0i" in tick(t0 + 131 * 60)
    assert [e for e, _ in evs] == ["board_quiet", "board_back"]
    # After its night sync it sleeps: not in service, not overdue
    board.last_sync_at = local(2026, 11, 6, 23, 0)
    assert tick(local(2026, 11, 7, 2, 0)).startswith(f"board_status,device={DEVICE} in_service=0i,overdue=0i,")
    assert [e for e, _ in evs] == ["board_quiet", "board_back"]


def test_a_board_quiet_at_night_stays_overdue_until_it_syncs(app, monkeypatch, utc_server_clock):
    pushed, evs = Pushed(), []
    monkeypatch.setattr(app, "GRAFANA", True)
    monkeypatch.setattr(app, "grafana", pushed)
    monkeypatch.setattr(app.events, "write", lambda event, **fields: evs.append((event, fields)))
    board = app.boards.get(DEVICE)

    def tick(now):
        monkeypatch.setattr(app.time, "time", lambda: now)
        pushed.lines.clear()
        app._board_status()
        return next(line for line in pushed.lines if line.startswith(f"board_status,device={DEVICE} "))

    board.last_sync_at = local(2026, 11, 6, 22, 30)
    assert "overdue=0i" in tick(local(2026, 11, 6, 22, 45))
    assert "overdue=1i" in tick(local(2026, 11, 6, 22, 51))
    # Service ends at 23:00 and starts again at 04:00: neither clears it (no false "resolved" email)
    assert tick(local(2026, 11, 6, 23, 1)).startswith(f"board_status,device={DEVICE} in_service=0i,overdue=1i,")
    assert "overdue=1i" in tick(local(2026, 11, 7, 3, 0))
    assert "overdue=1i" in tick(local(2026, 11, 7, 4, 5))
    assert [e for e, _ in evs] == ["board_quiet"]
    # Its silence is only the service hours: 30 min before 23:00 + 5 min after 04:00
    assert app.board_silence_s(board, local(2026, 11, 7, 4, 5)) == 35 * 60
    board.last_sync_at = local(2026, 11, 7, 4, 6)
    assert "overdue=0i" in tick(local(2026, 11, 7, 4, 7))
    assert [e for e, _ in evs] == ["board_quiet", "board_back"]


def test_board_with_alerts_off_is_never_overdue(app, monkeypatch, utc_server_clock):
    pushed = Pushed()
    monkeypatch.setattr(app, "GRAFANA", True)
    monkeypatch.setattr(app, "grafana", pushed)
    board = app.boards.get(DEVICE)
    board.cfg = dataclasses.replace(board.cfg, alert=False)
    board.last_sync_at = local(2026, 11, 6, 10, 0)
    monkeypatch.setattr(app.time, "time", lambda: local(2026, 11, 6, 14, 0))
    app._board_status()
    assert "overdue=0i" in pushed.lines[0] and "in_service=1i" in pushed.lines[0]
    assert not any("hasn't synced" in p for p in app.board_problems(local(2026, 11, 6, 14, 0)))  # nor in /health


def test_dashboard_allows_for_the_idle_interval(app):
    client = TestClient(app.app)
    now = int(app.time.time())
    board = app.boards.get(DEVICE)
    board.last_sync_at = now - 1800
    board.last_ctl = {"sync_in": 1350, "ota": None}  # told to wait 22.5 min: 30 min is fine
    assert '<span class="good">30 min ago</span>' in client.get("/").text
    assert not [p for p in app.problems(now) if "hasn't synced" in p]
    board.last_ctl = {"sync_in": 360, "ota": None}
    board.last_sync_at = now - 3600
    assert '<span class="bad">60 min ago</span>' in client.get("/").text


def test_grafana_forwarder_posts_lines(monkeypatch):
    posted = []

    class Resp:
        status_code, text = 204, ""

    monkeypatch.setattr(boards_mod.httpx, "post", lambda url, **kw: posted.append((url, kw)) or Resp())
    fwd = boards_mod.GrafanaForwarder("https://grafana.invalid/write", "u", "t")
    fwd.push(["diagnostics,device=x a=1i 1", "diagnostics,device=x b=2i 2"])
    for _ in range(100):
        if fwd.sent_points:
            break
        _real_sleep(0.01)
    assert fwd.sent_points == 2 and fwd.last_error is None
    url, kw = posted[0]
    assert kw["auth"] == ("u", "t") and kw["content"] == b"diagnostics,device=x a=1i 1\ndiagnostics,device=x b=2i 2"
    assert fwd.status()["sent_points"] == 2


_real_sleep = _time.sleep


def test_grafana_forwarder_reports_failures(monkeypatch):
    errors = []

    def boom(url, **kw):
        raise ConnectionError("down")

    monkeypatch.setattr(boards_mod.httpx, "post", boom)
    monkeypatch.setattr(boards_mod.time, "sleep", lambda s: None)
    fwd = boards_mod.GrafanaForwarder("https://grafana.invalid/write", "u", "t", on_error=errors.append)
    fwd.push(["diagnostics,device=x a=1i 1"])
    for _ in range(100):
        if fwd.dropped_batches:
            break
        _real_sleep(0.01)
    assert fwd.dropped_batches == 1 and "ConnectionError" in fwd.last_error
    assert errors == ["ConnectionError: down"]  # reported once, not per retry


def test_grafana_forwarder_does_not_retry_a_refused_batch(monkeypatch):
    posted = []

    class Resp:
        status_code, text = 400, "err-mimir-sample-timestamp-too-old\n"

    monkeypatch.setattr(boards_mod.httpx, "post", lambda url, **kw: posted.append(kw) or Resp())
    monkeypatch.setattr(boards_mod.time, "sleep", lambda s: None)
    fwd = boards_mod.GrafanaForwarder("https://grafana.invalid/write", "u", "t")
    fwd.push(["diagnostics,device=x a=1i 1"])
    for _ in range(100):
        if fwd.dropped_batches:
            break
        _real_sleep(0.01)
    assert fwd.dropped_batches == 1 and len(posted) == 1
    assert fwd.last_error == "HTTP 400: err-mimir-sample-timestamp-too-old"
