"""Smoke test of the analyzer window (only with the gui dependency group: uv run --group gui pytest)."""
import datetime as dt
import os

import pytest

pytest.importorskip("PySide6")
pytest.importorskip("pyqtgraph")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6 import QtCore, QtWidgets  # noqa: E402

from busboard import passes as P  # noqa: E402
from test_passes import make_data_dir  # noqa: E402


@pytest.fixture
def window(tmp_path, monkeypatch):
    from busboard import sightings_gui as G
    monkeypatch.setattr(QtCore, "QSettings", lambda *a: _Settings())  # leave the user's saved settings alone
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    make_data_dir(tmp_path)
    w = G.MainWindow(tmp_path)
    yield w, app, G, tmp_path
    w.close()


class _Settings(dict):
    def value(self, key, default=None):
        return self.get(key, default)

    def setValue(self, key, value):
        self[key] = value


def test_every_tab_draws_and_the_table_has_the_differences(window):
    w, app, G, data = window
    assert w.device.currentData() == "b1"
    start, end = P.local_day_range(dt.date(2026, 11, 6), dt.date(2026, 11, 6))
    w._loaded(P.load(data, "b1", start, end, stop_code="1117", radius_m=30, statics=w.statics))
    assert len(w.shown) == 1 and w.detail_pass is w.shown[0]
    headers, rows = w._table_rows()
    cells = dict(zip(headers, rows[0]))
    assert cells["Bus"][1] == "1404" and cells["Δ Board (shown)"][1] == "-0:32"
    for i in range(w.tabs.count()):
        w.tabs.setCurrentIndex(i)
        app.processEvents()
    # Every reference and lead redraws without error
    for i in range(w.reference.count()):
        w.reference.setCurrentIndex(i)
    w.lead.setValue(5)
    w.wifi_only.setChecked(False)
    assert w.sum_pred.rowCount() > 0 and w.sum_unmatched.rowCount() == 1
