"""Parity: the live monitor's rules (monitor.py) == an independent pandas implementation == the research_alts.js
results (crash episode days in 2026, breakout days)."""
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from data_io import load_daily, SNAPSHOT  # noqa: E402
import monitor as M  # noqa: E402
import replay as R  # noqa: E402


def _clusters(days, gap=7):
    out, last = [], None
    for d in map(pd.Timestamp, days):
        if last is None or (d - last).days > gap:
            out.append(str(d.date()))
        last = d
    return out


def test_features_match_pandas(monkeypatch):
    c = load_daily(SNAPSHOT).close.to_numpy()
    # features() recomputes RSI over the whole prefix (O(n^2) on 5,887 days) and the rules don't use it
    monkeypatch.setattr(M, "wilder_rsi", lambda cl, n=14: [None] * len(cl))
    bad = 0
    for t in range(100, len(c)):
        f = M.features(list(c[: t + 1]))
        bad += abs(f["r3"] - (c[t] / c[t - 3] - 1)) > 1e-12
        bad += abs(f["r14"] - (c[t] / c[t - 14] - 1)) > 1e-12
        bad += abs(f["dd90"] - (c[t] / c[max(0, t - 89): t + 1].max() - 1)) > 1e-12
    assert bad == 0


def test_crash_and_breakout_days_match_research():
    x = pd.DataFrame(R.DAILY, columns=["ts", "o", "h", "l", "c", "v", "qv"])
    x.index = pd.to_datetime(x.ts, unit="s")
    crash = (x.c / x.c.shift(3) - 1 <= -.2) | (x.c / x.c.shift(14) - 1 <= -.2)
    first = [d for d in _clusters([str(d.date()) for d in crash[crash].index]) if d >= "2026-01-01"]
    assert first == ["2026-02-05", "2026-06-06", "2026-11-18", "2026-12-04"]
    hi, lo = x.c.shift(1).rolling(21).max(), x.c.shift(1).rolling(21).min()
    pd_bo = ((hi / lo - 1 <= .15) & (x.c > hi * 1.02) & (x.qv >= 1.5 * x.qv.shift(1).rolling(20).mean())
             & (x.c > x.c.rolling(200).mean()))
    pd_days = [str(d.date()) for d in pd_bo[pd_bo].index]
    cl, qv = list(x.c), list(x.qv)
    m_days = [str(x.index[i].date()) for i in range(len(cl)) if M.breakout_at(cl, qv, i)]
    assert m_days == pd_days and _clusters(m_days) == ["2026-08-19", "2026-09-21"]   # same as research_alts.js
