"""Replay the previous live monitor (monitor_capitulation.py: adaptive cadence + tripwire + capitulation
alerts) over historical candles. The current monitor (monitor.py) has its own replay: replay.py.

  python replay_capitulation.py --snapshot   the chat's replay: 15 Nov -> 7 Dec 2026, 4h bars to 1 Dec, 1h after,
                                             last bar treated as in progress   -> out/snapshot_20261207/
  python replay_capitulation.py              fresh data: 1h bars, 15 Nov 2026 -> latest completed hour -> out/
  python replay_capitulation.py --start 2026-11-01 --end 2026-12-07 [--seed-state]

Checks happen at candle closes (the live monitor ran every 15 min, so live alerts can come up to ~45 min
earlier on 1h bars). --seed-state writes the final state to state/monitor_state_capitulation.json.
"""
from __future__ import annotations

import argparse
import bisect
import datetime as dt
import json
import os
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from data_io import load_daily, load_binance_daily, load_intraday, D, SNAPSHOT, ROOT  # noqa: E402
import monitor_capitulation as M  # noqa: E402

OUT = ROOT / "out"


def monitor_daily(data_dir=D) -> pd.Series:
    """Daily closes as the live monitor sees them: Binance BTCUSDT closes, Coin Metrics before Binance existed."""
    b = load_binance_daily(data_dir)["close"]
    cm = load_daily(data_dir)["close"]
    return pd.concat([cm[cm.index < b.index.min()], b]).sort_index()


def snapshot_bars(data_dir=SNAPSHOT) -> pd.DataFrame:
    """The chat's replay input: 4h candles before 2 Dec 2026, 1h candles from 2 Dec."""
    h4 = load_intraday(Path(data_dir) / "binance_4h.csv", 4)
    h1 = load_intraday(Path(data_dir) / "binance_1h.csv", 1)
    cut = pd.Timestamp("2026-12-02", tz="UTC")
    return pd.concat([h4[h4.ts < cut], h1[h1.ts >= cut]]).reset_index(drop=True)


def hourly_bars(data_dir=D, start=None, end=None) -> pd.DataFrame:
    h1 = load_intraday(Path(data_dir) / "binance_1h.csv", 1)
    if start is not None:
        h1 = h1[h1.ts >= pd.Timestamp(start, tz="UTC")]
    if end is not None:
        h1 = h1[h1.ts < pd.Timestamp(end, tz="UTC") + pd.Timedelta(days=1)]
    return h1.reset_index(drop=True)


def run_replay(bars: pd.DataFrame, daily_close: pd.Series, last_in_progress: bool = False,
               max_daily: int | None = None, state: dict | None = None, mon=None):
    """Run monitor.evaluate() exactly as run_once() schedules it, at each candle close.

    bars: ts/end (UTC) + open/high/low/close/volume. daily_close: closes indexed by naive UTC date.
    max_daily: pass only the last N completed days (the live monitor fetches 400); None = all history.
    mon: the monitor module to replay (default: monitor_capitulation.py; legacy.load_chat_monitor() for the
    chat's version).
    Returns (log DataFrame, alerts list, final state)."""
    M = mon or globals()["M"]
    day_ts = [int(pd.Timestamp(i).tz_localize("UTC").timestamp()) for i in daily_close.index]
    day_ord = [pd.Timestamp(i).toordinal() for i in daily_close.index]
    daily_rows = [(t, c, c, c, c, 0.0) for t, c in zip(day_ts, map(float, daily_close.to_numpy()))]
    rows = list(zip((int(t.timestamp()) for t in bars.ts), bars.open.astype(float), bars.high.astype(float),
                    bars.low.astype(float), bars.close.astype(float), bars.volume.astype(float)))
    ends = [t.to_pydatetime() for t in bars.end]
    state = state or M.new_state()
    log, alerts_all = [], []
    last = len(rows) - 1
    for i in range(len(rows)):
        now = ends[i]
        if last_in_progress and i == last:          # last candle still open: "now" = its open + 5 min
            now = (bars.ts.iloc[i] + pd.Timedelta(minutes=5)).to_pydatetime()
        hourly = rows[max(0, i - 71): i + 1]
        price = hourly[-1][4]
        due = (state["next_check"] is None) or (now >= M._parse(state["next_check"]))
        trip = (not due) and M.tripwire_due(state, price)
        if not (due or trip):
            continue
        j = bisect.bisect_left(day_ord, now.date().toordinal())     # completed days before today
        daily = daily_rows[(0 if max_daily is None else max(0, j - max_daily)): j]
        state, alerts, f, lvl = M.evaluate(daily, hourly, state, now)
        log.append(dict(time=now.strftime("%m-%d %H:%M"), why="tripwire" if trip else "scheduled", price=round(price),
                        dd90=round(f["dd90"], 3), r3=round(f["r3"], 3), r7=round(f["r7"], 3), rsi=round(f["rsi14"], 1),
                        level=M.LEVEL_NAME[lvl], cadence_min=M.CADENCE_MIN[state["eff_level"]],
                        alerts=",".join(a[0] for a in alerts), ts=now.strftime("%Y-%m-%dT%H:%M:%SZ")))
        for a in alerts:
            alerts_all.append(dict(time=now.strftime("%Y-%m-%d %H:%M UTC"), kind=a[0], price=round(price), msg=a[1:]))
    return pd.DataFrame(log), alerts_all, state


