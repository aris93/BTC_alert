"""Fast threshold calibration + walk-forward. Same results as calib.py, a few hundred times faster.

Why calib.py is slow: for every (rule, training window) it rebuilds a pandas mask and walks the
signal days in Python. The walk-forward does that 2,400 rules x 11 years x 2 targets ~ 53k times.

What this module does instead:
  * every threshold condition is computed once as a numpy boolean array;
  * each rule's episode starts are found once on the full window starting at train_start.
    A training window [train_start, Y-1] only cuts the END of that window, and cutting the end
    of a signal sequence only drops later episodes, so the window's episodes are a prefix of
    the full list (`episodes()` in capdetect is applied to a prefix of the same signal days);
  * per-window statistics are computed from that prefix;
  * the ranking (filter n >= min_n, sort by [wlb, n, med_ret90] descending) is calib's own
    pandas code applied to a frame with the same rows in the same order, so ties resolve the same.

Extras used by optimize.py: arbitrary grids (any feature column, <= or >=) and a purge
(`embargo_days`): drop training entries whose outcome window would reach into the test year.
"""
from __future__ import annotations

import warnings
from dataclasses import dataclass

import numpy as np
import pandas as pd

import calib
from capdetect import Rule, wilson

CODE = {"up": 0, "down": 1, "none": 2, "censored": 3}

# GRID key -> (feature column, comparison), exactly as capdetect.Rule.conditions()
STD_SPEC = {"dd": ("dd90", "le"), "r7": ("r7", "le"), "r3": ("r3", "le"),
            "rsi": ("rsi14", "le"), "vz": ("vz3", "ge")}
_LABEL = {"dd90": "dd90", "r7": "r7", "r3": "r3", "rsi14": "RSI", "vz3": "volZ"}


@dataclass(frozen=True)
class GenericRule:
    """A rule over any feature columns: conds = ((column, op, threshold), ...); op is 'le' or 'ge'."""
    conds: tuple

    def mask(self, f: pd.DataFrame) -> pd.Series:
        m = pd.Series(True, index=f.index)
        for col, op, thr in self.conds:
            m &= (f[col] <= thr) if op == "le" else (f[col] >= thr)
        return m

    def label(self) -> str:
        parts = []
        for col, op, thr in self.conds:
            name = _LABEL.get(col, col)
            sym = "<=" if op == "le" else ">="
            val = f"{thr:.0%}" if abs(thr) < 1.5 and col not in ("rsi14", "vz3", "vz", "rvr") else f"{thr:g}"
            parts.append(f"{name}{sym}{val}")
        return " & ".join(parts)


def _make_rule(keys, values, spec):
    if set(keys) <= set(STD_SPEC) and all(spec[k] == STD_SPEC[k] for k in keys):
        return Rule(**{k: v for k, v in zip(keys, values)}, **{k: None for k in STD_SPEC if k not in keys})
    return GenericRule(tuple((spec[k][0], spec[k][1], v) for k, v in zip(keys, values) if v is not None))


class Engine:
    """Precomputes every rule's episode starts on f.loc[train_start:] for a grid.

    grid: {key: [thresholds or None]} in the order itertools.product should iterate (dict order).
    spec: {key: (column, 'le'|'ge')}; defaults to the standard 5-condition Rule.
    """

    def __init__(self, f: pd.DataFrame, train_start: str = "2012-01-01", grid: dict | None = None,
                 spec: dict | None = None, gap: int = 14):
        self.grid = dict(grid or calib.GRID)
        self.spec = dict(spec or STD_SPEC)
        self.keys = list(self.grid)
        self.gap = gap
        fw = f.loc[train_start:]
        self.index = fw.index
        self.daynum = fw.index.values.astype("datetime64[D]").astype(np.int64)
        n = len(fw)
        cond = {}
        for k in self.keys:
            col, op = self.spec[k]
            x = fw[col].to_numpy(dtype=float)
            for v in self.grid[k]:
                if v is None:
                    cond[(k, v)] = np.ones(n, dtype=bool)
                else:
                    with np.errstate(invalid="ignore"):
                        cond[(k, v)] = (x <= v) if op == "le" else (x >= v)
        self.rules, self.starts = [], []
        ones = np.ones(n, dtype=bool)
        # nested loops in itertools.product order, reusing partial ANDs
        def rec(level, acc, chosen):
            if level == len(self.keys):
                self.rules.append(_make_rule(self.keys, chosen, self.spec))
                self.starts.append(self._episode_starts(acc))
                return
            k = self.keys[level]
            for v in self.grid[k]:
                rec(level + 1, acc & cond[(k, v)], chosen + [v])
        rec(0, ones, [])
        self.start_days = [self.daynum[s] for s in self.starts]
        self.labels = [r.label() for r in self.rules]
        self._wilson = {}

    def _episode_starts(self, m: np.ndarray) -> np.ndarray:
        """capdetect.episodes(): first signal day of each cluster; a new one needs > gap days without a signal."""
        pos = np.flatnonzero(m)
        if pos.size <= 1:
            return pos
        keep = np.empty(pos.size, dtype=bool)
        keep[0] = True
        keep[1:] = np.diff(self.daynum[pos]) > self.gap
        return pos[keep]

    def _wlb(self, k: int, n: int) -> float:
        key = (k, n)
        if key not in self._wilson:
            self._wilson[key] = wilson(k, n)[0]
        return self._wilson[key]

    def table(self, fo: pd.DataFrame, cut: str, min_n: int = 8, embargo_days: int = 0) -> pd.DataFrame:
        """Equivalent of calib.grid_search(f.loc[train_start:cut], close, fo, 'signal', min_n=min_n).
        embargo_days > 0 additionally drops entries later than cut - embargo_days (purged training)."""
        fo_w = fo.reindex(self.index)
        bar = fo_w["bar"].map(CODE).to_numpy()
        low90 = fo_w["low90"].to_numpy(dtype=float)
        ret90 = fo_w["ret90"].to_numpy(dtype=float)
        cut_day = np.datetime64(pd.Timestamp(cut).date(), "D").astype(np.int64) - embargo_days
        rows = []
        for rule, label, s, sd in zip(self.rules, self.labels, self.starts, self.start_days):
            e = s[: np.searchsorted(sd, cut_day, side="right")]
            if e.size == 0:   # calib.score() on an empty table
                rows.append((0, 0, np.nan, np.nan, np.nan, np.nan, 0, rule, label))
                continue
            codes = bar[e]
            dec = codes < 3
            n = int(dec.sum())
            k = int((codes == 0).sum())
            if n:
                lo = low90[e][dec]
                rr = ret90[e][dec]
                med_lo = float(np.median(lo)) if not np.isnan(lo).any() else _nanmed(lo)
                med_r = float(np.median(rr)) if not np.isnan(rr).any() else _nanmed(rr)
                rows.append((n, k, k / n, self._wlb(k, n), med_lo, med_r, 0, rule, label))
            else:
                rows.append((0, 0, np.nan, np.nan, np.nan, np.nan, 0, rule, label))
        r = pd.DataFrame(rows, columns=["n", "k", "p", "wlb", "med_low90", "med_ret90", "n_noconf", "rule", "label"])
        return r[r.n >= min_n].sort_values(["wlb", "n", "med_ret90"], ascending=False)


