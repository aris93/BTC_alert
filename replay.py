"""Replay the live monitor (monitor.py) on real Binance data, invoked every 15 minutes like the GitHub Action,
with its state saved to disk between runs.

  crash episode : 3 Dec 00:15 -> 8 Dec 12:00 2026 UTC (BTC + 7 alts, 1h closes)
  breakouts     : daily rollovers 15 Aug -> 30 Sep 2026

  python replay.py                 both replays -> out/replay_v2_alerts.json and out/chart_dec2026_v2.png
  python replay.py --seed-state    also write the crash replay's final state to state/monitor_state.json
                                   (the deployable seed: the 4 Dec episode with its 5 Dec BUY)
  python replay.py --no-chart      skip the chart (no matplotlib needed)

Inputs (data/): btc_daily_close_qvol_2025-06-01.txt (Binance BTCUSDT daily close, quote volume in $M) and
hourly_closes_2026-12-03.json (Binance 1h closes of BTC and the 7 alts from 3 Dec 2026 00:00 UTC)."""
import argparse
import contextlib
import datetime as dt
import io
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import monitor as M  # noqa: E402

D = ROOT / "data"
UTC = dt.timezone.utc


def load_daily():
    vals = open(D / "btc_daily_close_qvol_2025-06-01.txt").read().split()
    t0 = int(dt.datetime(2025, 6, 1, tzinfo=UTC).timestamp())
    out = []
    for k, v in enumerate(vals):
        c, q = map(float, v.split(","))
        out.append((t0 + 86400 * k, c, c, c, c, 0.0, q * 1e6))
    return out


def load_hourly():
    h = json.load(open(D / "hourly_closes_2026-12-03.json"))
    t0 = int(dt.datetime(2026, 12, 3, tzinfo=UTC).timestamp())
    return {a: [(t0 + 3600 * k, x, x, x, x, 0.0, 0.0) for k, x in enumerate(map(float, h[a].split()))]
            for a in ["BTC", *M.ALTS]}


DAILY, HOURLY = load_daily(), load_hourly()