def chart_replay(bars: pd.DataFrame, lg: pd.DataFrame, alerts_all: list, path, title: str) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt
    import matplotlib.ticker
    t = pd.to_datetime(lg.ts, utc=True)
    fig, (ax, ax2) = plt.subplots(2, 1, figsize=(10, 5.6), dpi=160, sharex=True,
                                  gridspec_kw=dict(height_ratios=[3.2, 1]))
    ax.plot(bars.end, bars.close, color="#191919", lw=1.1, zorder=1)
    wl = bars.loc[bars.low.idxmin()]
    half = (wl.end - wl.ts) / 2
    marks = [(a["time"], a["kind"], a["price"]) for a in alerts_all if a["kind"] in ("FLUSH", "CAPITULATION", "REBOUND")]
    col = {"FLUSH": "#f2a600", "CAPITULATION": "#257de0", "REBOUND": "#00b894"}
    off = {"FLUSH": (10, 26, "left"), "CAPITULATION": (-12, -4, "right"), "REBOUND": (10, -26, "left")}
    for tm, k, p in marks:
        tm = pd.Timestamp(tm.replace(" UTC", ""), tz="UTC")
        ax.scatter([tm], [p], s=80, color=col[k], edgecolor="white", linewidth=2, zorder=3)
        ax.annotate(f"{k}  {tm:%d %b %H:%M} UTC  ${p:,.0f}", (tm, p), xytext=off[k][:2], textcoords="offset points",
                    fontsize=8, color="#191919", ha=off[k][2])
    ax.scatter([wl.ts + half], [wl.low], s=60, marker="v", color="#666666", zorder=3)
    ax.annotate(f"wick low ${wl.low:,.0f}  {wl.ts:%d %b %H}:xx", (wl.ts, wl.low), xytext=(8, -4),
                textcoords="offset points", fontsize=8, color="#666666")
    ax.set_title(title, fontsize=10.5, loc="left", color="#191919")
    ax.set_ylabel("price (USD)", fontsize=9, color="#666666")
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:,.0f}"))
    ax2.step(t, lg.cadence_min, where="post", color="#257de0", lw=1.6)
    ax2.set_yscale("log")
    ax2.set_yticks([15, 30, 60, 120, 240])
    ax2.set_yticklabels(["15m", "30m", "1h", "2h", "4h"])
    ax2.yaxis.set_minor_locator(matplotlib.ticker.NullLocator())
    ax2.invert_yaxis()
    ax2.set_ylabel("check every", fontsize=9, color="#666666")
    for a in (ax, ax2):
        a.grid(True, color="#e6e6e6", lw=0.6)
        a.tick_params(labelsize=8, colors="#666666")
        for sp in ("top", "right"):
            a.spines[sp].set_visible(False)
        for sp in ("left", "bottom"):
            a.spines[sp].set_color("#cccccc")
    ax2.xaxis.set_major_formatter(mdates.DateFormatter("%d %b"))
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--snapshot", action="store_true", help="reproduce the chat's replay from its frozen inputs")
    ap.add_argument("--start", default="2026-11-15")
    ap.add_argument("--end", default=None, help="last day to include (default: latest data)")
    ap.add_argument("--seed-state", action="store_true",
                    help="write the final state to state/monitor_state_capitulation.json")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args()
    if a.snapshot:
        bars, daily = snapshot_bars(), load_daily(SNAPSHOT)["close"]
        out_dir, last_open = OUT / "snapshot_20261207", True
        title = "Monitor replay, 15 Nov – 7 Dec 2026 (BTCUSDT; 4h bars to 1 Dec, 1h after)"
    else:
        bars, daily = hourly_bars(D, a.start, a.end), monitor_daily(D)
        out_dir, last_open = OUT, False
        title = (f"Monitor replay, {bars.ts.iloc[0]:%d %b} – {bars.end.iloc[-1]:%d %b %Y %H:%M} UTC "
                 f"(BTCUSDT 1h bars)")
    out_dir.mkdir(parents=True, exist_ok=True)
    lg, alerts_all, state = run_replay(bars, daily, last_in_progress=last_open)
    tag = "dec2026" if a.snapshot else "recent"
    if not a.quiet:
        pd.set_option("display.width", 220)
        pd.set_option("display.max_rows", 400)
        print(lg.drop(columns="ts").to_string(index=False))
    print("\nALERTS:")
    for x in alerts_all:
        print(f" {x['time']}  {x['kind']:<20} ${x['price']:,}  {x['msg'][1][:160]}")
    print(f"\nfull checks: {len(lg)} (scheduled {int((lg.why == 'scheduled').sum())}, "
          f"tripwire {int((lg.why == 'tripwire').sum())})")
    lg.to_csv(out_dir / f"replay_{tag}_log.csv", index=False)
    with open(out_dir / f"replay_{tag}_alerts.json", "w") as fh:
        json.dump(alerts_all, fh, indent=1, default=str)
    chart_replay(bars, lg, alerts_all, out_dir / f"chart_{tag}_replay.png", title)
    print(f"wrote {out_dir / f'replay_{tag}_alerts.json'} and chart_{tag}_replay.png")
    if a.seed_state:
        os.makedirs(ROOT / "state", exist_ok=True)
        M.save_state(str(ROOT / "state" / "monitor_state_capitulation.json"), state)
        print("seeded state/monitor_state_capitulation.json:", json.dumps(state["episode"], default=str)[:300])


if __name__ == "__main__":
    main()
