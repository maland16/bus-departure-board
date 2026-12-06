"""Desktop analyzer for the boards' bus WiFi sightings: when did the board, GP Metro, GPS and WiFi each say
a bus got to the stop? The data comes from passes.py.

Run (from server/):  uv run --group gui python -m busboard.sightings_gui [data-vps]

"Sync from VPS" copies the server's data dir here with rsync (no --delete), like the README's analysis
loop; the SSH key must be loaded (ssh-add) first. Every difference shown is source - reference: > 0 means
that source said later than the reference event.
"""

from __future__ import annotations

import bisect
import csv
import datetime as dt
import os
import sys
from pathlib import Path

import numpy as np
import pyqtgraph as pg
from PySide6 import QtCore, QtGui, QtWidgets
from PySide6.QtCore import Qt

from . import passes as P

# Series colours: the reference palette's categorical slots, each with its own marker as well
COLOR = {
    "board": "#257de0", "metro": "#f47230", "gps": "#00b894", "wifi": "#6a4ce2", "observed": "#008a17",
    "server": "#84b9f3", "sched": "#8a8a8a", "grid": "#e4e4e4", "text": "#444444", "muted": "#9c9c9c",
}
SYMBOL = {"board": "s", "metro": "t", "gps": "o", "wifi": "d", "observed": "star", "sched": "x", "server": "+"}

# What can be compared against the reference: (key, label, colour/symbol family)
COMPARE = [
    ("board", "Board (shown)", "board"),
    ("metro", "GP Metro", "metro"),
    ("server", "Server", "server"),
    ("sched", "Schedule", "sched"),
    ("observed", "Observed departure", "observed"),
    ("gps_arrival", "GPS arrival", "gps"),
    ("gps_closest", "GPS closest", "gps"),
    ("gps_departure", "GPS departure", "gps"),
    ("wifi_first", "WiFi first", "wifi"),
    ("wifi_peak", "WiFi strongest", "wifi"),
    ("wifi_last", "WiFi last", "wifi"),
]
PREDICTIONS = ("board", "metro", "server", "sched")
COMPARE_HIDDEN = {"server", "gps_closest", "gps_departure", "wifi_peak", "wifi_last"}  # until clicked in the legend
DEFAULT_EXTRA_STOPS = "585,147,148"

pg.setConfigOptions(background="w", foreground=COLOR["text"], antialias=True)


# ---------------------------------------------------------------- formatting

def hms(t: float | None) -> str:
    return "" if t is None else dt.datetime.fromtimestamp(t, P.TZ).strftime("%H:%M:%S")


def day_hm(t: float | None) -> str:
    return "" if t is None else dt.datetime.fromtimestamp(t, P.TZ).strftime("%a %m-%d %H:%M")


def delta(s: float | None) -> str:
    if s is None:
        return ""
    sign = "-" if s < 0 else "+"
    s = abs(round(s))
    return f"{sign}{s // 60}:{s % 60:02d}"


def value_of(p: P.Pass, key: str, ref_t: float | None, lead_s: float) -> float | None:
    """A comparable time for the pass: a prediction source's value at (reference - lead), or an event."""
    if key in PREDICTIONS:
        if key == "sched":
            return p.sched
        when = (ref_t if ref_t is not None else p.anchor) - lead_s
        return p.shown_at(key, when)
    return p.ref(key)


class TimeAxis(pg.AxisItem):
    """Clock times (in the stop's time zone) on whole minutes / quarter hours, for a time on a y axis."""
    STEPS = [10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400]

    def tickValues(self, minVal, maxVal, size):
        span = maxVal - minVal
        if span <= 0:
            return []
        step = next((s for s in self.STEPS if span / s <= max(2.0, size / 45)), self.STEPS[-1])
        off = dt.datetime.fromtimestamp(minVal, P.TZ).utcoffset().total_seconds()
        first = np.ceil((minVal + off) / step) * step - off
        return [(step, list(np.arange(first, maxVal, step)))]

    def tickStrings(self, values, scale, spacing):
        fmt = "%H:%M:%S" if spacing < 60 else "%H:%M"
        return [dt.datetime.fromtimestamp(v, P.TZ).strftime(fmt) for v in values]


def pen(color: str, width: float = 2, style=Qt.SolidLine) -> QtGui.QPen:
    pn = pg.mkPen(color, width=width)
    pn.setStyle(style)
    return pn


def date_plot(title: str = "", left: str = "", left_axis=None) -> pg.PlotWidget:
    axes = {"bottom": pg.DateAxisItem()}
    if left_axis is not None:
        axes["left"] = left_axis
    w = pg.PlotWidget(axisItems=axes, title=title)
    w.showGrid(x=True, y=True, alpha=0.15)
    if left:
        w.setLabel("left", left)
    return w


# ---------------------------------------------------------------- loading in the background

class Loader(QtCore.QThread):
    progressed = QtCore.Signal(int, str)
    loaded = QtCore.Signal(object)
    failed = QtCore.Signal(str)

    def __init__(self, statics: P.StaticCache, **kwargs):
        super().__init__()
        self.statics, self.kwargs = statics, kwargs

    def run(self):
        try:
            an = P.load(statics=self.statics, progress=lambda f, text: self.progressed.emit(int(f * 100), text),
                        **self.kwargs)
            self.loaded.emit(an)
        except Exception as e:  # shown in the window, not lost on stderr
            self.failed.emit(f"{type(e).__name__}: {e}")


# ---------------------------------------------------------------- the window

