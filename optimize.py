"""Is the deployed CAPITULATION rule robust, and does any way of choosing a rule beat it out of sample?

  python optimize.py   -> out/optimize_summary.json, out/optimize_map_t15.csv, out/optimize_map_t10.csv,
                          out/optimize_walkforward.csv, out/chart_robustness.png

1) Robustness map. Hit rate of "dd90 <= X and 3-day return <= Y" on all history since 2012 (in-sample), on a
   grid around the deployed X = Y = -20%. The research grid stops at dd -20% and r3 -20%, so the deployed rule
   sits on its corner; this grid extends past it. A rule on a plateau (neighbours score alike) is less likely
   to be a lucky fit than a spike.
2) Purged walk-forward, test years 2016 to the latest. The research walk-forward trains on [2012, Y-1], but
   signals from the last weeks of Y-1 are scored with prices from year Y (45-60 day outcome window). Purging
   drops those training entries (embargo = outcome horizon). Compared out of sample:
     research grid     the 2,400-rule grid, best Wilson lower bound (research.py, unpurged)
     research purged   the same, purged
     dd x r3 best      the grid below, best single cell, purged
     dd x r3 plateau   the grid below, best 3x3-neighbourhood mean, purged
     deployed rule     dd90 <= -20% & r3 <= -20% (hindsight benchmark: chosen after seeing this history)
Out-of-sample counts are small (about 8-15 episodes): one or two hits either way is noise. Wilson 95% intervals.
"""
from __future__ import annotations

import json
import sys
import time
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import calib  # noqa: E402
import fastcalib  # noqa: E402
from capdetect import daily_features, wilson  # noqa: E402
from data_io import load_daily, D, ROOT  # noqa: E402
from research import RULE_B, START, T1, T2  # noqa: E402

OUT = ROOT / "out"
DD = [-0.10, -0.15, -0.20, -0.25, -0.30, -0.35]
R3 = [-0.10, -0.125, -0.15, -0.175, -0.20, -0.225, -0.25]
MIN_N = 8
DEPLOYED = (RULE_B.dd, RULE_B.r3)
TARGETS = {"t15": (T1, "+15% before -15% within 60 days"), "t10": (T2, "+10% before -10% within 45 days")}


def rate(outs) -> dict:
    d = [o for o in outs if o in ("up", "down", "none")]
    k, n = sum(o == "up" for o in d), len(d)
    if not n:
        return dict(k=0, n=0, p=None, ci=None)
    lo, hi = wilson(k, n)
    return dict(k=k, n=n, p=round(k / n, 3), ci=[round(lo, 3), round(hi, 3)])


def grid_map(eng: fastcalib.Engine, fo: pd.DataFrame, cut: str, embargo_days: int = 0) -> pd.DataFrame:
    """Every (dd, r3) cell scored on [START, cut], purged by embargo_days: n, k, p, wlb, med_ret90, rule."""
    t = eng.table(fo, cut, min_n=0, embargo_days=embargo_days)
    t = t.assign(dd=[r.dd for r in t.rule], r3=[r.r3 for r in t.rule]).set_index(["dd", "r3"])
    return t.reindex(pd.MultiIndex.from_product([DD, R3], names=["dd", "r3"]))


def pick(m: pd.DataFrame, how: str):
    """'best': highest Wilson lower bound with n >= MIN_N (ties: larger n, then median 90d return), as research.
    'plateau': highest mean Wilson lower bound over the cell's 3x3 neighbourhood (empty cells count 0); the
    centre itself needs n >= MIN_N."""
    ok = m[m.n >= MIN_N]
    if ok.empty:
        return None
    if how == "best":
        return ok.sort_values(["wlb", "n", "med_ret90"], ascending=False).index[0]
    shape = (len(DD), len(R3))
    W = m.wlb.fillna(0.0).to_numpy(dtype=float).reshape(shape)
    N = m.n.fillna(0).to_numpy(dtype=float).reshape(shape)
    pad = np.pad(W, 1, constant_values=np.nan)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        sm = np.nanmean([pad[i:i + shape[0], j:j + shape[1]] for i in range(3) for j in range(3)], axis=0)
    sm[N < MIN_N] = -np.inf
    i, j = np.unravel_index(int(np.argmax(sm)), shape)
    return DD[i], R3[j]


