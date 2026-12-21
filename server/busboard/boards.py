"""The boards' side of the server: one HTTP exchange per LTE sync.

POST /v1/boards/<device>/sync, header X-Board-Token, JSON body from the firmware (board-sync.cpp):
  v        1
  device   "departure-board-001"
  fw       firmware version, e.g. "1.2.0" (docs/versioning.md)
  hw       the hardware it was built for (the core's build.board, e.g. ADAFRUIT_FEATHER_ESP32S3_NOPSRAM)
  mode     0 = the modem sleeps in PSM between syncs, 1 = it's powered off
  modem    {fw, imei, iccid}  first sync after a power-on only (status() shows only the IDs' last 4
           digits: /health is public)
  ota      while an update is in progress: {ver, st, err, n} (OTA_STATES, OTA_ERRORS, failed attempts)
  wakes    one record per wake-up since the last successful sync, oldest first, with the short
           keys in WAKE_FIELDS / LTE_FIELDS / OTA_FIELDS / BUS_WIFI_FIELDS (lte only on wake-ups that
           synced, oa only on wake-ups that tried an OTA download, bw only on wake-ups that scanned for
           buses' WiFi)
           bw = {ms: scan time, at: ms from boot when the scan ended, n: networks found,
                 b: [[bus, rssi dBm, channel], ...] for each "Metro <bus>" network, left out when none}
  dropped  true when the records didn't fit and were thrown away

The board doesn't know its stop: the response is the payload (payload.py) for the stop configured for it in
[boards.devices."<device>"], plus
  ctl.sync_in   seconds until the board should sync again
  ctl.ota       null, or {ver, hw, url, sha256, size, until} when config says the board should run other
                firmware and its image is uploaded (see docs/ota.md and ota_offer())
  ctl.bus_scan  whether to scan for buses' WiFi (bus_scan in the board's config, on by default)

Each wake record becomes a row in busboard.db (store.record_telemetry) and, when [grafana] is
enabled, an Influx line-protocol point pushed from here, timestamped with the board's clock. Records
older than GRAFANA_MAX_AGE_S (the night's last one, uploaded at 04:00) stay in busboard.db only.
Each bus seen in a record's WiFi scan also becomes a row in bus_sightings (store.record_sightings), with
the stop the board was configured for: buses actually seen at the stop, for comparing with predictions.
"""

from __future__ import annotations

import hmac
import json
import logging
import queue
import re
import threading
import time
from pathlib import Path

import httpx

log = logging.getLogger(__name__)

SYNC_VERSION = 1
MAX_WAKES_PER_SYNC = 64
# A record's own timestamp is trusted when it's within this of the server's clock
MAX_RECORD_AGE_S = 7 * 86400
MAX_RECORD_FUTURE_S = 300
# Grafana Cloud rejects samples more than ~1 h older than the newest it has (HTTP 400 for the whole batch)
GRAFANA_MAX_AGE_S = 3000

WAKE_FIELDS = {
    "t": "t", "aw": "awake_ms", "wc": "wake_count", "cc": "crash_count", "bc": "brownout_count",
    "hm": "heap_min", "rf": "refresh_ms", "bv": "battery_mv", "sv": "solar_mv",
    "tc": "chip_temp_dc", "hc": "http_code", "si": "sync_in_s", "da": "time_since_last_update_s",
    "dr": "display_result", "dm": "display_mode", "sy": "sync_result", "rr": "reset_reason",
    "lc": "last_crash_reason", "ot": "ota_state",
}
LTE_FIELDS = {
    "wk": "lte_wake_ms", "rg": "lte_register_ms", "cl": "lte_cell_ms", "pd": "lte_pdp_ms", "ht": "lte_http_ms",
    "tt": "lte_total_ms",
    "cb": "lte_cold_boot", "psm": "lte_psm", "rssi": "lte_rssi", "ber": "lte_ber", "rsrp": "lte_rsrp",
    "rsrq": "lte_rsrq", "sinr": "lte_sinr", "band": "lte_band", "cell": "lte_cell", "tac": "lte_tac",
    "op": "lte_operator", "mv": "modem_mv", "tx": "lte_bytes_tx", "rx": "lte_bytes_rx",
    "fb": "sync_failures_before", "fr": "lte_forced_resets", "hd": "lte_hard_reset", "hr": "lte_hard_resets",
}
OTA_FIELDS = {"wf": "ota_wifi_ms", "ws": "ota_wifi_rssi", "er": "ota_err", "dm": "ota_download_ms", "kb": "ota_kb"}
BUS_WIFI_FIELDS = {"ms": "bus_scan_ms", "at": "bus_scan_at_ms", "n": "wifi_networks"}
# The firmware sends at most 4 buses per scan; anything far past that isn't a board
MAX_BUSES_PER_SCAN = 16
BUS_ID_BAD_CHARS = re.compile(r"[^\x20-\x7e]")
STRING_FIELDS = {"lte_cell", "lte_tac", "lte_operator"}  # kept in busboard.db, not sent to Grafana
# Values telemetry enums take, for the dashboard
SYNC_RESULTS = {0: "no sync", 1: "ok", 2: "modem dead", 3: "no network", 4: "no data connection",
                5: "http failed", 6: "bad response", 7: "no SIM"}