class MainWindow(QtWidgets.QMainWindow):
    def __init__(self, data_dir: Path | None):
        super().__init__()
        self.setWindowTitle("Bus WiFi sightings")
        self.settings = QtCore.QSettings("busboard", "sightings-gui")
        self.statics = P.StaticCache()
        self.analysis: P.Analysis | None = None
        self.shown: list[P.Pass] = []  # the passes after the filters
        self.loader: Loader | None = None
        self.sync_proc: QtCore.QProcess | None = None

        central = QtWidgets.QWidget()
        self.setCentralWidget(central)
        root = QtWidgets.QVBoxLayout(central)

        # Row 1: data
        row = QtWidgets.QHBoxLayout()
        root.addLayout(row)
        self.data_dir = QtWidgets.QLineEdit(str(data_dir or self.settings.value("data_dir", "data-vps")))
        browse = QtWidgets.QPushButton("Browse…")
        browse.clicked.connect(self.browse)
        self.sync_btn = QtWidgets.QPushButton("Sync from VPS")
        self.sync_btn.setToolTip("rsync -a <host>:busboard/data/ <data dir>/   (no --delete). Needs ssh-add first.")
        self.sync_btn.clicked.connect(self.sync)
        row.addWidget(QtWidgets.QLabel("Data dir"))
        row.addWidget(self.data_dir, 1)
        row.addWidget(browse)
        row.addWidget(self.sync_btn)

        # Row 2: what to load
        row = QtWidgets.QHBoxLayout()
        root.addLayout(row)
        self.device = QtWidgets.QComboBox()
        self.device.setMinimumWidth(220)
        self.extra = QtWidgets.QLineEdit(str(self.settings.value("extra_stops", DEFAULT_EXTRA_STOPS)))
        self.extra.setToolTip("Other stops to load, comma-separated: buses the board hears there get their own passes "
                              "(585 is across the street from 586)")
        self.extra.setMaximumWidth(140)
        today = QtCore.QDate.currentDate()
        self.date_from, self.date_to = QtWidgets.QDateEdit(today.addDays(-2)), QtWidgets.QDateEdit(today)
        for d in (self.date_from, self.date_to):
            d.setCalendarPopup(True)
            d.setDisplayFormat("ddd yyyy-MM-dd")
        self.radius = QtWidgets.QSpinBox()
        self.radius.setRange(5, 300)
        self.radius.setValue(int(self.settings.value("radius_m", 40)))
        self.radius.setSuffix(" m")
        self.radius.setToolTip("GPS arrival/departure: when the bus enters/leaves this radius around the stop")
        load_btn = QtWidgets.QPushButton("Load")
        load_btn.setDefault(True)
        load_btn.clicked.connect(self.load)
        row.addWidget(QtWidgets.QLabel("Board"))
        row.addWidget(self.device)
        row.addWidget(QtWidgets.QLabel("+ stops"))
        row.addWidget(self.extra)
        row.addWidget(QtWidgets.QLabel("From"))
        row.addWidget(self.date_from)
        row.addWidget(QtWidgets.QLabel("to"))
        row.addWidget(self.date_to)
        for label, days in (("Today", (0, 0)), ("Yesterday", (1, 1)), ("Last 7 days", (6, 0))):
            b = QtWidgets.QPushButton(label)
            b.clicked.connect(lambda _=False, d=days: self.quick_range(*d))
            row.addWidget(b)
        row.addWidget(QtWidgets.QLabel("GPS radius"))
        row.addWidget(self.radius)
        row.addWidget(load_btn)
        row.addStretch(1)

        # Row 3: filters and the comparison (no reload)
        row = QtWidgets.QHBoxLayout()
        root.addLayout(row)
        self.stop_filter, self.route_filter = QtWidgets.QComboBox(), QtWidgets.QComboBox()
        self.wifi_only = QtWidgets.QCheckBox("Only passes the board heard")
        self.wifi_only.setChecked(True)
        self.reference = QtWidgets.QComboBox()
        for key, label in P.REFERENCES.items():
            self.reference.addItem(label, key)
        self.reference.setToolTip("Every difference is source - reference: > 0 means the source said later")
        self.lead = QtWidgets.QSpinBox()
        self.lead.setRange(0, 60)
        self.lead.setSuffix(" min before")
        self.lead.setToolTip("Predictions (board, GP Metro, server) are taken as they stood this long before the "
                             "reference event. 0 = what they said when the bus came.")
        for w in (self.stop_filter, self.route_filter, self.reference):
            w.currentIndexChanged.connect(self.refresh)
        self.wifi_only.toggled.connect(self.refresh)
        self.lead.valueChanged.connect(self.refresh)
        row.addWidget(QtWidgets.QLabel("Stop"))
        row.addWidget(self.stop_filter)
        row.addWidget(QtWidgets.QLabel("Route"))
        row.addWidget(self.route_filter)
        row.addWidget(self.wifi_only)
        row.addSpacing(20)
        row.addWidget(QtWidgets.QLabel("Reference"))
        row.addWidget(self.reference)
        row.addWidget(QtWidgets.QLabel("Predictions as of"))
        row.addWidget(self.lead)
        row.addStretch(1)

        # Status
        row = QtWidgets.QHBoxLayout()
        root.addLayout(row)
        self.progress = QtWidgets.QProgressBar()
        self.progress.setMaximumWidth(220)
        self.progress.setVisible(False)
        self.status = QtWidgets.QLabel("Pick a range and press Load.")
        self.status.setWordWrap(True)
        row.addWidget(self.progress)
        row.addWidget(self.status, 1)

        self.tabs = QtWidgets.QTabWidget()
        root.addWidget(self.tabs, 1)
        self._build_timeline()
        self._build_compare()
        self._build_table()
        self._build_detail()
        self._build_summary()

        self.data_dir.editingFinished.connect(self.reload_devices)
        self.reload_devices()
        self.resize(1500, 950)

    # ---------------------------------------------------------------- top bar actions

    def browse(self):
        d = QtWidgets.QFileDialog.getExistingDirectory(self, "Data dir (with busboard.db and archive/)",
                                                       self.data_dir.text())
        if d:
            self.data_dir.setText(d)
            self.reload_devices()

    def reload_devices(self):
        path = Path(self.data_dir.text())
        current = self.device.currentData() or self.settings.value("device", "")
        self.device.clear()
        if not (path / "busboard.db").exists():
            self.status.setText(f"No busboard.db in {path}. Sync from the VPS or pick another data dir.")
            return
        try:
            devs = P.devices(path)
        except Exception as e:
            self.status.setText(f"Could not read {path / 'busboard.db'}: {e}")
            return
        for name, stop in sorted(devs.items()):
            self.device.addItem(f"{name}  (stop {stop or '?'})", name)
        i = self.device.findData(current)
        if i >= 0:
            self.device.setCurrentIndex(i)

    def quick_range(self, back_from: int, back_to: int):
        today = QtCore.QDate.currentDate()
        self.date_from.setDate(today.addDays(-back_from))
        self.date_to.setDate(today.addDays(-back_to))
        self.load()

    def sync(self):
        host = str(self.settings.value("host", "") or os.environ.get("BUSBOARD_HOST", ""))
        host, ok = QtWidgets.QInputDialog.getText(self, "Sync from VPS", "SSH target (user@host):", text=host)
        if not ok or not host.strip():
            return
        host = host.strip()
        self.settings.setValue("host", host)
        dest = Path(self.data_dir.text())
        dest.mkdir(parents=True, exist_ok=True)
        self.sync_btn.setEnabled(False)
        self.status.setText(f"Copying {host}:busboard/data/ to {dest}/ …")
        self.sync_proc = QtCore.QProcess(self)
        self.sync_proc.setProcessChannelMode(QtCore.QProcess.MergedChannels)
        self.sync_proc.finished.connect(self._sync_done)
        # BatchMode: fail at once instead of waiting for a passphrase nobody can type here
        self.sync_proc.start("rsync", ["-a", "--stats", "-e", "ssh -o BatchMode=yes -o ConnectTimeout=15",
                                       f"{host}:busboard/data/", f"{dest}/"])

    def _sync_done(self, code: int, _status):
        out = bytes(self.sync_proc.readAll()).decode(errors="replace")
        self.sync_btn.setEnabled(True)
        if code == 0:
            moved = next((ln for ln in out.splitlines() if ln.startswith("Total transferred file size")), "")
            self.status.setText(f"Synced. {moved}")
            self.reload_devices()
            return
        hint = ""
        if "Permission denied" in out or "passphrase" in out:
            hint = "\n\nThe SSH key isn't loaded: run  ssh-add ~/.ssh/<key>  in a terminal, then sync again."
        QtWidgets.QMessageBox.warning(self, "Sync failed", f"rsync exited with {code}.{hint}\n\n{out[-2000:]}")
        self.status.setText("Sync failed.")

    def load(self):
        if self.loader and self.loader.isRunning():
            return
        device = self.device.currentData()
        if not device:
            self.status.setText("No board to load: check the data dir.")
            return
        first, last = self.date_from.date().toPython(), self.date_to.date().toPython()
        if last < first:
            first, last = last, first
        start, end = P.local_day_range(first, last)
        extra = tuple(s.strip() for s in self.extra.text().split(",") if s.strip())
        for key, value in (("data_dir", self.data_dir.text()), ("device", device),
                           ("extra_stops", self.extra.text()), ("radius_m", self.radius.value())):
            self.settings.setValue(key, value)
        self.progress.setVisible(True)
        self.progress.setValue(0)
        self.loader = Loader(self.statics, data_dir=Path(self.data_dir.text()), device=device, start=start, end=end,
                             extra_stops=extra, radius_m=self.radius.value())
        self.loader.progressed.connect(lambda v, text: (self.progress.setValue(v), self.status.setText(f"Loading: {text}…")))
        self.loader.loaded.connect(self._loaded)
        self.loader.failed.connect(self._failed)
        self.loader.start()

    def _failed(self, err: str):
        self.progress.setVisible(False)
        self.status.setText(f"Load failed: {err}")

    def _loaded(self, an: P.Analysis):
        self.progress.setVisible(False)
        self.analysis = an
        board = an.stops[an.stop_code]
        heard = sum(1 for p in an.passes if p.wifi)
        msg = (f"{an.device} at {board.code} {board.name}: {len(an.passes)} passes "
               f"({heard} heard over WiFi), {len(an.unmatched_wifi)} WiFi visits not on a pass, "
               f"{len(an.syncs)} board syncs, {len(an.scans)} scans.")
        if an.notes:
            msg += "  Note: " + "; ".join(an.notes)
        self.status.setText(msg)
        for combo, values in ((self.stop_filter, [f"{c} {s.name}" for c, s in an.stops.items()]),
                              (self.route_filter, sorted({p.route for p in an.passes}, key=_route_key))):
            keep = combo.currentData()
            combo.blockSignals(True)
            combo.clear()
            combo.addItem("All", None)
            for v in values:
                combo.addItem(v, v.split(" ")[0])
            i = combo.findData(keep)
            combo.setCurrentIndex(i if i >= 0 else 0)
            combo.blockSignals(False)
        self.refresh()

    # ---------------------------------------------------------------- filters

    @property
    def ref_key(self) -> str:
        return self.reference.currentData()

    def refresh(self):
        if not self.analysis:
            return
        stop, route = self.stop_filter.currentData(), self.route_filter.currentData()
        self.shown = [p for p in self.analysis.passes
                      if (stop is None or p.stop_code == stop) and (route is None or p.route == route)
                      and (not self.wifi_only.isChecked() or p.wifi)]
        self._draw_timeline()
        self._draw_compare()
        self._fill_table()
        self._fill_summary()
        if self.shown:
            self.show_detail(self.shown[-1] if self.detail_pass not in self.shown else self.detail_pass)
        else:
            self.show_detail(None)

    # ---------------------------------------------------------------- timeline tab

    def _build_timeline(self):
        w = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(w)
        lay.addWidget(QtWidgets.QLabel(
            "One row per pass. Grey × schedule · blue ■ board and orange ▼ GP Metro, as of the chosen lead · "
            "aqua line GPS arrival→departure (● closest; hollow = from 2-min fixes) · green bar observed departure "
            "window · violet ◆ WiFi sightings, thin violet line from the last scan without the bus to the next. "
            "Click a marker for the pass's detail. Wheel zooms, drag pans (right-drag or the axis for one direction)."))
        self.timeline = date_plot()
        self.timeline.getAxis("left").setWidth(190)
        self.timeline.invertY(True)
        lay.addWidget(self.timeline, 1)
        self.tabs.addTab(w, "Timeline")

    def _scatter(self, plot, xs, ys, passes, kind, label, hollow=False, size=10, tip=None):
        if not xs:
            return
        c = COLOR[kind]
        item = pg.ScatterPlotItem(
            x=xs, y=ys, data=passes, symbol=SYMBOL[kind], size=size, name=label,
            pen=pg.mkPen("w" if not hollow else c, width=1.5 if hollow else 1),
            brush=pg.mkBrush(c if not hollow else "#ffffff00"), hoverable=True,
            hoverPen=pg.mkPen(COLOR["text"], width=2),
            tip=tip or (lambda x, y, data, label=label: f"{label} {hms(x)}\n{_pass_title(data)}"))
        item.sigClicked.connect(lambda _item, points, _ev: points and self.show_detail(points[0].data(), switch=True))
        plot.addItem(item)
        return item

    def _draw_timeline(self):
        pl = self.timeline
        pl.clear()
        if pl.plotItem.legend is None:
            pl.addLegend(offset=(-10, 10), labelTextColor=COLOR["text"], brush=pg.mkBrush("#ffffffdd"))
        pl.plotItem.legend.clear()
        ref, lead = self.ref_key, self.lead.value() * 60
        series = {k: ([], [], []) for k in ("sched", "board", "metro", "gps", "gps_hollow", "wifi")}
        gps_lines, obs_lines, wifi_lines = ([], []), ([], []), ([], [])
        ticks = []
        for i, p in enumerate(self.shown):
            ticks.append((i, f"{_short_day(p.sched)} {p.stop_code} {p.route:>3} {p.vehicle_id or '?'}"))
            r = p.ref(ref)

            def add(kind, t):
                if t is not None:
                    xs, ys, ds = series[kind]
                    xs.append(t)
                    ys.append(i)
                    ds.append(p)
            add("sched", p.sched)
            add("board", value_of(p, "board", r, lead))
            add("metro", value_of(p, "metro", r, lead))
            g = p.gps
            if g and g.method != "none":
                add("gps" if g.resolution == "30 s" and g.method == "radius" else "gps_hollow", g.closest)
                if g.arrival is not None and g.departure is not None and g.departure > g.arrival:
                    gps_lines[0].extend([g.arrival, g.departure])
                    gps_lines[1].extend([i, i])
            if p.observed:
                after, by = p.observed
                obs_lines[0].extend([after if after is not None else by - 30, by])
                obs_lines[1].extend([i + 0.25, i + 0.25])
            for wv in p.wifi:
                for t, _rssi, _ch in wv.sightings:
                    add("wifi", t)
                lo, hi = wv.scan_before or wv.first, wv.scan_after or wv.last
                wifi_lines[0].extend([lo, hi])
                wifi_lines[1].extend([i - 0.25, i - 0.25])
        for (xs, ys), color, width in ((obs_lines, COLOR["observed"], 5), (gps_lines, COLOR["gps"], 3),
                                       (wifi_lines, COLOR["wifi"], 1)):
            if xs:
                pl.addItem(pg.PlotDataItem(xs, ys, connect="pairs", pen=pen(color, width)))
        self._scatter(pl, *series["sched"], "sched", "Schedule", size=8)
        self._scatter(pl, *series["metro"], "metro", "GP Metro")
        self._scatter(pl, *series["board"], "board", "Board (shown)")
        self._scatter(pl, *series["gps"], "gps", "GPS closest")
        self._scatter(pl, *series["gps_hollow"], "gps", "GPS closest (2 min / no radius)", hollow=True)
        self._scatter(pl, *series["wifi"], "wifi", "WiFi sighting", size=9)
        if obs_lines[0]:
            pl.plotItem.legend.addItem(pg.PlotDataItem(pen=pen(COLOR["observed"], 5)), "Observed departure")
        every = max(1, len(ticks) // 40)
        pl.getAxis("left").setTicks([ticks[::every], ticks])
        if ticks:  # start on the last 10 passes: a pass's markers sit within a minute or two of each other
            n = len(ticks)
            pl.setYRange(max(-1, n - 10.5), n, padding=0)
            ts = [p.sched for p in self.shown[max(0, n - 10):]]
            pl.setXRange(min(ts) - 300, max(max(ts) + 900, min(ts) + 3600), padding=0)

    # ---------------------------------------------------------------- compare tab

    def _build_compare(self):
        w = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(w)
        self.compare_note = QtWidgets.QLabel()
        lay.addWidget(self.compare_note)
        self.compare = date_plot(left="source − reference (min)")
        self.compare.addLegend(offset=(-10, 10), labelTextColor=COLOR["text"], brush=pg.mkBrush("#ffffffdd"))
        lay.addWidget(self.compare, 3)
        self.hists = pg.GraphicsLayoutWidget()
        lay.addWidget(self.hists, 2)
        self.tabs.addTab(w, "Compare")

    def _draw_compare(self):
        ref, lead = self.ref_key, self.lead.value() * 60
        self.compare_note.setText(
            f"Each pass's time from every source minus its {P.REFERENCES[ref]} (> 0: that source said later). "
            f"Predictions as they stood {self.lead.value()} min before. Click a legend entry to show or hide a series (some start hidden); "
            "below, the spread of each source (same bins).")
        pl = self.compare
        pl.clear()
        pl.plotItem.legend.clear()
        pl.addItem(pg.InfiniteLine(0, angle=0, pen=pen(COLOR["muted"], 1)))
        diffs: dict[str, list[float]] = {}
        for key, label, kind in COMPARE:
            if key == ref:
                continue
            xs, ys, ds = [], [], []
            for p in self.shown:
                r = p.ref(ref)
                v = value_of(p, key, r, lead)
                if r is None or v is None:
                    continue
                xs.append(r)
                ys.append((v - r) / 60)
                ds.append(p)
            if not xs:
                continue
            diffs[label] = ys
            hollow = key in ("server", "gps_departure", "wifi_last")
            size = 7 if key in ("gps_closest", "wifi_peak") else 10
            item = self._scatter(pl, xs, ys, ds, kind, label, hollow=hollow, size=size,
                                 tip=lambda x, y, data, label=label: f"{label} {delta(y * 60)} (reference {hms(x)})\n"
                                                                     f"{_pass_title(data)}")
            item.setVisible(key not in COMPARE_HIDDEN)
        self.hists.clear()
        if not diffs:
            return
        allv = np.concatenate([np.asarray(v) for v in diffs.values()])
        lo, hi = np.percentile(allv, [1, 99]) if len(allv) > 10 else (allv.min(), allv.max())
        lo, hi = min(lo, -1), max(hi, 1)
        bins = np.linspace(np.floor(lo), np.ceil(hi), 41)
        for n, (key, label, kind) in enumerate([c for c in COMPARE if c[1] in diffs]):
            v = np.asarray(diffs[label])
            counts, edges = np.histogram(np.clip(v, bins[0], bins[-1]), bins=bins)
            med = float(np.median(v))
            hp = self.hists.addPlot(row=n // 5, col=n % 5,
                                    title=f"<span style='color:{COLOR['text']}'>{label}: median {delta(med * 60)}, "
                                          f"n={len(v)}</span>")
            hp.addItem(pg.PlotDataItem(edges, counts, stepMode="center", fillLevel=0, pen=pen(COLOR[kind], 1.5),
                                       brush=pg.mkBrush(COLOR[kind] + "55")))
            hp.addItem(pg.InfiniteLine(0, angle=90, pen=pen(COLOR["muted"], 1)))
            hp.addItem(pg.InfiniteLine(med, angle=90, pen=pen(COLOR["text"], 1, Qt.DashLine)))
            hp.setLabel("bottom", "min")
            hp.setXRange(bins[0], bins[-1], padding=0.02)

    # ---------------------------------------------------------------- passes table

    COLUMNS = [
        # (header, getter(pass, ref_t, lead) -> sort value, formatter)
        ("Scheduled", lambda p, r, l: p.sched, day_hm),
        ("Stop", lambda p, r, l: p.stop_code, str),
        ("Route", lambda p, r, l: p.route, str),
        ("Headsign", lambda p, r, l: p.headsign, str),
        ("Bus", lambda p, r, l: p.vehicle_id or "", str),
        ("Board", lambda p, r, l: value_of(p, "board", r, l), hms),
        ("GP Metro", lambda p, r, l: value_of(p, "metro", r, l), hms),
        ("GPS arrival", lambda p, r, l: p.gps and p.gps.arrival, hms),
        ("GPS closest", lambda p, r, l: p.gps and p.gps.closest, hms),
        ("Closest m", lambda p, r, l: p.gps and p.gps.closest_m, lambda v: f"{v:.0f}"),
        ("GPS departure", lambda p, r, l: p.gps and p.gps.departure, hms),
        ("GPS how", lambda p, r, l: p.gps and f"{p.gps.method} {p.gps.resolution}".strip(), str),
        ("Observed dep.", lambda p, r, l: p.observed_mid, hms),
        ("WiFi first", lambda p, r, l: p.wifi[0].first if p.wifi else None, hms),
        ("WiFi last", lambda p, r, l: p.wifi[0].last if p.wifi else None, hms),
        ("Peak dBm", lambda p, r, l: p.wifi[0].peak[1] if p.wifi else None, str),
        ("Sightings", lambda p, r, l: p.wifi[0].n if p.wifi else None, str),
        ("Heard from m", lambda p, r, l: p.wifi[0].distance_first_m if p.wifi else None, lambda v: f"{v:.0f}"),
    ]

    def _build_table(self):
        w = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(w)
        top = QtWidgets.QHBoxLayout()
        self.table_note = QtWidgets.QLabel()
        export = QtWidgets.QPushButton("Export CSV…")
        export.clicked.connect(self.export_csv)
        top.addWidget(self.table_note, 1)
        top.addWidget(export)
        lay.addLayout(top)
        self.table = QtWidgets.QTableWidget()
        self.table.setSortingEnabled(True)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.itemDoubleClicked.connect(lambda item: self.show_detail(item.data(Qt.UserRole + 1), switch=True))
        self.table.itemSelectionChanged.connect(self._table_selected)
        lay.addWidget(self.table, 1)
        self.tabs.addTab(w, "Passes")

    def _table_rows(self) -> tuple[list[str], list[list[tuple]]]:
        """Headers and, per pass, (sort value, text) cells: the columns, then each source - reference."""
        ref, lead = self.ref_key, self.lead.value() * 60
        deltas = [(k, label) for k, label, _ in COMPARE if k != ref]
        headers = [c[0] for c in self.COLUMNS] + [f"Δ {label}" for _, label in deltas]
        rows = []
        for p in self.shown:
            r = p.ref(ref)
            cells = []
            for _, get, fmt in self.COLUMNS:
                v = get(p, r, lead)
                cells.append((v, "" if v is None or v == "" else fmt(v)))
            for k, _ in deltas:
                v = value_of(p, k, r, lead)
                d = None if v is None or r is None else v - r
                cells.append((d, delta(d)))
            rows.append(cells)
        return headers, rows

    def _fill_table(self):
        headers, rows = self._table_rows()
        self.table_note.setText(f"{len(rows)} passes. Δ columns: source − {P.REFERENCES[self.ref_key]} (m:ss). "
                                "Double-click a row for its detail.")
        self.table.setSortingEnabled(False)
        self.table.clear()
        self.table.setColumnCount(len(headers))
        self.table.setHorizontalHeaderLabels(headers)
        self.table.setRowCount(len(rows))
        for i, (p, cells) in enumerate(zip(self.shown, rows)):
            for j, (v, text) in enumerate(cells):
                item = _SortItem(text, v)
                item.setData(Qt.UserRole + 1, p)
                if j >= len(self.COLUMNS) or isinstance(v, (int, float)):
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.table.setItem(i, j, item)
        self.table.setSortingEnabled(True)
        self.table.resizeColumnsToContents()

    def _table_selected(self):
        items = self.table.selectedItems()
        if items:
            self.show_detail(items[0].data(Qt.UserRole + 1))

    def export_csv(self):
        if not self.shown:
            return
        default = Path(self.data_dir.text()) / f"passes-{self.date_from.date().toString('yyyyMMdd')}.csv"
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export passes", str(default), "CSV (*.csv)")
        if not path:
            return
        headers, rows = self._table_rows()
        ref = self.ref_key
        with open(path, "w", newline="") as f:
            out = csv.writer(f)
            out.writerow(["trip_id", "service_date", "stop_sequence"] + headers + ["reference", "reference_epoch"])
            for p, cells in zip(self.shown, rows):
                out.writerow([p.trip_id, p.service_date, p.stop_sequence] + [text for _, text in cells]
                             + [ref, p.ref(ref) or ""])
        self.status.setText(f"Wrote {len(rows)} passes to {path}")

    # ---------------------------------------------------------------- pass detail

    def _build_detail(self):
        w = QtWidgets.QWidget()
        lay = QtWidgets.QHBoxLayout(w)
        self.detail_text = QtWidgets.QTextBrowser()
        self.detail_text.setMaximumWidth(380)
        lay.addWidget(self.detail_text)
        plots = pg.GraphicsLayoutWidget()
        lay.addWidget(plots, 1)
        self.d_pred = plots.addPlot(row=0, col=0, axisItems={"bottom": pg.DateAxisItem(), "left": TimeAxis("left")},
                                    title="Predicted time at the stop (y), as it stood at each moment (x)")
        self.d_pred.setLabel("left", "predicted")
        self.d_pred.getAxis("left").enableAutoSIPrefix(False)
        self.d_pred.addLegend(offset=(-10, -10), labelTextColor=COLOR["text"], brush=pg.mkBrush("#ffffffdd"))
        self.d_dist = plots.addPlot(row=1, col=0, axisItems={"bottom": pg.DateAxisItem()},
                                    title="GPS distance to the stop")
        self.d_dist.setLabel("left", "m")
        self.d_rssi = plots.addPlot(row=2, col=0, axisItems={"bottom": pg.DateAxisItem()},
                                    title="WiFi signal at the board (grey ticks: scans that didn't hear this bus)")
        self.d_rssi.setLabel("left", "dBm")
        for pl in (self.d_pred, self.d_dist, self.d_rssi):
            pl.showGrid(x=True, y=True, alpha=0.15)
        self.d_dist.setXLink(self.d_pred)
        self.d_rssi.setXLink(self.d_pred)
        plots.ci.layout.setRowStretchFactor(0, 3)
        plots.ci.layout.setRowStretchFactor(1, 2)
        plots.ci.layout.setRowStretchFactor(2, 2)
        self.detail_pass: P.Pass | None = None
        self.tabs.addTab(w, "Pass detail")

    def show_detail(self, p: P.Pass | None, switch: bool = False):
        self.detail_pass = p
        for pl in (self.d_pred, self.d_dist, self.d_rssi):
            pl.clear()
        self.d_pred.legend.clear()
        if p is None:
            self.detail_text.setHtml("<p>No pass selected.</p>")
            return
        if switch:
            self.tabs.setCurrentIndex(3)
        an = self.analysis
        g = p.gps
        events = [("sched", "Schedule", p.sched, Qt.DotLine),
                  ("observed", "Observed departure", p.observed_mid, Qt.DashLine),
                  ("gps", "GPS arrival", g and g.arrival, Qt.SolidLine),
                  ("gps", "GPS departure", g and g.departure, Qt.DashLine),
                  ("wifi", "WiFi first", p.wifi[0].first if p.wifi else None, Qt.SolidLine),
                  ("wifi", "WiFi last", p.wifi[0].last if p.wifi else None, Qt.DashLine)]
        times = [t for _, _, t, _ in events if t is not None]
        lo, hi = min(times) - 1800, max(times) + 300  # the last half hour of predictions

        # Predictions: when made (x) vs predicted time (y); the diagonal is "now"
        pd = self.d_pred
        pd.addItem(pg.PlotDataItem([lo, hi], [lo, hi], pen=pen(COLOR["grid"], 1)))
        if p.server:
            xs, ys = zip(*p.server)
            pd.addItem(pg.PlotDataItem(xs, ys, pen=pen(COLOR["server"], 1.5, Qt.DashLine), name="Server (logged)"))
        if p.board:
            xs, ys = zip(*p.board)
            # what the board showed holds until the next sync
            pd.addItem(pg.PlotDataItem(list(xs) + [min(hi, max(xs) + 360)], list(ys) + [ys[-1]], stepMode="left",
                                       pen=pen(COLOR["board"], 2.5), name="Board (shown since sync)"))
            pd.addItem(pg.ScatterPlotItem(xs, ys, symbol="s", size=8, brush=COLOR["board"], pen="w"))
        if p.metro:
            xs, ys = zip(*p.metro)
            pd.addItem(pg.PlotDataItem(xs, ys, pen=pen(COLOR["metro"], 1.5), symbol="t", symbolSize=8,
                                       symbolBrush=COLOR["metro"], symbolPen="w", name="GP Metro"))
        for kind, label, t, style in events:
            if t is None:
                continue
            line = pen(COLOR[kind], 1.5, style)
            pd.addItem(pg.InfiniteLine(t, angle=0, pen=line))
            pd.legend.addItem(pg.PlotDataItem(pen=line), f"{label} {hms(t)}")
            for pl in (self.d_dist, self.d_rssi):
                if kind in ("gps", "observed", "wifi"):
                    pl.addItem(pg.InfiniteLine(t, angle=90, pen=pen(COLOR[kind], 1, style)))
        pd.setXRange(lo, hi, padding=0.02)
        pd.setYRange(min(times) - 300, max(times) + 300, padding=0)

        # GPS distance
        dd = self.d_dist
        dd.addItem(pg.InfiniteLine(an.radius_m, angle=0, pen=pen(COLOR["muted"], 1, Qt.DotLine)))
        if p.track:
            xs = [t for t, *_ in p.track]
            ds = [d for _, d, *_ in p.track]
            dd.addItem(pg.PlotDataItem(xs, ds, pen=pen(COLOR["gps"], 1.5)))
            brushes = [COLOR["gps"] if src == "log" else "#ffffff" for _, _, _, src, _ in p.track]
            pens = [pg.mkPen(COLOR["gps"] if mine else COLOR["muted"], width=1.5) for *_, mine in p.track]
            dd.addItem(pg.ScatterPlotItem(xs, ds, symbol="o", size=8, brush=brushes, pen=pens, hoverable=True,
                                          tip=lambda x, y, data: f"{hms(x)}  {y:.0f} m"))
            dd.setYRange(0, min(1500, max(ds) + 50))

        # WiFi
        dr = self.d_rssi
        scans = [s for s in an.scans if lo <= s <= hi]
        if scans:
            dr.addItem(pg.ScatterPlotItem(scans, [-96] * len(scans), symbol="|", size=10, pen=COLOR["muted"]))
        for wv in p.wifi:
            xs = [t for t, _, _ in wv.sightings]
            ys = [r for _, r, _ in wv.sightings]
            dr.addItem(pg.ScatterPlotItem(xs, ys, symbol="d", size=11, brush=COLOR["wifi"], pen="w", hoverable=True,
                                          tip=lambda x, y, data: f"{hms(x)}  {y:.0f} dBm"))
        dr.setYRange(-98, -45)

        # Text
        r = p.ref(self.ref_key)
        rows = [("Trip", p.trip_id), ("Service date", p.service_date), ("Stop", f"{p.stop_code} {an.stops[p.stop_code].name} (seq {p.stop_sequence})"),
                ("Bus", p.vehicle_id or "?"), ("Scheduled", day_hm(p.sched))]
        if g:
            rows += [("GPS", f"{g.method}, {g.resolution} fixes" + (", already there at first fix" if g.at_first_fix else "")),
                     ("GPS arrival / departure", f"{hms(g.arrival)} / {hms(g.departure)}"),
                     ("GPS closest", f"{hms(g.closest)}, {g.closest_m:.0f} m" if g.closest_m is not None else "")]
        if p.observed:
            rows.append(("Observed departure", f"{hms(p.observed[0])} – {hms(p.observed[1])}"))
        for wv in p.wifi:
            rows += [("WiFi", f"{wv.n} sighting(s), {hms(wv.first)} – {hms(wv.last)}, peak {wv.peak[1]} dBm at {hms(wv.peak[0])}"),
                     ("Scans around it", f"not heard at {hms(wv.scan_before) or '?'} and {hms(wv.scan_after) or '?'}"),
                     ("Heard from", f"{wv.distance_first_m:.0f} m" if wv.distance_first_m is not None else "?")]
        html = f"<h3>{p.route} {p.headsign}</h3><table cellspacing=4>"
        html += "".join(f"<tr><td><b>{k}</b></td><td>{v}</td></tr>" for k, v in rows)
        html += f"</table><h4>vs {P.REFERENCES[self.ref_key]} ({hms(r) or 'none'})</h4><table cellspacing=4>"
        lead = self.lead.value() * 60
        for key, label, _ in COMPARE:
            if key == self.ref_key:
                continue
            v = value_of(p, key, r, lead)
            html += f"<tr><td>{label}</td><td>{hms(v)}</td><td align=right>{delta(None if v is None or r is None else v - r)}</td></tr>"
        html += ("</table><p style='color:#666'>Board = the server's logged prediction just before each successful "
                 "sync (logged every 2 min, so up to 2 min older than the payload served). Hollow GPS markers: "
                 "2-min archive fixes; grey outline: fixes while on another trip.</p>")
        self.detail_text.setHtml(html)

    # ---------------------------------------------------------------- summary

    def _build_summary(self):
        w = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(w)
        self.summary_note = QtWidgets.QLabel()
        self.summary_note.setWordWrap(True)
        lay.addWidget(self.summary_note)
        split = QtWidgets.QSplitter(Qt.Vertical)
        lay.addWidget(split, 1)
        self.sum_pred = QtWidgets.QTableWidget()
        self.sum_events = QtWidgets.QTableWidget()
        self.sum_unmatched = QtWidgets.QTableWidget()
        for t, title in ((self.sum_pred, "Predictions by how far ahead they were made"),
                         (self.sum_events, "Events vs the reference"),
                         (self.sum_unmatched, "WiFi visits not on a pass of the loaded stops")):
            box = QtWidgets.QGroupBox(title)
            QtWidgets.QVBoxLayout(box).addWidget(t)
            t.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
            t.verticalHeader().setVisible(False)
            split.addWidget(box)
        self.tabs.addTab(w, "Summary")

    def _fill_summary(self):
        ref = self.ref_key
        an = self.analysis
        board_passes = [p for p in an.passes if p.stop_code == an.stop_code and _in_scan_hours(p, an.scans)]
        heard = [p for p in board_passes if p.wifi]
        ranges = sorted(w.distance_first_m for p in self.shown for w in p.wifi if w.distance_first_m is not None)
        self.summary_note.setText(
            f"Over the passes shown ({len(self.shown)}), against {P.REFERENCES[ref]}; differences are source − "
            f"reference (median Δ > 0: the source said later). WiFi heard {len(heard)} of {len(board_passes)} "
            f"passes at {an.stop_code} while the board was scanning"
            + (f"; median distance at first sighting {ranges[len(ranges) // 2]:.0f} m (n={len(ranges)})."
               if ranges else "."))

        def fill(table, headers, rows):
            table.clear()
            table.setColumnCount(len(headers))
            table.setHorizontalHeaderLabels(headers)
            table.setRowCount(len(rows))
            for i, row in enumerate(rows):
                for j, v in enumerate(row):
                    item = QtWidgets.QTableWidgetItem(v)
                    if j:
                        item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                    table.setItem(i, j, item)
            table.resizeColumnsToContents()

        rows = []
        for key in PREDICTIONS:
            for r in P.summarize(self.shown, key, ref):
                if not r["n"]:
                    continue
                rows.append([P.SOURCES[key], f"{r['bucket']} min" if r["bucket"] != "all" else "—", str(r["n"]),
                             delta(r["median_abs_s"]).lstrip("+"), delta(r["bias_s"]),
                             f"{r['over2']:.0%}", f"{r['over5']:.0%}"])
        fill(self.sum_pred, ["Source", "Made ahead", "n", "Median |Δ|", "Median Δ", "> 2 min off", "> 5 min off"], rows)

        rows = []
        for key, label, _ in COMPARE:
            if key in PREDICTIONS or key == ref:
                continue
            d = sorted(p.ref(key) - p.ref(ref) for p in self.shown if p.ref(key) is not None and p.ref(ref) is not None)
            if not d:
                continue
            q = lambda f: d[min(len(d) - 1, int(f * len(d)))]
            rows.append([label, str(len(d)), delta(P.median(d)), delta(P.median(sorted(abs(x) for x in d))).lstrip("+"),
                         delta(q(0.1)), delta(q(0.9))])
        fill(self.sum_events, ["Event", "n", "Median Δ", "Median |Δ|", "10th pct", "90th pct"], rows)

        rows = [[day_hm(v.first)[:-5] + hms(v.first), v.bus, str(v.n), str(v.peak[1]), info.get("route", ""),
                 info.get("headsign", ""), info.get("stop", ""),
                 f"{info['distance_m']:.0f}" if info.get("distance_m") is not None else ""]
                for v, info in an.unmatched_wifi]
        fill(self.sum_unmatched, ["First seen", "Bus", "Sightings", "Peak dBm", "Route", "Headsign",
                                  "Bus's stop (feed)", "Distance m"], rows)


class _SortItem(QtWidgets.QTableWidgetItem):
    """Sorts by the underlying value (times, numbers), blanks last."""

    def __init__(self, text: str, value):
        super().__init__(text)
        self.value = value

    def __lt__(self, other):
        a, b = self.value, getattr(other, "value", None)
        if a is None or a == "":
            return False
        if b is None or b == "":
            return True
        try:
            return a < b
        except TypeError:
            return str(a) < str(b)


def _pass_title(p: P.Pass) -> str:
    return f"{p.route} {p.headsign} · bus {p.vehicle_id or '?'} · stop {p.stop_code} · sched {day_hm(p.sched)}"


def _short_day(t: float) -> str:
    return dt.datetime.fromtimestamp(t, P.TZ).strftime("%m-%d %H:%M")


def _route_key(r: str):
    digits = "".join(c for c in r if c.isdigit())
    return (int(digits) if digits else 999, r)


def _in_scan_hours(p: P.Pass, scans: list[float]) -> bool:
    """Was the board scanning around this pass (a scan within 5 min of it)?"""
    t = p.ref("gps_closest") or p.anchor
    i = bisect.bisect_left(scans, t - 300)
    return i < len(scans) and scans[i] <= t + 300


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv if argv is None else argv
    app = QtWidgets.QApplication(argv)
    data_dir = Path(argv[1]) if len(argv) > 1 else None
    win = MainWindow(data_dir)
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