def walk_methods(f, c, fo, years, horizon, eng5, eng2):
    """Out-of-sample signals of every method, and each method's pick per test year."""
    rows, picks = [], {}

    def add(method, year, label, t):
        picks.setdefault(method, {})[int(year)] = label
        for r in t.itertuples():
            rows.append(dict(method=method, year=int(year), rule=label, signal=str(pd.Timestamp(r.signal).date()),
                             outcome=r.bar))

    for method, emb in (("research grid", 0), ("research purged", horizon)):
        pk, oos = fastcalib.walk_forward(f, c, fo, years, START, engine=eng5, embargo_days=emb)
        for p in pk.itertuples():
            add(method, p.year, p.rule, oos[oos.year == p.year] if len(oos) else oos)
    for method, how in (("dd x r3 best", "best"), ("dd x r3 plateau", "plateau")):
        for y in years:
            m = grid_map(eng2, fo, f"{y - 1}-12-31", horizon)
            cell = pick(m, how)
            if cell is not None:
                rule = m.loc[cell, "rule"]
                add(method, y, rule.label(), calib.evaluate(rule, f.loc[f"{y}-01-01":f"{y}-12-31"], c, fo))
    for y in years:
        add("deployed rule", y, RULE_B.label(), calib.evaluate(RULE_B, f.loc[f"{y}-01-01":f"{y}-12-31"], c, fo))
    return pd.DataFrame(rows), picks


def robustness(m: pd.DataFrame) -> dict:
    di, dj = DD.index(DEPLOYED[0]), R3.index(DEPLOYED[1])
    nb = [(DD[i], R3[j]) for i in range(di - 1, di + 2) for j in range(dj - 1, dj + 2)
          if 0 <= i < len(DD) and 0 <= j < len(R3) and (i, j) != (di, dj)]
    nbm = m.loc[nb]
    nbm = nbm[nbm.n >= 5]
    dep = m.loc[DEPLOYED]
    best = m[m.n >= MIN_N].sort_values(["wlb", "n", "med_ret90"], ascending=False).iloc[0]
    cell = lambda r: dict(k=int(r.k), n=int(r.n), p=round(float(r.p), 3), wlb=round(float(r.wlb), 3))  # noqa: E731
    return dict(deployed=cell(dep),
                neighbours=dict(cells=len(nbm), p_min=round(float(nbm.p.min()), 3),
                                p_median=round(float(nbm.p.median()), 3), p_max=round(float(nbm.p.max()), 3)),
                best_in_sample=dict(rule=best["label"], **cell(best)))


