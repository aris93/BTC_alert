"""Reproduce every number in README.md: dip taxonomy, rule episodes, walk-forward OOS test, charts.

Run:  python research.py                       fresh data in data/        -> out/
      python research.py --snapshot            the chat's frozen inputs   -> out/snapshot_20261207/
      python research.py --engine slow         original calib.py search (~150 s) instead of fastcalib (~1 s)
      python research.py --chart-only
Data: data/coinmetrics_btc.csv (daily, 2010-07 -> 2026-05-23) + data/binance_1d.csv (gap fill to today).
"""
import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from data_io import load_daily, D, SNAPSHOT, ROOT  # noqa: E402
from capdetect import daily_features, Rule, episodes, forward_outcomes, wilson  # noqa: E402
import calib  # noqa: E402
import fastcalib  # noqa: E402

OUT = ROOT / "out"
RULE_B = Rule(dd=-0.20, r7=None, r3=-0.20, rsi=None, vz=None)   # CAPITULATION (L4)
RULE_A = Rule(dd=-0.20, r7=-0.10, r3=-0.15, rsi=None, vz=None)  # FLUSH (L3)
T1, T2 = (0.15, 0.15, 60), (0.10, 0.10, 45)                     # primary / secondary rebound targets
START = "2012-01-01"


def rate(outcomes):
    d = [o for o in outcomes if o in ("up", "down", "none")]
    k, n = sum(o == "up" for o in d), len(d)
    lo, hi = wilson(k, n)
    return dict(k=int(k), n=n, p=k / n if n else np.nan, ci_lo=lo, ci_hi=hi)


