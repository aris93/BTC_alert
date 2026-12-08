"""The capitulation monitor's v2 fixes (monitor_capitulation.py), each checked against the chat's monitor
(legacy/monitor_chat.py) on real BTCUSDT 1h history in data/ (run fetch_data.py first; skipped when the files
are missing):

  1. an episode is extended only by L4 daily closes, so later capitulations alert again (Dec 2017 - Feb 2018)
  2. an L4 daily close that no intraday check caught still alerts (5 Feb 2026)
  3. after a trigger the daily close did not confirm, no repeat within 24h unless 5% lower (20-21 Nov 2018)
  4. BREAKDOWN is measured from the confirmed daily close, not the intraday trigger price (Jun 2022)
"""
import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from data_io import D  # noqa: E402

pytestmark = pytest.mark.skipif(not ((D / "binance_1h.csv").exists() and (D / "binance_1d.csv").exists()),
                                reason="needs data/binance_1h.csv and data/binance_1d.csv (python fetch_data.py)")


@pytest.fixture(scope="module")
def data():
    import replay_capitulation as replay
    return replay.monitor_daily(D), replay.hourly_bars(D)


def _alerts(data, start, end, chat=False):
    """(time, kind, price, text) of every alert the monitor sends on 1h bars in [start, end)."""
    import replay_capitulation as replay
    from legacy import load_chat_monitor
    daily, h1 = data
    bars = h1[(h1.ts >= pd.Timestamp(start, tz="UTC")) & (h1.ts < pd.Timestamp(end, tz="UTC"))].reset_index(drop=True)
    _, alerts, _ = replay.run_replay(bars, daily, max_daily=400, mon=load_chat_monitor() if chat else None)
    return [(pd.Timestamp(a["time"].replace(" UTC", "")), a["kind"], a["price"], a["msg"][1]) for a in alerts]


def _caps(alerts):
    return [a for a in alerts if a[1] == "CAPITULATION"]


def test_later_capitulations_alert_again(data):
    v2 = _caps(_alerts(data, "2017-12-01", "2018-02-20"))
    chat = _caps(_alerts(data, "2017-12-01", "2018-02-20", chat=True))
    assert {"2017-12-22", "2018-01-16", "2018-02-05"} <= {t.date().isoformat() for t, *_ in v2}
    assert len(chat) == 1          # one episode from 10 Dec, kept alive by intraday readings, swallowed all three


def test_daily_close_capitulation_is_not_missed(data):
    v2 = _caps(_alerts(data, "2026-01-20", "2026-02-15"))
    chat = _caps(_alerts(data, "2026-01-20", "2026-02-15", chat=True))
    assert any("on the daily close: 2026-02-05" in text for *_, text in v2)
    assert chat == []


def test_no_repeat_trigger_within_24h(data, monkeypatch):
    import monitor_capitulation as monitor
    al = _alerts(data, "2018-11-10", "2018-11-24")
    assert len(_caps(al)) == 1 and "CLOSE-NOT-CONFIRMED" in [k for _, k, *_ in al]
    monkeypatch.setitem(monitor.P, "retrigger", 1.0)     # guard off: the 01:00 re-trigger comes back
    assert len(_caps(_alerts(data, "2018-11-10", "2018-11-24"))) == 2


def test_breakdown_measured_from_confirmed_close(data):
    al = _alerts(data, "2022-06-01", "2022-06-25")
    cap = _caps(al)[0]
    close = float(data[0][pd.Timestamp("2022-06-13")])
    bd = [a for a in al if a[1] == "BREAKDOWN"]
    assert cap[0].date().isoformat() == "2022-06-13" and cap[2] > close
    assert bd and bd[0][2] <= close * 0.85 < cap[2] * 0.85 and "confirmed capitulation close" in bd[0][3]