def chart(maps: dict, path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.colors import LinearSegmentedColormap
    from matplotlib.patches import Rectangle
    cmap = LinearSegmentedColormap.from_list("seq_blue", ["#eef5fd", "#9cc4f0", "#257de0", "#0b3d78"])
    shape = (len(DD), len(R3))
    fig, axes = plt.subplots(1, 2, figsize=(10.5, 4.6), dpi=160, constrained_layout=True)
    for ax, (tag, (_, title)) in zip(axes, TARGETS.items()):
        m = maps[tag]
        P = m.p.to_numpy(dtype=float).reshape(shape)
        N = m.n.fillna(0).to_numpy(dtype=int).reshape(shape)
        K = m.k.fillna(0).to_numpy(dtype=int).reshape(shape)
        im = ax.imshow(np.where(N >= 5, P, np.nan), cmap=cmap, vmin=0, vmax=1, aspect="auto")
        ax.set_facecolor("#f2f2f2")
        for i in range(shape[0]):
            for j in range(shape[1]):
                dark = N[i, j] >= 5 and P[i, j] >= 0.6
                ax.text(j, i, f"{K[i, j]}/{N[i, j]}" if N[i, j] else "-", ha="center", va="center", fontsize=7.5,
                        color="white" if dark else "#191919")
        di, dj = DD.index(DEPLOYED[0]), R3.index(DEPLOYED[1])
        ax.add_patch(Rectangle((dj - 0.5, di - 0.5), 1, 1, fill=False, ec="#191919", lw=2.2))
        ax.set_xticks(range(shape[1]))
        ax.set_xticklabels([f"{v * 100:g}%" for v in R3])
        ax.set_yticks(range(shape[0]))
        ax.set_yticklabels([f"{v * 100:g}%" for v in DD])
        ax.set_xlabel("3-day return at most", fontsize=8.5, color="#666666")
        ax.set_ylabel("90-day drawdown at most", fontsize=8.5, color="#666666")
        ax.set_title(title, fontsize=9.5, loc="left", color="#191919")
        ax.tick_params(labelsize=7.5, colors="#666666", length=0)
        for sp in ax.spines.values():
            sp.set_visible(False)
    cb = fig.colorbar(im, ax=list(axes), shrink=0.85, pad=0.02)
    cb.set_label("hit rate, episodes since 2012 (in-sample)", fontsize=8, color="#666666")
    cb.ax.tick_params(labelsize=7.5, colors="#666666")
    cb.outline.set_visible(False)
    fig.suptitle("Capitulation rule robustness: dd90 <= X and 3-day return <= Y. Box = deployed rule; "
                 "label = hits/episodes; grey = fewer than 5 episodes", fontsize=9.5, color="#191919", x=0.01,
                 ha="left")
    fig.savefig(path)
    plt.close(fig)


def run(data_dir=D, out_dir=OUT, chart_png=True, quiet=False) -> dict:
    t0 = time.perf_counter()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    df = load_daily(data_dir)
    c = df.close
    f = daily_features(c, df.volume_usd)
    end = str(f.index.max().date())
    years = range(2016, f.index.max().year + 1)
    eng5 = fastcalib.Engine(f, START)
    eng2 = fastcalib.Engine(f, START, grid={"dd": DD, "r3": R3})
    S = dict(data_end=end, deployed=RULE_B.label(), min_n=MIN_N, test_years=[years[0], years[-1]],
             robustness={}, walk_forward={}, picks={})
    maps, wf_all = {}, []
    for tag, ((up, dn, h), _) in TARGETS.items():
        fo = fastcalib.precompute(c, up, dn, h)
        maps[tag] = m = grid_map(eng2, fo, end)
        m.drop(columns=["rule", "n_noconf"]).reset_index().to_csv(out_dir / f"optimize_map_{tag}.csv", index=False)
        S["robustness"][tag] = robustness(m)
        wf, picks = walk_methods(f, c, fo, years, h, eng5, eng2)
        wf.insert(0, "target", tag)
        wf_all.append(wf)
        S["walk_forward"][tag] = {meth: rate(wf.loc[wf.method == meth, "outcome"]) for meth in picks}
        S["picks"][tag] = picks
    pd.concat(wf_all).to_csv(out_dir / "optimize_walkforward.csv", index=False)
    S["runtime_s"] = round(time.perf_counter() - t0, 1)
    with open(out_dir / "optimize_summary.json", "w") as fh:
        json.dump(S, fh, indent=1)
    if chart_png:
        chart(maps, out_dir / "chart_robustness.png")
    if not quiet:
        report(S)
    return S


def report(S: dict) -> None:
    print(f"data to {S['data_end']}; deployed rule: {S['deployed']}")
    for tag, (_, title) in TARGETS.items():
        r = S["robustness"][tag]
        d, nb, b = r["deployed"], r["neighbours"], r["best_in_sample"]
        print(f"\n[{title}]")
        print(f"  in-sample: deployed {d['k']}/{d['n']} = {d['p']:.0%}; its {nb['cells']} neighbours "
              f"{nb['p_min']:.0%}-{nb['p_max']:.0%} (median {nb['p_median']:.0%}); "
              f"best cell {b['rule']} {b['k']}/{b['n']} = {b['p']:.0%}")
        print(f"  out of sample {S['test_years'][0]}-{S['test_years'][1]}:")
        for meth, x in S["walk_forward"][tag].items():
            ci = f"[{x['ci'][0]:.0%}, {x['ci'][1]:.0%}]" if x["ci"] else ""
            p = f"{x['p']:.0%}" if x["p"] is not None else "-"
            print(f"    {meth:<16} {x['k']:>2}/{x['n']:<2}  {p:>4}  {ci}")
    print(f"\noptimize done in {S['runtime_s']}s")


if __name__ == "__main__":
    run()