def fetchers(clock):
    def fetcher(asset, interval, limit, prefer=None):
        n = int(clock["t"].timestamp())
        if interval == "1d":
            return "replay", [r for r in DAILY if r[0] + 86400 <= n][-limit:]
        bars = [b for b in HOURLY[asset] if b[0] + 3600 <= n][-limit:]
        if not bars and asset == "BTC":   # outside the hourly window: one synthetic bar at the last daily close
            c = [r for r in DAILY if r[0] + 86400 <= n][-1][4]
            bars = [(n // 3600 * 3600 - 3600, c, c, c, c, 0.0, 0.0)]
        return "replay", bars

    def alt_fetcher(prefer=None):
        return {a: fetcher(a, "1h", 72)[1] for a in M.ALTS}
    return fetcher, alt_fetcher


def run(start, end, state_path, step_min=15):
    """Call monitor.run_once every step_min minutes from start to end. Returns [(time, kind, msg)] sent."""
    clock = {"t": start}
    fetcher, alt_fetcher = fetchers(clock)
    sent, M_notify = [], M.notify
    M.notify = lambda kind, prio, msg: sent.append((clock["t"].strftime("%Y-%m-%d %H:%M UTC"), kind, msg))
    try:
        while clock["t"] <= end:
            M.run_once(state_path, quiet=True, now=clock["t"], fetcher=fetcher, alt_fetcher=alt_fetcher)
            clock["t"] += dt.timedelta(minutes=step_min)
    finally:
        M.notify = M_notify
    return sent


def chart(cr, path):
    """BTC and the alt basket (median of 7 alts, indexed) with the crash setup and the green dot."""
    import statistics
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt
    ts = [dt.datetime.fromtimestamp(b[0] + 3600, UTC) for b in HOURLY["BTC"]]
    btc = [b[4] for b in HOURLY["BTC"]]
    base = {a: HOURLY[a][0][4] for a in M.ALTS}
    basket = [statistics.median(HOURLY[a][k][4] / base[a] * 100 for a in M.ALTS) for k in range(len(ts))]
    fig, (ax, ax2) = plt.subplots(2, 1, figsize=(10, 5.8), dpi=160, sharex=True, gridspec_kw=dict(height_ratios=[1, 1]))
    ax.plot(ts, btc, color="#191919", lw=1.2)
    ax2.plot(ts, basket, color="#191919", lw=1.2)
    col = {"CRASH-SETUP": "#f2a600", "REBOUND-BUY": "#00b894"}
    for t, k, m in cr:
        if k not in col:
            continue
        tt = dt.datetime.strptime(t, "%Y-%m-%d %H:%M UTC").replace(tzinfo=UTC)
        i = max(j for j, x in enumerate(ts) if x <= tt)
        for a_, y in ((ax, btc[i]), (ax2, basket[i])):
            a_.scatter([ts[i]], [y], s=85, color=col[k], edgecolor="white", linewidth=2, zorder=3)
        lab = "crash setup (don't buy)" if k == "CRASH-SETUP" else "REBOUND-BUY (green dot)"
        ax.annotate(f"{lab}  {tt:%d %b %H:%M} UTC  ${btc[i]:,.0f}", (ts[i], btc[i]),
                    xytext=(10, 10) if k == "CRASH-SETUP" else (10, -22), textcoords="offset points", fontsize=8)
    ax.set_title("Monitor replay, 3–8 Dec 2026: alert when BTC is +3% and the alt basket +5% off their lows",
                 fontsize=10.5, loc="left")
    ax.set_ylabel("BTC (USD)", fontsize=9, color="#666666")
    ax2.set_ylabel("alt basket, median\n(3 Dec 00:00 = 100)", fontsize=9, color="#666666")
    for a_ in (ax, ax2):
        a_.grid(True, color="#e6e6e6", lw=0.6)
        a_.tick_params(labelsize=8, colors="#666666")
        for s_ in ("top", "right"):
            a_.spines[s_].set_visible(False)
        for s_ in ("left", "bottom"):
            a_.spines[s_].set_color("#cccccc")
    ax2.xaxis.set_major_formatter(mdates.DateFormatter("%d %b"))
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seed-state", action="store_true", help="write the crash replay's final state to "
                                                                 "state/monitor_state.json")
    ap.add_argument("--no-chart", action="store_true")
    a = ap.parse_args()
    os.makedirs(ROOT / "out", exist_ok=True)
    with tempfile.TemporaryDirectory() as td:
        with contextlib.redirect_stdout(io.StringIO()):
            bo = run(dt.datetime(2026, 8, 15, tzinfo=UTC), dt.datetime(2026, 9, 30, tzinfo=UTC), f"{td}/bo.json", 360)
            cr = run(dt.datetime(2026, 12, 3, 0, 15, tzinfo=UTC), dt.datetime(2026, 12, 8, 12, 0, tzinfo=UTC),
                     f"{td}/cr.json")
        print("BREAKOUT replay (daily rollovers 15 Aug - 30 Sep 2026):")
        for t, k, m in bo:
            print(f"  {t}  {k:<16} {m[:150]}")
        print("CRASH replay (3 Dec 00:15 - 8 Dec 12:00 UTC, every 15 min):")
        for t, k, m in cr:
            print(f"  {t}  {k:<16} {m[:230]}")
        st = json.load(open(f"{td}/cr.json"))
        print("final state episode:", json.dumps({k: v for k, v in st["episode"].items() if k != "alt_lows"})[:400])
        if a.seed_state:
            shutil.copyfile(f"{td}/cr.json", ROOT / "state" / "monitor_state.json")
            print("seeded state/monitor_state.json")
    json.dump({"breakout": bo, "crash": cr}, open(ROOT / "out" / "replay_v2_alerts.json", "w"), indent=1)
    if not a.no_chart:
        chart(cr, ROOT / "out" / "chart_dec2026_v2.png")
        print("chart written: out/chart_dec2026_v2.png")


if __name__ == "__main__":
    main()