DISPLAY_RESULTS = {0: "not attempted", 1: "refreshed", 2: "unchanged", 3: "sync failed", 4: "bad data"}
OTA_STATES = {0: "none", 1: "requested", 2: "downloading", 3: "applied", 4: "failed", 5: "rolled back",
              6: "downloaded"}
OTA_ERRORS = {0: "none", 1: "no known WiFi", 2: "WiFi join failed", 3: "connect failed", 4: "HTTP error",
              5: "size mismatch", 6: "sha256 mismatch", 7: "flash write failed", 8: "download timed out",
              9: "wrong hardware", 10: "new image couldn't sync", 11: "new image reset before confirming",
              12: "reset during download"}
# Firmware versions as release-firmware.sh names them (tools/version.sh); also a safe file name
VERSION_RE = re.compile(r"^[A-Za-z0-9._-]{1,31}$")


class BadSync(ValueError):
    """The request body isn't a sync we understand (-> HTTP 400)."""


# ---- records ---------------------------------------------------------------

def expand_wake(raw: dict, device: str, fw: str, received_at: int, fallback_t: int) -> dict:
    """A wake record with full field names, timestamped by the board's clock when plausible."""
    if not isinstance(raw, dict):
        raise BadSync("wake record is not an object")
    row = {"device": device, "fw": fw, "received_at": received_at}
    for short, name in WAKE_FIELDS.items():
        if short in raw:
            row[name] = _num(raw[short], name)
    lte = raw.get("lte")
    if isinstance(lte, dict):
        for short, name in LTE_FIELDS.items():
            if short in lte:
                row[name] = str(lte[short])[:16] if name in STRING_FIELDS else _num(lte[short], name)
    oa = raw.get("oa")
    if isinstance(oa, dict):
        for short, name in OTA_FIELDS.items():
            if short in oa:
                row[name] = _num(oa[short], name)
    bw = raw.get("bw")
    if isinstance(bw, dict):
        for short, name in BUS_WIFI_FIELDS.items():
            if short in bw:
                row[name] = _num(bw[short], name)
        row["bus_sightings"] = _bus_sightings(bw.get("b", []))
        row["bus_seen"] = len(row["bus_sightings"])
    t = row.get("t") or 0
    if not (received_at - MAX_RECORD_AGE_S <= t <= received_at + MAX_RECORD_FUTURE_S):
        row["t"] = fallback_t
        row["t_from_board"] = 0
    else:
        row["t"] = int(t)
        row["t_from_board"] = 1
    row["synced"] = int(row.get("sync_result", 0) != 0)
    return row


def _bus_sightings(b) -> list[dict]:
    """bw.b ([[bus, rssi, channel], ...]) as [{bus, rssi, channel}]."""
    if not isinstance(b, list) or len(b) > MAX_BUSES_PER_SCAN:
        raise BadSync("bw.b is not a list of buses")
    out = []
    for s in b:
        if not (isinstance(s, list) and len(s) == 3 and isinstance(s[0], str)):
            raise BadSync("bad bus sighting")
        bus = BUS_ID_BAD_CHARS.sub("?", s[0].strip())[:16]
        if not bus:
            continue  # a network called just "Metro "
        out.append({"bus": bus, "rssi": int(_num(s[1], "bus rssi")),
                    "channel": int(_num(s[2], "bus channel"))})
    return out


