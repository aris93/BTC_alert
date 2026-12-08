"""Backtest the capitulation monitor (live until 8 Dec 2026) over the whole Binance era (Aug 2017 -> now) on 1h
candles.

The research tables score signals on daily closes. That monitor triggered intraday (current price as today's
close) and re-checked at the daily close, so its alerts come earlier and can include intraday-only triggers
that the daily close never confirms. This script runs monitor_capitulation.evaluate() exactly as run_once()
schedules it, at every hourly close since 2017-08-17, and scores every alert it would have sent, for both
its v2 (monitor_capitulation.py) and the chat's original version (legacy/monitor_chat.py).

  python intraday_backtest.py   -> out/intraday_summary.json, out/intraday_{alerts,episodes,flush}[_chat].csv,
                                   out/chart_intraday_backtest.png

Outcome per alert (from the alert price, completed 1h closes): +15% before -15% within 60 days ("up" /
"down" / "none" / "censored" if 60 days have not passed), plus the deepest wick (MAE) and best bounce.
Checks run at hourly closes (live runs every 15 min, so live alerts can come up to ~45 min earlier).
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from data_io import load_intraday, D, ROOT  # noqa: E402
from capdetect import wilson  # noqa: E402
from legacy import load_chat_monitor  # noqa: E402
import monitor_capitulation as monitor  # noqa: E402
import replay_capitulation as replay  # noqa: E402

OUT = ROOT / "out"
H = 3600


def barrier_hourly(t_end, close, t0, p, up, dn, days):
    """First barrier touched by completed 1h closes after t0: 'up' / 'down' / 'none' / 'censored', hours."""
    i0 = np.searchsorted(t_end, t0, side="right")
    i1 = np.searchsorted(t_end, t0 + days * 86400, side="right")
    w = close[i0:i1]
    u = np.flatnonzero(w >= p * (1 + up))
    d = np.flatnonzero(w <= p * (1 - dn))
    fu = u[0] if u.size else None
    fd = d[0] if d.size else None
    if fu is not None and (fd is None or fu < fd):
        return "up", (t_end[i0 + fu] - t0) / H
    if fd is not None:
        return "down", (t_end[i0 + fd] - t0) / H
    complete = t_end[-1] >= t0 + days * 86400
    return ("none" if complete else "censored"), np.nan


def barrier_daily(daily, d, p, up, dn, days):
    """Research basis: first barrier touched by DAILY closes in the `days` after day d."""
    w = daily[(daily.index > d) & (daily.index <= d + pd.Timedelta(days=days))].to_numpy()
    hit = np.flatnonzero((w >= p * (1 + up)) | (w <= p * (1 - dn)))
    if hit.size:
        return "up" if w[hit[0]] >= p * (1 + up) else "down"
    return "none" if daily.index[-1] >= d + pd.Timedelta(days=days) else "censored"


def path_stats(t_end, low, high, t0, p, days=60):
    i0 = np.searchsorted(t_end, t0, side="right")
    i1 = np.searchsorted(t_end, t0 + days * 86400, side="right")
    i30 = np.searchsorted(t_end, t0 + 30 * 86400, side="right")
    if i1 <= i0:
        return np.nan, np.nan, np.nan
    j = i0 + int(np.argmin(low[i0:i1]))
    return low[j] / p - 1, (t_end[j] - t0) / 86400, high[i0:max(i30, i0 + 1)].max() / p - 1


def rate(outs):
    d = [o for o in outs if o in ("up", "down", "none")]
    k, n = sum(o == "up" for o in d), len(d)
    lo, hi = wilson(k, n)
    return dict(k=k, n=n, p=(round(k / n, 3) if n else None), ci=[round(lo, 3), round(hi, 3)] if n else None)


def score(bars, lg, alerts, rb, daily):
    t_end = np.array([int(t.timestamp()) for t in bars.end])
    close, low, high = (bars[k].to_numpy(dtype=float) for k in ("close", "low", "high"))
    lg = lg.copy()
    lg["t"] = pd.to_datetime(lg.ts, utc=True)
    A = pd.DataFrame(alerts)
    A["t"] = pd.to_datetime(A.time.str.replace(" UTC", ""), utc=True)
    A["prio"] = [m[0] for m in A.msg]
    A["text"] = [m[1] for m in A.msg]
    A = A.drop(columns="msg")
    tsec = A.t.astype("int64") // 10**9
    for col, (up, dn, days) in {"out15": (0.15, 0.15, 60), "out10": (0.10, 0.10, 45)}.items():
        res = [barrier_hourly(t_end, close, ts, p, up, dn, days) for ts, p in zip(tsec, A.price)]
        A[col] = [r[0] for r in res]
        A[f"{col}_hours"] = [r[1] for r in res]
    A["mae60"], A["days_to_low"], A["maxup30"] = zip(*[path_stats(t_end, low, high, ts, p) for ts, p in zip(tsec, A.price)])
    A = A.join(lg.set_index("t")[["dd90", "r3", "r7", "rsi"]], on="t")

    # capitulation episodes (one per CAPITULATION alert) and what the monitor said next
    eps, cur = [], None
    for r in A.itertuples():
        if r.kind == "CAPITULATION":
            close_only = "on the daily close" in r.text
            cur = dict(signal_time=r.t, signal_price=r.price, trigger="daily close" if close_only else "intraday",
                       dd90=r.dd90, r3=r.r3, rsi=r.rsi, out15=r.out15, out10=r.out10, mae60=r.mae60,
                       days_to_low=r.days_to_low, maxup30=r.maxup30, close_confirmed=True if close_only else None,
                       rebound_time=None, rebound_price=None, rebound_out15=None, breakdown_time=None,
                       breakdown_price=None)
            eps.append(cur)
        elif cur is None:
            continue
        elif r.kind in ("CLOSE-CONFIRMED", "CLOSE-NOT-CONFIRMED") and cur["close_confirmed"] is None:
            cur["close_confirmed"] = r.kind == "CLOSE-CONFIRMED"
        elif r.kind == "REBOUND" and cur["rebound_time"] is None:
            cur.update(rebound_time=r.t, rebound_price=r.price, rebound_out15=r.out15)
        elif r.kind == "BREAKDOWN" and cur["breakdown_time"] is None:
            cur.update(breakdown_time=r.t, breakdown_price=r.price)
    E = pd.DataFrame(eps)
    # signal day = UTC day the trigger refers to (the day before for a daily-close trigger). For confirmed
    # episodes also score entering at that day's close, i.e. when CLOSE-CONFIRMED arrives (00:00 UTC).
    sday = E.signal_time.dt.tz_localize(None).dt.normalize()
    E["signal_day"] = np.where(E.trigger == "daily close", sday - pd.Timedelta(days=1), sday)
    E["confirm_price"] = [daily.get(pd.Timestamp(d), np.nan) if c else np.nan
                          for d, c in zip(E.signal_day, E.close_confirmed == True)]  # noqa: E712
    conf_t = [(int((pd.Timestamp(d) + pd.Timedelta(days=1)).tz_localize("UTC").timestamp()), p)
              for d, p in zip(E.signal_day, E.confirm_price)]
    for col, (up, dn, days) in {"out15_close": (0.15, 0.15, 60), "out10_close": (0.10, 0.10, 45)}.items():
        E[col] = [barrier_hourly(t_end, close, t, p, up, dn, days)[0] if p == p else None for t, p in conf_t]
        # the same entry scored the way the research tables score it (daily closes only)
        E[f"{col}_daily"] = [barrier_daily(daily, pd.Timestamp(d), p, up, dn, days) if p == p else None
                             for d, p in zip(E.signal_day, E.confirm_price)]
    E["mae60_close"] = [path_stats(t_end, low, high, t, p)[0] if p == p else np.nan for t, p in conf_t]
    sig_days = E.signal_time.dt.tz_localize(None).dt.normalize()
    # an intraday trigger can precede the confirming close by up to 3 days, or follow it by 1 (source basis)
    E["daily_episode"] = [next((str(d.date()) for d in rb.date if -1 <= (d - s).days <= 3), "") for s in sig_days]
    missed = [str(d.date()) for d in rb.date if not any(-1 <= (d - s).days <= 3 for s in sig_days)]

    F = A[A.kind == "FLUSH"].copy()
    caps = A.loc[A.kind == "CAPITULATION", "t"].to_numpy()
    F["capitulation_within_14d"] = [bool(((caps > t) & (caps <= t + np.timedelta64(14, "D"))).any()) for t in F.t.to_numpy()]

    dur = (lg.t.shift(-1) - lg.t).dt.total_seconds()
    share = (dur.groupby(lg.cadence_min).sum() / dur.sum()).round(4)
    years = (lg.t.iloc[-1] - lg.t.iloc[0]).total_seconds() / (365.25 * 86400)
    conf, unconf = E[E.close_confirmed == True], E[E.close_confirmed == False]  # noqa: E712
    S = dict(
        full_checks=len(lg), checks_per_day=round(len(lg) / (years * 365.25), 1),
        tripwire_checks=int((lg.why == "tripwire").sum()),
        cadence_time_share={f"{int(k)}m": float(v) for k, v in share.items()},
        alerts={k: int(v) for k, v in A.kind.value_counts().items()},
        capitulation_out15=dict(all=rate(E.out15), close_confirmed=rate(conf.out15), intraday_only=rate(unconf.out15),
                                confirmed_entry_at_close=rate(conf.out15_close),
                                confirmed_entry_at_close_daily_barrier=rate(conf.out15_close_daily)),
        capitulation_out10=dict(all=rate(E.out10), close_confirmed=rate(conf.out10), intraday_only=rate(unconf.out10),
                                confirmed_entry_at_close=rate(conf.out10_close),
                                confirmed_entry_at_close_daily_barrier=rate(conf.out10_close_daily)),
        capitulation_median_mae60=float(E.mae60.median()), capitulation_median_maxup30=float(E.maxup30.median()),
        confirmed_median_mae60_alert=float(conf.mae60.median()) if len(conf) else None,
        confirmed_median_mae60_close=float(conf.mae60_close.median()) if len(conf) else None,
        rebound_out15=rate(A.loc[A.kind == "REBOUND", "out15"]),
        breakdown_out15=rate(A.loc[A.kind == "BREAKDOWN", "out15"]),
        flush=dict(n=len(F), followed_by_capitulation_14d=int(F.capitulation_within_14d.sum()), out15=rate(F.out15)),
        daily_close_episodes_in_period=[str(d.date()) for d in rb.date],
        daily_close_episodes_without_alert=missed)
    return A, E, F, S


def run(data_dir=D, out_dir=OUT, chart=True) -> dict:
    t0 = time.perf_counter()
    out_dir = Path(out_dir)
    bars = load_intraday(Path(data_dir) / "binance_1h.csv", 1)
    daily = replay.monitor_daily(data_dir)
    # daily-close research episodes (rule B) on the same Binance closes the monitor uses
    from capdetect import daily_features, episodes
    from research import RULE_B
    fd = daily_features(daily, pd.Series(1.0, index=daily.index))
    rb = pd.DataFrame({"date": episodes(RULE_B.mask(fd.loc[bars.ts.iloc[0].tz_localize(None).normalize():]), 14)})
    out = dict(period=[str(bars.ts.iloc[0]), str(bars.end.iloc[-1])], hourly_bars=len(bars))
    for tag, mon in (("v2", monitor), ("chat", load_chat_monitor())):
        lg, alerts, _ = replay.run_replay(bars, daily, last_in_progress=False, max_daily=400, mon=mon)
        A, E, F, S = score(bars, lg, alerts, rb, daily)
        sfx = "" if tag == "v2" else "_chat"
        A.to_csv(out_dir / f"intraday_alerts{sfx}.csv", index=False)
        E.to_csv(out_dir / f"intraday_episodes{sfx}.csv", index=False)
        F.to_csv(out_dir / f"intraday_flush{sfx}.csv", index=False)
        out[tag] = S
        if tag == "v2" and chart:
            chart_backtest(bars, A, E, out_dir / "chart_intraday_backtest.png")
    out["runtime_s"] = round(time.perf_counter() - t0, 1)
    with open(out_dir / "intraday_summary.json", "w") as fh:
        json.dump(out, fh, indent=1, default=str)
    return out


def chart_backtest(bars, A, E, path):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.ticker
    d = bars.set_index("end").close.resample("1D").last().dropna()
    fig, ax = plt.subplots(figsize=(10, 4.8), dpi=160)
    ax.plot(d.index, d.values, color="#191919", lw=0.9, zorder=1)
    ax.set_yscale("log")
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"${v / 1000:,.0f}k"))
    ax.yaxis.set_minor_formatter(matplotlib.ticker.NullFormatter())
    fl = A[A.kind == "FLUSH"]
    ax.scatter(fl.t, fl.price, s=14, color="#666666", zorder=2, label=f"FLUSH heads-up ({len(fl)})")
    c1, c0 = E[E.close_confirmed == True], E[E.close_confirmed != True]  # noqa: E712
    ax.scatter(c1.signal_time, c1.signal_price, s=70, marker="^", color="#257de0", edgecolor="white", linewidth=1.5,
               zorder=4, label=f"CAPITULATION, confirmed by the daily close ({len(c1)})")
    ax.scatter(c0.signal_time, c0.signal_price, s=60, marker="o", color="#f47230", edgecolor="white", linewidth=1.5,
               zorder=4, label=f"CAPITULATION, intraday only ({len(c0)})")
    rb = E.dropna(subset=["rebound_time"])
    ax.scatter(rb.rebound_time, rb.rebound_price, s=40, marker="D", color="#00b894", edgecolor="white", linewidth=1.2,
               zorder=3, label=f"REBOUND alert ({len(rb)})")
    # one label per cluster of capitulation alerts (gaps under 45 days), under the cluster's lowest alert
    groups = []
    for r in E.sort_values("signal_time").itertuples():
        if groups and (r.signal_time - groups[-1][-1].signal_time).days <= 45:
            groups[-1].append(r)
        else:
            groups.append([r])
    for g in groups:
        lo = min(g, key=lambda r: r.signal_price)
        txt = f"{g[0].signal_time:%Y-%m}" if len(g) == 1 else \
            f"{g[0].signal_time:%Y-%m} to {g[-1].signal_time:%Y-%m} ({len(g)} alerts)"
        ax.annotate(txt, (lo.signal_time, lo.signal_price), xytext=(0, -15), textcoords="offset points",
                    ha="center", fontsize=6.5, color="#666666")
    ax.set_title("Live monitor replayed on every hourly candle since Aug 2017 (BTCUSDT): alerts it would have sent",
                 fontsize=10, loc="left", color="#191919")
    ax.set_ylabel("BTC/USDT (log)", fontsize=9, color="#666666")
    ax.grid(True, which="major", color="#e6e6e6", lw=0.6)
    ax.tick_params(labelsize=8, colors="#666666")
    for sp in ("top", "right"):
        ax.spines[sp].set_visible(False)
    for sp in ("left", "bottom"):
        ax.spines[sp].set_color("#cccccc")
    ax.legend(fontsize=7.5, frameon=False, loc="upper left")
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


if __name__ == "__main__":
    S = run()
    print(json.dumps(S, indent=1, default=str))