def run(data_dir=D, out_dir=OUT, engine="fast", chart=True, quiet=False) -> dict:
    t0 = time.perf_counter()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    df = load_daily(data_dir)
    c = df.close
    f = daily_features(c, df.volume_usd)
    f12 = f.loc[START:]
    pre = fastcalib.precompute if engine == "fast" else calib.precompute
    fo1, fo2 = pre(c, *T1), pre(c, *T2)
    S = {"data": dict(start=str(df.index.min().date()), end=str(df.index.max().date()),
                      splice=df.attrs["splice_date"], vol_scale_k=round(df.attrs["vol_scale_k"], 3))}

    # 1) taxonomy: does a deeper / capitulation-type dip rebound more reliably than a generic dip?
    sets = {"all days (every 7th)": list(f12.index[::7])}
    for thr in (-0.10, -0.20, -0.30, -0.40):
        sets[f"first day dd90<={thr:.0%}"] = episodes(f12.dd90 <= thr, 14)
    sets["FLUSH rule A"] = episodes(RULE_A.mask(f12), 14)
    sets["CAPITULATION rule B"] = episodes(RULE_B.mask(f12), 14)
    rows = []
    for name, ents in sets.items():
        r1, r2 = rate([fo1.bar[e] for e in ents]), rate([fo2.bar[e] for e in ents])
        rows.append(dict(set=name, n=len(ents), p15=r1["p"], p15_ci=f"[{r1['ci_lo']:.0%},{r1['ci_hi']:.0%}]", n15=r1["n"],
                         p10=r2["p"], p10_ci=f"[{r2['ci_lo']:.0%},{r2['ci_hi']:.0%}]",
                         med_low90=np.nanmedian([fo1.low90[e] for e in ents if not np.isnan(fo1.ret90[e])]),
                         med_ret90=np.nanmedian([fo1.ret90[e] for e in ents])))
    tax = pd.DataFrame(rows)
    tax.to_csv(out_dir / "dip_taxonomy.csv", index=False)
    S["taxonomy"] = tax.round(4).to_dict("records")

    # 2) episode tables (full history, in-sample) for the deployed rules
    for tag, R in (("B", RULE_B), ("A", RULE_A)):
        ep = []
        for e in episodes(R.mask(f12), 14):
            o = forward_outcomes(c, e, barriers=((0.15, 0.15),), bar_h=60)
            r = f.loc[e]
            ep.append(dict(date=str(e.date()), close=round(float(c[e]), 2), dd90=r.dd90, r3=r.r3, r7=r.r7, rsi14=r.rsi14,
                           out_15_15_60d=fo1.bar[e], out_10_10_45d=fo2.bar[e], mae30=o["mae30"], low90=o["low90"],
                           days_to_low90=o["days_to_low90"], maxup30=o["maxup30"], ret90=o["ret90"]))
        ep = pd.DataFrame(ep)
        ep.to_csv(out_dir / f"episodes_rule{tag}.csv", index=False)
        res = ep[ep.out_15_15_60d.isin(["up", "down", "none"])]
        S[f"rule{tag}"] = dict(label=R.label(), episodes=len(ep), resolved=len(res),
                               t15=rate(ep.out_15_15_60d), t10=rate(ep.out_10_10_45d),
                               low90_median=float(res.low90.median()), low90_min=float(res.low90.min()),
                               extra_down_ge15=int((res.low90 <= -0.15).sum()),
                               maxup30_median=float(res.maxup30.median()), ret90_median=float(res.ret90.median()))
        if tag == "B":
            down_dates = [d[:7] for d in res.loc[res.low90 <= -0.15, "date"]]

    # 3) waiting for a bounce (+8% close off post-signal low) instead of buying the signal
    cf = []
    for e in episodes(RULE_B.mask(f12), 14):
        d = calib.confirm_day(c, e, 0.08, 30)
        if d is None or len(c.loc[d:]) < 61:
            continue
        m = c.loc[e:d].min()
        cf.append(dict(signal=str(e.date()), confirm=str(d.date()), conf_vs_signal=c[d] / c[e] - 1,
                       out_10_10_45d=fo2.bar[d], retest_low_60d=bool((c.loc[d:].iloc[1:61] < m).any())))
    cf = pd.DataFrame(cf)
    cf.to_csv(out_dir / "rebound_confirmation_entries.csv", index=False)
    S["confirm8"] = dict(n=len(cf), t10=rate(cf.out_10_10_45d), retest=int(cf.retest_low_60d.sum()),
                         conf_vs_signal_median=float(cf.conf_vs_signal.median()))

    # 4) walk-forward: each year Y, pick the best rule on [2012, Y-1] only, apply it in Y
    S["walk_forward"] = {}
    last_year = df.index.max().year
    eng = fastcalib.Engine(f, START) if engine == "fast" else None
    for tag, fo in (("t15", fo1), ("t10", fo2)):
        if engine == "fast":
            picks, oos = fastcalib.walk_forward(f, c, fo, range(2016, last_year + 1), START, engine=eng)
        else:
            picks, oos = calib.walk_forward(f, c, fo, range(2016, last_year + 1), START)
        picks.to_csv(out_dir / f"walkforward_picks_{tag}.csv", index=False)
        oos.to_csv(out_dir / f"walkforward_oos_{tag}.csv", index=False)
        base = fo.loc["2016":str(last_year)]
        base = base[base.bar.isin(["up", "down", "none"])]
        S["walk_forward"][tag] = dict(oos=rate(oos.bar), base_rate=float((base.bar == "up").mean()),
                                      censored=int((oos.bar == "censored").sum()),
                                      rule_2026=picks.iloc[-1]["rule"],
                                      dec2026_flagged=bool((oos.signal.astype(str).str.startswith("2026-12")).any()))
    with open(out_dir / "summary.json", "w") as fh:
        json.dump(S, fh, indent=1, default=float)

    # historical context quoted in the live monitor's alerts (monitor.py reads out/monitor_hist.json)
    B, cnf = S["ruleB"], S["confirm8"]
    hist = dict(
        HIST=(f"History (n={B['resolved']} since 2012): +15% bounce before a further -15% in "
              f"{B['t15']['k']}/{B['t15']['n']}; median extra downside {B['low90_median']:.0%} "
              f"(worst {B['low90_min']:.0%}); median 90d return {B['ret90_median']:+.0%}."),
        HIST_RB=f"History: after a +8% bounce the low was retested within 60d in {cnf['retest']}/{cnf['n']} cases.",
        HIST_BD=(f"History: {B['extra_down_ge15']}/{B['resolved']} signals saw >=15% extra downside within 90d "
                 f"({', '.join(down_dates)})."),
        data_end=S["data"]["end"])
    with open(out_dir / "monitor_hist.json", "w") as fh:
        json.dump(hist, fh, indent=1)
    if not quiet:
        print(json.dumps(S, indent=1, default=float)[:6000])
        print(f"research done in {time.perf_counter() - t0:.1f}s (engine={engine}) -> {out_dir}")
    if chart:
        chart_history(c, out_dir / "episodes_ruleB.csv", out_dir / "chart_history.png")
    return S


