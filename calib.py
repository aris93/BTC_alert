"""Threshold calibration + walk-forward for the capitulation rule."""
import itertools, numpy as np, pandas as pd
from capdetect import Rule, episodes, barrier, wilson

def precompute(close: pd.Series, up=0.10, dn=0.10, h=45):
    """Per-day forward outcome if entering at that day's close (close-based barrier)."""
    c = close.to_numpy(); n = len(c)
    bar, low90, maxup30, ret90 = [], np.full(n, np.nan), np.full(n, np.nan), np.full(n, np.nan)
    for i in range(n):
        w = c[i+1:i+1+h] / c[i]
        r = barrier(w, up, dn)
        if r == "none" and len(w) < h: r = "censored"
        bar.append(r)
        if i+1 < n:
            low90[i] = c[i+1:i+91].min()/c[i]-1
            maxup30[i] = c[i+1:i+31].max()/c[i]-1
        if i+90 < n: ret90[i] = c[i+90]/c[i]-1
    return pd.DataFrame({"bar": bar, "low90": low90, "maxup30": maxup30, "ret90": ret90}, index=close.index)

def confirm_day(close: pd.Series, t0, c=0.08, max_wait=21):
    """First day after t0 whose close >= (min close since t0) * (1+c). None if not within max_wait days."""
    s = close.loc[t0:].iloc[: max_wait + 1]
    m = s.cummin()
    hit = s[(s >= m * (1 + c)) & (s.index > t0)]
    return hit.index[0] if len(hit) else None

def evaluate(rule: Rule, f: pd.DataFrame, close: pd.Series, fo: pd.DataFrame, mode="signal", c=0.08, gap=14):
    ents = episodes(rule.mask(f), gap)
    entries = []
    for e in ents:
        if mode == "signal": entries.append((e, e))
        else:
            d = confirm_day(close, e, c)
            entries.append((e, d))
    rows = []
    for e, d in entries:
        if d is None:
            rows.append(dict(signal=e, entry=None, bar="no_confirm", low90=np.nan, maxup30=np.nan, ret90=np.nan)); continue
        r = fo.loc[d]
        rows.append(dict(signal=e, entry=d, bar=r.bar, low90=r.low90, maxup30=r.maxup30, ret90=r.ret90))
    return pd.DataFrame(rows)

def score(t: pd.DataFrame):
    if t.empty:
        return dict(n=0, k=0, p=np.nan, wlb=np.nan, med_low90=np.nan, med_ret90=np.nan, n_noconf=0)
    dec = t[t.bar.isin(["up", "down", "none"])]
    k, n = int((dec.bar == "up").sum()), len(dec)
    lo, hi = wilson(k, n)
    return dict(n=n, k=k, p=k / n if n else np.nan, wlb=lo, med_low90=dec.low90.median(), med_ret90=dec.ret90.median(),
                n_noconf=int((t.bar == "no_confirm").sum()))

GRID = dict(dd=[-0.20, -0.25, -0.30, -0.35, -0.40, -0.45], r7=[None, -0.10, -0.15, -0.20],
            r3=[None, -0.10, -0.15, -0.20], rsi=[None, 30.0, 25.0, 20.0, 15.0], vz=[None, 1.5, 2.0, 2.5, 3.0])

def grid_search(f, close, fo, mode="signal", c=0.08, min_n=8):
    res = []
    for dd, r7, r3, rsi, vz in itertools.product(*GRID.values()):
        rule = Rule(dd=dd, r7=r7, r3=r3, rsi=rsi, vz=vz)
        t = evaluate(rule, f, close, fo, mode, c)
        s = score(t); s.update(rule=rule, label=rule.label())
        res.append(s)
    r = pd.DataFrame(res)
    r = r[r.n >= min_n].sort_values(["wlb", "n", "med_ret90"], ascending=False)
    return r

def walk_forward(f, close, fo, years, train_start="2012-01-01", min_n=8, mode="signal"):
    """For each test year Y: select best rule on [train_start, Y-1], apply it in Y (out-of-sample)."""
    rows, picks = [], []
    for y in years:
        g = grid_search(f.loc[train_start:f"{y-1}-12-31"], close, fo, mode, min_n=min_n)
        best = g.iloc[0]
        rule = best["rule"]
        picks.append(dict(year=y, rule=best["label"], train_n=best["n"], train_p=best["p"], train_wlb=best["wlb"]))
        t = evaluate(rule, f.loc[f"{y}-01-01":f"{y}-12-31"], close, fo, mode)
        for _, r in t.iterrows():
            rows.append(dict(year=y, rule=best["label"], **r.to_dict()))
    return pd.DataFrame(picks), pd.DataFrame(rows)
