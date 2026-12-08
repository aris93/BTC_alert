"""Parity: the capitulation monitor's stdlib features/levels == pandas research features/rules on the full
history (snapshot)."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from data_io import load_daily, SNAPSHOT  # noqa: E402
from capdetect import daily_features, Rule  # noqa: E402
import monitor_capitulation as M  # noqa: E402


def test_parity(monkeypatch):
    df = load_daily(SNAPSHOT)
    c = df.close
    f = daily_features(c, df.volume_usd)
    closes = c.tolist()
    B = Rule(dd=-0.20, r7=None, r3=-0.20, rsi=None, vz=None)
    A = Rule(dd=-0.20, r7=-0.10, r3=-0.15, rsi=None, vz=None)
    mB, mA = B.mask(f).to_numpy(), A.mask(f).to_numpy()
    dd, r3, r7, rsi = (f[k].to_numpy() for k in ("dd90", "r3", "r7", "rsi14"))
    rsi_all = M.wilder_rsi(closes)                 # the monitor's RSI recursion, checked once on the full series
    # features() recomputes RSI over the whole prefix every call (O(n^2) over 5,887 days); stub it inside the loop
    monkeypatch.setattr(M, "wilder_rsi", lambda cl, n=14: [None] * len(cl))
    bad = checked = 0
    for t in range(100, len(closes)):
        mf = M.features(closes[: t + 1])
        bad += abs(mf["dd90"] - dd[t]) > 1e-9
        bad += abs(mf["r3"] - r3[t]) > 1e-9
        bad += abs(mf["r7"] - r7[t]) > 1e-9
        bad += abs(rsi_all[t] - rsi[t]) > 1e-6
        lvl = M.level_of(mf)
        bad += (lvl == 4) != bool(mB[t])
        bad += (lvl >= 3) != bool(mA[t] or mB[t])  # L3 = flush rule A (L4 supersedes)
        checked += 1
    print(f"checked {checked} days, mismatches {bad}")
    assert checked == 5887 and bad == 0