def sighting_rows(row: dict, stop: str) -> list[dict]:
    """The buses seen in one expanded wake record, for store.record_sightings. Timed by when the scan
    ended: the record's time is when the wake-up booted, and bus_scan_at_ms is counted from boot."""
    t = int(row["t"]) + int(row.get("bus_scan_at_ms") or 0) // 1000
    return [{"device": row["device"], "stop_code": stop, "t": t, "bus": s["bus"], "rssi": s["rssi"],
             "channel": s["channel"], "received_at": row["received_at"], "t_from_board": row["t_from_board"]}
            for s in row.get("bus_sightings", [])]


def _num(v, name: str):
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (int, float)):
        return v
    raise BadSync(f"{name} is not a number")


def wake_rows(body: dict, received_at: int, device: str | None = None) -> list[dict]:
    """Every wake record in a sync body, expanded. Records without a usable time are spread one
    second apart just before received_at, so their order survives. device: the board the sync came
    from (its URL); the body's own "device" field is optional."""
    if not isinstance(body, dict) or body.get("v") != SYNC_VERSION:
        raise BadSync("not a v1 sync")
    device = device or str(body.get("device", ""))
    fw = str(body.get("fw", "unknown"))[:40]
    wakes = body.get("wakes", [])
    if not isinstance(wakes, list):
        raise BadSync("wakes is not a list")
    if len(wakes) > MAX_WAKES_PER_SYNC:
        raise BadSync(f"too many wake records ({len(wakes)})")
    n = len(wakes)
    return [expand_wake(w, device, fw, received_at, received_at - (n - 1 - i)) for i, w in enumerate(wakes)]


# ---- Influx line protocol ------------------------------------------------------

def _tag(v) -> str:
    return str(v).replace("\\", "\\\\").replace(" ", "\\ ").replace(",", "\\,").replace("=", "\\=")


def _fields(items: list[tuple[str, object]]) -> str:
    parts = []
    for k, v in items:
        if v is None:
            continue
        if isinstance(v, float):
            parts.append(f"{k}={v:.3f}")
        elif isinstance(v, int):
            parts.append(f"{k}={v}i")
        else:
            s = str(v).replace("\\", "\\\\").replace('"', '\\"')
            parts.append(f'{k}="{s}"')
    return ",".join(parts)


def influx_lines(row: dict) -> list[str]:
    """One `diagnostics` point per wake-up, tagged with the device and firmware."""
    ts = int(row["t"]) * 1_000_000_000
    tags = f"device={_tag(row['device'])},fw={_tag(row.get('fw', 'unknown'))}"
    # The firmware sends 0 for signal readings it couldn't get (e.g. a sync that never got a data
    # connection); leave them out rather than chart a perfect 0 dBm. SINR 0 is a real reading, so
    # it goes with RSRP: both come from the same +CPSI? reply.
    unknown = set()
    if row.get("lte_rssi") == 0:
        unknown.add("lte_rssi")
    if row.get("lte_rsrp") == 0:
        unknown |= {"lte_rsrp", "lte_rsrq", "lte_sinr"}
    g = lambda name, default=None: None if name in unknown else row.get(name, default)  # noqa: E731
    diag = [
        ("solar_v", g("solar_mv", 0) / 1000), ("battery_v", g("battery_mv", 0) / 1000),
        ("chip_temp_c", g("chip_temp_dc", 0) / 10),
        ("display_mode", g("display_mode")), ("display_result", g("display_result")),
        ("reset_reason", g("reset_reason")), ("time_since_last_update_s", g("time_since_last_update_s")),
        ("heap_min", g("heap_min")), ("refresh_ms", g("refresh_ms")),
        ("awake_ms", g("awake_ms")), ("http_code", g("http_code")), ("wake_count", g("wake_count")),
        ("crash_count", g("crash_count")), ("brownout_count", g("brownout_count")),
        ("last_crash_reason", g("last_crash_reason")), ("synced", g("synced")), ("sync_result", g("sync_result")),
        ("sync_in_s", g("sync_in_s")), ("ota_state", g("ota_state")), ("t_from_board", g("t_from_board")),
    ]
    diag += [(name, g(name)) for name in LTE_FIELDS.values() if name not in STRING_FIELDS and name != "modem_mv"]
    diag += [(name, g(name)) for name in OTA_FIELDS.values()]
    diag += [(name, g(name)) for name in ("bus_scan_ms", "wifi_networks", "bus_seen")]
    if g("modem_mv") is not None:
        diag.append(("modem_v", g("modem_mv") / 1000))
    diag = [(k, int(v) if isinstance(v, float) and k not in ("solar_v", "battery_v", "chip_temp_c", "modem_v") else v)
            for k, v in diag]
    return [f"diagnostics,{tags} {_fields(diag)} {ts}"]