def chart_history(c, ep_path, png_path):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import matplotlib.ticker
    ep = pd.read_csv(ep_path, parse_dates=["date"])
    style = {"up": ("#257de0", "^", "+15% bounce first"), "down": ("#f47230", "v", "-15% further drop first"),
             "none": ("#666666", "o", "neither in 60d"), "censored": ("#6a4ce2", "D", "still open (not yet 60 days)")}
    fig, ax = plt.subplots(figsize=(10, 4.6), dpi=160)
    s = c.loc["2012":]
    ax.plot(s.index, s.values, color="#191919", lw=1.0, zorder=1)
    ax.set_yscale("log")
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(
        lambda v, _: f"${v / 1000:,.0f}k" if v >= 1000 else f"${v:,.0f}"))
    for k, (col, mk, lab) in style.items():
        e = ep[ep.out_15_15_60d == k]
        if len(e):
            ax.scatter(e.date, e.close, s=70, marker=mk, color=col, edgecolor="white", linewidth=1.5, zorder=3,
                       label=f"{lab} ({len(e)})")
    prev, side = None, -1
    for _, r in ep.iterrows():
        side = -side if (prev is not None and (r.date - prev).days < 200) else -1
        ax.annotate(r.date.strftime("%Y-%m"), (r.date, r.close), xytext=(0, 14 if side > 0 else -16),
                    textcoords="offset points", ha="center", fontsize=6.5, color="#666666")
        prev = r.date
    ax.set_title("BTC capitulation signals since 2012: 90-day drawdown ≤ −20% and 3-day return ≤ −20%",
                 fontsize=10.5, loc="left", color="#191919")
    ax.set_ylabel("BTC/USD daily close (log)", fontsize=9, color="#666666")
    ax.grid(True, which="major", color="#e6e6e6", lw=0.6)
    ax.tick_params(labelsize=8, colors="#666666")
    for sp in ("top", "right"):
        ax.spines[sp].set_visible(False)
    for sp in ("left", "bottom"):
        ax.spines[sp].set_color("#cccccc")
    ax.legend(fontsize=8, frameon=False, loc="upper left")
    fig.tight_layout()
    fig.savefig(png_path)
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--snapshot", action="store_true", help="use data/snapshot_20261207 (the chat's inputs)")
    ap.add_argument("--data", default=None, help="data directory (default data/)")
    ap.add_argument("--out", default=None, help="output directory (default out/ or out/snapshot_20261207/)")
    ap.add_argument("--engine", choices=["fast", "slow"], default="fast")
    ap.add_argument("--chart-only", action="store_true")
    ap.add_argument("--no-chart", action="store_true")
    a = ap.parse_args()
    data_dir = Path(a.data) if a.data else (SNAPSHOT if a.snapshot else D)
    out_dir = Path(a.out) if a.out else (OUT / "snapshot_20261207" if a.snapshot else OUT)
    if a.chart_only:
        df = load_daily(data_dir)
        chart_history(df.close, out_dir / "episodes_ruleB.csv", out_dir / "chart_history.png")
        return
    run(data_dir, out_dir, a.engine, chart=not a.no_chart)


if __name__ == "__main__":
    main()
