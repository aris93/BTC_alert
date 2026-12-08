"""Shared definitions for BTC capitulation-dip detection.

Every feature is causal: the value on day t uses closes/volumes up to and including t.
Live use: append a provisional row for "now" (current price as close, trailing-24h volume)
and evaluate the same functions, so backtest and monitor share one code path.
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Optional

import numpy as np
import pandas as pd


def rsi_wilder(close: pd.Series, n: int = 14) -> pd.Series:
    d = close.diff()
    au = d.clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    ad = (-d).clip(lower=0).ewm(alpha=1 / n, adjust=False, min_periods=n).mean()
    return 100 - 100 / (1 + au / ad)


def daily_features(close: pd.Series, volume_usd: pd.Series) -> pd.DataFrame:
    """close/volume_usd indexed by UTC date (one row per day)."""
    c = close.astype(float)
    lv = np.log(volume_usd.astype(float).clip(lower=1.0))
    f = pd.DataFrame(index=c.index)
    f["close"] = c
    f["dd90"] = c / c.rolling(90, min_periods=30).max() - 1
    f["dd365"] = c / c.rolling(365, min_periods=90).max() - 1
    for k in (1, 3, 7, 14, 30):
        f[f"r{k}"] = c / c.shift(k) - 1
    f["rsi14"] = rsi_wilder(c, 14)
    # volume z-score of today vs the PRIOR 30 days (today excluded from the baseline)
    mu = lv.shift(1).rolling(30, min_periods=20).mean()
    sd = lv.shift(1).rolling(30, min_periods=20).std()
    f["vz"] = (lv - mu) / sd
    f["vz3"] = f["vz"].rolling(3, min_periods=1).max()  # climax volume within last 3 days
    lr = np.log(c).diff()
    f["rvr"] = lr.rolling(7).std() / lr.rolling(90, min_periods=60).std()
    f["ma200"] = c / c.rolling(200, min_periods=150).mean() - 1
    f["wma200"] = c / c.rolling(1400, min_periods=1000).mean() - 1  # ~200-week MA
    return f


@dataclass(frozen=True)
class Rule:
    """Capitulation = deep drawdown AND fast crash AND oversold AND climax volume.
    None disables a condition."""
    dd: float = -0.25            # dd90 <= dd
    r7: Optional[float] = -0.15  # 7-day return <= r7
    r3: Optional[float] = None   # 3-day return <= r3
    rsi: Optional[float] = 25.0  # RSI14 <= rsi
    vz: Optional[float] = 2.0    # max volume z-score over last 3 days >= vz

    def conditions(self, f: pd.DataFrame) -> pd.DataFrame:
        out = pd.DataFrame(index=f.index)
        out["depth"] = f["dd90"] <= self.dd
        out["speed"] = f["r7"] <= self.r7 if self.r7 is not None else True
        out["flush"] = f["r3"] <= self.r3 if self.r3 is not None else True
        out["oversold"] = f["rsi14"] <= self.rsi if self.rsi is not None else True
        out["volume"] = f["vz3"] >= self.vz if self.vz is not None else True
        return out

    def mask(self, f: pd.DataFrame) -> pd.Series:
        return self.conditions(f).all(axis=1)

    def label(self) -> str:
        p = [f"dd90<={self.dd:.0%}"]
        if self.r7 is not None:
            p.append(f"r7<={self.r7:.0%}")
        if self.r3 is not None:
            p.append(f"r3<={self.r3:.0%}")
        if self.rsi is not None:
            p.append(f"RSI<={self.rsi:g}")
        if self.vz is not None:
            p.append(f"volZ>={self.vz:g}")
        return " & ".join(p)

    def to_dict(self) -> dict:
        return asdict(self)


def episodes(mask: pd.Series, gap_days: int = 14) -> list:
    """First signal day of each cluster; a new episode needs >= gap_days without a signal."""
    days = mask.index[mask.fillna(False).astype(bool)]
    out, last = [], None
    for d in days:
        if last is None or (d - last).days > gap_days:
            out.append(d)
        last = d
    return out


def barrier(path: np.ndarray, up: float, down: float) -> str:
    """path = closes after entry divided by entry close. First barrier touched."""
    for x in path:
        if x >= 1 + up:
            return "up"
        if x <= 1 - down:
            return "down"
    return "none"


def forward_outcomes(close: pd.Series, entry, horizons=(7, 14, 30, 60, 90),
                     barriers=((0.10, 0.10), (0.15, 0.15), (0.20, 0.15)), bar_h: int = 45) -> dict:
    i = close.index.get_loc(entry)
    c0 = close.iloc[i]
    fut = close.iloc[i + 1:]
    o = {"entry": entry, "entry_close": c0, "fwd_days_avail": len(fut)}
    for h in horizons:
        w = fut.iloc[:h]
        full = len(w) == h
        o[f"ret{h}"] = (w.iloc[-1] / c0 - 1) if full else np.nan
        o[f"maxup{h}"] = (w.max() / c0 - 1) if len(w) else np.nan
        o[f"mae{h}"] = (w.min() / c0 - 1) if len(w) else np.nan
        o[f"full{h}"] = full
    w = fut.iloc[:bar_h].to_numpy() / c0
    for up, dn in barriers:
        r = barrier(w, up, dn)
        if r == "none" and len(w) < bar_h:
            r = "censored"
        o[f"bar_{int(up*100)}_{int(dn*100)}"] = r
    w90 = fut.iloc[:90]
    o["low90"] = (w90.min() / c0 - 1) if len(w90) else np.nan
    o["days_to_low90"] = int(np.argmin(w90.to_numpy()) + 1) if len(w90) else np.nan
    return o


def wilson(k: int, n: int, z: float = 1.96) -> tuple:
    if n == 0:
        return (np.nan, np.nan)
    p = k / n
    den = 1 + z * z / n
    c = (p + z * z / (2 * n)) / den
    h = z * np.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / den
    return (c - h, c + h)


# ---------------------------------------------------------------- live escalation
def escalation_level(row: pd.Series, rule: Rule) -> tuple:
    """0 calm(4h) / 1 watch(2h) / 2 armed(1h) / 3 trigger-zone(30m) / 4 capitulation(15m).
    Proximity of each condition measured as fraction of its threshold."""
    def frac(val, thr, higher_is_closer=False):
        if thr is None or pd.isna(val):
            return 1.0
        return (val / thr) if not higher_is_closer else (val / thr)
    prox = {
        "depth": frac(row["dd90"], rule.dd),
        "speed": frac(row["r7"], rule.r7),
        "oversold": (100 - row["rsi14"]) / (100 - rule.rsi) if rule.rsi is not None else 1.0,
        "volume": frac(row["vz3"], rule.vz, True),
    }
    met = {k: v >= 1.0 for k, v in prox.items()}
    n_met = sum(met.values())
    if all(met.values()):
        lvl = 4
    elif met["depth"] and n_met >= 3:
        lvl = 3
    elif prox["depth"] >= 0.8 and sum(v >= 0.8 for v in prox.values()) >= 3:
        lvl = 2
    elif row["dd90"] <= -0.10 or row["r7"] <= -0.08 or row["rsi14"] <= 35:
        lvl = 1
    else:
        lvl = 0
    return lvl, prox


CADENCE_MIN = {0: 240, 1: 120, 2: 60, 3: 30, 4: 15}
