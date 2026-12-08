"""How often did sell-offs + rebounds happen? Frequency vs reliability by threshold.
A) last 12 months on Binance BTCUSDT daily closes; B) 2012-2026 history (same data as research.py)."""
import sys, numpy as np, pandas as pd
sys.path.insert(0, ".")
from data_io import load_daily, D
from capdetect import daily_features, episodes, wilson
from calib import precompute

def binance_daily():
    a = pd.read_csv(D / "binance_1d_2025-09_2026-05.csv", parse_dates=["date"]).set_index("date")
    b = pd.read_csv(D / "binance_1d.csv", parse_dates=["date"]).set_index("date")[["open", "high", "low", "close"]]
    x = pd.concat([a, b[b.index > a.index.max()]])
    assert int(a.close.sum()) == 22800068                      # checksum from the API pull
    x.loc["2026-12-07", ["high", "low", "close"]] = [48767, 45868, 47428]   # final 7 Dec candle
    x.loc[pd.Timestamp("2026-12-08")] = [47428, 48058, 46551, 47348]        # 8 Dec, in progress (10:45 UTC)
    return x.sort_index()

def swings(c: pd.Series, T: float, R: float):
    """Zigzag on closes: a fall of >= T from a peak, then a rise of >= R from the trough = one dip+rebound."""
    out, state, pk, pk_i, tr, tr_i = [], "up", c.iloc[0], 0, None, None
    for i, x in enumerate(c.values):
        if state == "up":
            if x > pk: pk, pk_i = x, i
            elif x <= pk * (1 - T): state, tr, tr_i = "down", x, i
        else:
            if x < tr: tr, tr_i = x, i
            elif x >= tr * (1 + R):
                out.append(dict(peak=c.index[pk_i].date(), trough=c.index[tr_i].date(), drop=tr / pk - 1,
                                trough_close=tr, days_down=tr_i - pk_i))
                state, pk, pk_i = "up", x, i
    return out

W0 = pd.Timestamp("2025-12-08")
bx = binance_daily(); c = bx.close
f = daily_features(c, pd.Series(1.0, index=c.index))
pd.set_option("display.width", 220)

print("== A1. Dip-then-rebound swings, last 12 months (trough on/after 2025-12-08), Binance daily closes")
for T in (0.10, 0.15, 0.20, 0.30):
    for R in (0.10, 0.15):
        s = [x for x in swings(c, T, R) if pd.Timestamp(x["trough"]) >= W0]
        print(f"  fall >= {T:.0%} then rebound >= {R:.0%}: {len(s)}  " +
              "; ".join(f"{x['trough']} ({x['drop']:.0%} in {x['days_down']}d)" for x in s))

print("\n== A2. Fast flushes (3-day close-to-close drop) in the last 12 months, and what followed")
rows = []
for Dthr in (0.08, 0.10, 0.12, 0.15, 0.20):
    for e in episodes(f.r3 <= -Dthr, 7):
        if e < W0: continue
        lo_day = c.loc[e:e + pd.Timedelta(days=7)].idxmin()
        nxt = c.loc[lo_day:].iloc[1:15]
        rows.append(dict(thr=f"<=-{Dthr:.0%}", first_day=e.date(), r3=f.r3[e], dd90=f.dd90[e], low_day=lo_day.date(),
                         low=c[lo_day], rebound_14d=(nxt.max() / c[lo_day] - 1) if len(nxt) else np.nan, fwd_days=len(nxt)))
t = pd.DataFrame(rows)
for thr, g in t.groupby("thr", sort=False):
    print(f"  3-day drop {thr}: {len(g)} events | rebound >=8% within 14d: {(g.rebound_14d >= 0.08).sum()} | "
          f"also >=20% below 90d high: {(g.dd90 <= -0.20).sum()}")
print(t[t.thr == "<=-8%"].round(3).to_string(index=False))

print("\n== B. History 2012-2026: more alerts vs more reliable alerts (entry = close of first flush day)")
df = load_daily(); ch = df.close; fh = daily_features(ch, df.volume_usd).loc["2012-01-01":]
fo = precompute(ch, 0.10, 0.10, 45)
yrs = (fh.index[-1] - fh.index[0]).days / 365.25
res = []
for Dthr in (0.08, 0.10, 0.12, 0.15, 0.20):
    for depth in (None, -0.20):
        m = (fh.r3 <= -Dthr) & ((fh.dd90 <= depth) if depth else True)
        ents = episodes(m, 7)
        outs = [fo.bar[e] for e in ents if fo.bar[e] in ("up", "down", "none")]
        k, n = sum(o == "up" for o in outs), len(outs); lo, hi = wilson(k, n)
        res.append(dict(three_day_drop=f"<=-{Dthr:.0%}", depth=("any" if depth is None else "dd90<=-20%"),
                        signals=len(ents), per_year=len(ents) / yrs, p_up10_before_dn10=k / n, ci=f"[{lo:.0%},{hi:.0%}]",
                        med_extra_down_90d=np.nanmedian([fo.low90[e] for e in ents if not np.isnan(fo.ret90[e])])))
print(pd.DataFrame(res).round(3).to_string(index=False))
base = fo.loc["2012":"2026"]; base = base[base.bar.isin(["up", "down", "none"])]
print(f"  base rate (any day): {(base.bar == 'up').mean():.1%}")