def _nanmed(x: np.ndarray) -> float:
    x = x[~np.isnan(x)]
    return float(np.median(x)) if x.size else np.nan


def walk_forward(f, close, fo, years, train_start="2012-01-01", min_n=8, mode="signal",
                 engine: Engine | None = None, embargo_days: int = 0):
    """Drop-in for calib.walk_forward (mode='signal'). Pass a prebuilt `engine` to reuse it across targets."""
    if mode != "signal":
        return calib.walk_forward(f, close, fo, years, train_start, min_n, mode)
    eng = engine or Engine(f, train_start)
    rows, picks = [], []
    for y in years:
        g = eng.table(fo, f"{y - 1}-12-31", min_n=min_n, embargo_days=embargo_days)
        best = g.iloc[0]
        rule = best["rule"]
        picks.append(dict(year=y, rule=best["label"], train_n=best["n"], train_p=best["p"], train_wlb=best["wlb"]))
        t = calib.evaluate(rule, f.loc[f"{y}-01-01":f"{y}-12-31"], close, fo, mode)
        for _, r in t.iterrows():
            rows.append(dict(year=y, rule=best["label"], **r.to_dict()))
    return pd.DataFrame(picks), pd.DataFrame(rows)


def precompute(close: pd.Series, up=0.10, dn=0.10, h=45) -> pd.DataFrame:
    """Vectorised calib.precompute: per-day close-based barrier outcome + low90/maxup30/ret90."""
    c = close.to_numpy(dtype=float)
    n = len(c)
    # forward window matrix (n x 90), NaN past the end
    W = 90
    idx = np.arange(n)[:, None] + np.arange(1, W + 1)[None, :]
    valid = idx < n
    fwd = np.where(valid, c[np.minimum(idx, n - 1)], np.nan) / c[:, None]
    with np.errstate(invalid="ignore"):
        hit_up = fwd[:, :h] >= 1 + up
        hit_dn = fwd[:, :h] <= 1 - dn
    first_up = np.where(hit_up.any(1), hit_up.argmax(1), h + 1)
    first_dn = np.where(hit_dn.any(1), hit_dn.argmax(1), h + 1)
    avail = np.minimum(n - 1 - np.arange(n), h)
    bar = np.full(n, "none", dtype=object)
    bar[first_up < first_dn] = "up"           # calib.barrier checks up before down within a bar
    bar[(first_dn < first_up)] = "down"
    bar[(first_up == first_dn) & (first_up <= h)] = "up"
    bar[(bar == "none") & (avail < h)] = "censored"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)   # all-NaN row for the last day
        low90 = np.nanmin(fwd, axis=1) - 1
        maxup30 = np.nanmax(fwd[:, :30], axis=1) - 1
    low90[n - 1] = np.nan
    maxup30[n - 1] = np.nan
    ret90 = np.full(n, np.nan)
    ret90[: max(n - 90, 0)] = c[90:] / c[: max(n - 90, 0)] - 1
    return pd.DataFrame({"bar": bar, "low90": low90, "maxup30": maxup30, "ret90": ret90}, index=close.index)