def board_status_line(device: str, now: float, in_service: bool, overdue: bool, last_sync_age_s: float | None) -> str:
    """The server's own view of one board, pushed every minute (board_status in Grafana, which alerts on
    `overdue`). Unlike `diagnostics` it keeps coming while the board is silent, and stops only with the server."""
    fields = [("in_service", int(in_service)), ("overdue", int(overdue)),
              ("last_sync_age_s", None if last_sync_age_s is None else int(last_sync_age_s))]
    return f"board_status,device={_tag(device)} {_fields(fields)} {int(now) * 1_000_000_000}"


class GrafanaForwarder:
    """Pushes line-protocol batches to Grafana Cloud from a background thread, so a board's sync
    never waits on Grafana. One retry per batch, unless Grafana refused it (4xx: retrying the same
    batch can't help); a batch that still fails is dropped and counted."""

    def __init__(self, url: str, user: str, token: str, timeout_s: int = 10, on_error=None):
        self.url, self.auth, self.timeout_s = url, (user, token), timeout_s
        self.on_error = on_error  # called with the error message, or None when pushes recover
        self.queue: queue.Queue[list[str]] = queue.Queue(maxsize=1000)
        self.last_ok: float | None = None
        self.last_error: str | None = None
        self.sent_points = 0
        self.dropped_batches = 0
        self.skipped_old = 0  # records too old for Grafana (still in busboard.db), see BoardRegistry.ingest
        self._thread = threading.Thread(target=self._run, name="grafana", daemon=True)
        self._thread.start()

    def push(self, lines: list[str]) -> None:
        if not lines:
            return
        try:
            self.queue.put_nowait(lines)
        except queue.Full:
            self.dropped_batches += 1

    @property
    def queued(self) -> int:
        return self.queue.qsize()

    def _run(self):
        while True:
            lines = self.queue.get()
            result = self._send(lines)
            if result == "retry":
                time.sleep(2)
                result = self._send(lines)
            if result != "ok":
                self.dropped_batches += 1

    def _send(self, lines: list[str]) -> str:
        """Returns "ok", "retry" (worth another try) or "refused" (Grafana said no: a 4xx)."""
        try:
            resp = httpx.post(self.url, content="\n".join(lines).encode(), auth=self.auth,
                              headers={"Content-Type": "text/plain"}, timeout=self.timeout_s)
        except Exception as e:
            self._failed(f"{type(e).__name__}: {e}")
            return "retry"
        if resp.status_code >= 300:
            self._failed(f"HTTP {resp.status_code}: {resp.text.strip()[:200]}")
            return "refused" if 400 <= resp.status_code < 500 else "retry"
        if self.last_error is not None and self.on_error:
            self.on_error(None)
        self.last_error = None
        self.last_ok = time.time()
        self.sent_points += len(lines)
        return "ok"

    def _failed(self, err: str) -> None:
        if err != self.last_error:
            log.warning("grafana push failed: %s", err)
            if self.on_error:
                self.on_error(err)
        self.last_error = err

    def status(self) -> dict:
        now = time.time()
        return {"last_ok_age_s": round(now - self.last_ok) if self.last_ok else None, "error": self.last_error,
                "sent_points": self.sent_points, "dropped_batches": self.dropped_batches,
                "skipped_old": self.skipped_old, "queued": self.queued}


# ---- the boards ----------------------------------------------------------------

class BoardState:
    """What we last heard from one board (in memory; the rows are in the store)."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.last_sync_at: float | None = None
        self.syncs = 0
        self.fw: str | None = None
        self.hw: str | None = None
        self.mode: int | None = None
        self.modem: dict | None = None
        self.ota: dict | None = None         # {ver, st, err, n} as the board last reported it
        self.ota_blocked: str | None = None  # why the wanted firmware isn't being offered, see ota_offer()
        self.last_wakes = 0
        self.last_ctl: dict | None = None
        self.last_request_bytes = 0
        self.dropped = 0

    def check_token(self, token: str | None) -> bool:
        return bool(self.cfg.token) and token is not None and hmac.compare_digest(self.cfg.token, token)


class BoardRegistry:
    def __init__(self, cfg, store, events, grafana: GrafanaForwarder | None):
        self.cfg = cfg
        self.store = store
        self.events = events
        self.grafana = grafana
        self.boards = {name: BoardState(b) for name, b in cfg.boards.items()}
        self.firmware_dir = Path(cfg.data_dir) / "firmware"

    def get(self, device: str) -> BoardState | None:
        return self.boards.get(device)

    def ingest(self, device: str, body: dict, received_at: int) -> list[dict]:
        """Store (and forward) the wake records of one sync; returns the expanded rows."""
        board = self.boards[device]
        rows = wake_rows(body, received_at, device)
        new = self.store.record_telemetry(rows)  # re-sent records aren't stored or forwarded twice
        self.store.record_sightings([s for r in new for s in sighting_rows(r, board.cfg.stop)])
        if self.grafana:
            fresh = [r for r in new if received_at - r["t"] <= GRAFANA_MAX_AGE_S]
            self.grafana.skipped_old += len(new) - len(fresh)
            self.grafana.push([line for r in fresh for line in influx_lines(r)])
        board.last_sync_at = received_at
        board.syncs += 1
        fw = str(body.get("fw", "unknown"))[:40]
        if board.fw is not None and fw != board.fw and fw == board.cfg.fw:
            self.events.write("ota_applied", device=device, fw=fw, previous=board.fw)
        board.fw = fw
        board.hw = str(body["hw"])[:40] if body.get("hw") else None
        board.mode = body.get("mode")
        board.last_wakes = len(rows)
        ota = _reported_ota(body.get("ota"))
        if ota != board.ota and ota is not None:
            self.events.write("board_ota", device=device, **ota, state=OTA_STATES.get(ota["st"], "?"),
                              error=OTA_ERRORS.get(ota["err"], "?"))
        board.ota = ota
        if isinstance(body.get("modem"), dict):
            board.modem = {k: str(v)[:40] for k, v in body["modem"].items()}
            self.events.write("board_identity", device=device, fw=board.fw, modem=board.modem)
        if body.get("dropped"):
            board.dropped += 1
            self.events.write("board_dropped_records", device=device)
        return rows

    def sync_interval(self, payload: dict | None, now: int) -> int:
        """Seconds until a board with this payload should sync again: the idle interval when no bus
        is due within boards_idle_lookahead_s."""
        deps = (payload or {}).get("deps") or []
        upcoming = [d["t"] for d in deps if d.get("t", 0) >= now]
        if not upcoming or upcoming[0] - now > self.cfg.boards_idle_lookahead_s:
            return self.cfg.boards_idle_sync_interval_s
        return self.cfg.boards_default_sync_interval_s

    def control(self, device: str, payload: dict | None, now: int) -> dict:
        """The ctl block for a sync response (remembered as what the board was last told)."""
        board = self.boards[device]
        ctl = {"sync_in": self.sync_interval(payload, now), "ota": self.ota_offer(device, now),
               "bus_scan": board.cfg.bus_scan}
        board.last_ctl = ctl
        return ctl

    # ---- firmware updates (docs/ota.md)
    def firmware_meta(self, device: str, ver: str) -> dict | None:
        """The uploaded image's {ver, hw, sha256, size, ...}, or None if it isn't (fully) uploaded."""
        if not VERSION_RE.match(ver or ""):
            return None
        meta_path = self.firmware_dir / device / f"{ver}.json"
        try:
            meta = json.loads(meta_path.read_text())
            size = (self.firmware_dir / device / f"{ver}.bin").stat().st_size
        except (OSError, ValueError):
            return None
        if not isinstance(meta, dict) or meta.get("size") != size or not meta.get("sha256"):
            return None
        return meta

    def firmware_path(self, device: str, ver: str) -> Path | None:
        if self.firmware_meta(device, ver) is None:
            return None
        return self.firmware_dir / device / f"{ver}.bin"

    def ota_offer(self, device: str, now: int) -> dict | None:
        """ctl.ota for this board: offered when it should run other firmware, the image is uploaded and
        built for its hardware, and the window (ota_until) is open. Otherwise None, with the reason in
        board.ota_blocked."""
        board = self.boards[device]
        wanted = board.cfg.fw
        board.ota_blocked = None
        if not wanted or not board.fw or board.fw == wanted:
            return None
        meta = self.firmware_meta(device, wanted)
        if meta is None:
            board.ota_blocked = "its image isn't uploaded (tools/release-firmware.sh)"
        elif board.cfg.ota_until is None:
            board.ota_blocked = "ota_until isn't set"
        elif now >= board.cfg.ota_until:
            board.ota_blocked = "its ota_until has passed"
        elif not board.hw:
            board.ota_blocked = "the board doesn't report its hardware"
        elif meta.get("hw") != board.hw:
            board.ota_blocked = f"the image is built for {meta.get('hw')}, the board is {board.hw}"
        if board.ota_blocked:
            return None
        return {"ver": wanted, "hw": meta["hw"], "url": f"/v1/boards/{device}/firmware/{wanted}.bin",
                "sha256": meta["sha256"], "size": meta["size"], "until": board.cfg.ota_until}

    def ota_problems(self, now: int) -> list[str]:
        out = []
        for name, b in self.boards.items():
            wanted = b.cfg.fw
            if not wanted or not b.fw or b.fw == wanted:
                continue
            self.ota_offer(name, now)  # refreshes b.ota_blocked (e.g. the window closed since the last sync)
            if b.ota and b.ota["ver"] == wanted and b.ota["st"] in (4, 5):
                out.append(f"Board {name} {'rolled back from' if b.ota['st'] == 5 else 'gave up on'} firmware "
                           f"{wanted}: {OTA_ERRORS.get(b.ota['err'], b.ota['err'])}.")
            elif b.ota_blocked:
                out.append(f"Board {name} should run firmware {wanted}, but {b.ota_blocked}.")
        return out

    def status(self, now: float | None = None) -> dict[str, dict]:
        now = now or time.time()
        return {name: {
            "stop": b.cfg.stop, "last_sync_age_s": round(now - b.last_sync_at) if b.last_sync_at else None,
            "syncs": b.syncs, "fw": b.fw, "hw": b.hw, "wanted_fw": b.cfg.fw or None, "mode": b.mode,
            "modem": public_modem(b.modem), "ota": b.ota, "ota_blocked": b.ota_blocked, "ota_until": b.cfg.ota_until,
            "last_wakes": b.last_wakes, "last_ctl": b.last_ctl, "dropped": b.dropped, "alert": b.cfg.alert,
        } for name, b in self.boards.items()}


def public_modem(modem: dict | None) -> dict | None:
    """The modem's identity for the status page and /health, which anyone can read: the IMEI and the
    SIM's ICCID cut to their last 4 digits (the full values are in the event log on disk)."""
    if not modem:
        return modem
    return {k: f"…{v[-4:]}" if k in ("imei", "iccid") and len(v) > 4 else v for k, v in modem.items()}


def _reported_ota(v) -> dict | None:
    """The sync body's ota field as {ver, st, err, n}."""
    if not v or not isinstance(v, dict):
        return None

    def i(key):
        x = v.get(key, 0)
        return int(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else 0
    return {"ver": str(v.get("ver", ""))[:31], "st": i("st"), "err": i("err"), "n": i("n")}
