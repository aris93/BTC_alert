#!/usr/bin/env python3
"""BTC capitulation-dip monitor. Standard library only (runs on GitHub Actions / any box with python3).

Rules (walk-forward selected on 2012-2025 daily data, see research.py):
  CAPITULATION (L4): 90d drawdown <= -20%  AND  3-day return <= -20%
  FLUSH        (L3): 90d drawdown <= -20%  AND  7-day <= -10%  AND  3-day <= -15%
Cadence: L0 4h | L1 2h | L2 1h | L3 30m | L4 15m. A cheap price tripwire runs on every invocation
so a fast crash between scheduled checks forces an immediate full check.

Alerts (push via ntfy and/or Telegram): FLUSH, CAPITULATION, CLOSE-CONFIRMED / NOT-CONFIRMED,
REBOUND (+8% off post-signal low), BREAKDOWN (-15% below signal price), MONITOR-DOWN (4 failed fetches).

Usage:
  python monitor.py --once              # cron / GitHub Actions: run if due, else tripwire only
  python monitor.py --loop              # daemon with adaptive sleep
  python monitor.py --once --force      # full check now
  python monitor.py --test-alert        # verify phone notifications
Env: NTFY_TOPIC [NTFY_SERVER=https://ntfy.sh]  and/or  TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import time
import urllib.parse
import urllib.request

# ----------------------------------------------------------------------------- parameters
P = dict(
    dd_cap=-0.20, r3_cap=-0.20,                   # L4 capitulation
    dd_flush=-0.20, r7_flush=-0.10, r3_flush=-0.15,  # L3 flush in progress
    rebound=0.08,                                 # rebound alert: price >= post-signal low * (1+x)
    breakdown=-0.15,                              # breakdown alert: price <= signal price * (1+x)
    episode_days=14,                              # episode ends this long after the last L4 reading
)
CADENCE_MIN = {0: 240, 1: 120, 2: 60, 3: 30, 4: 15}
TRIPWIRE = {0: -0.04, 1: -0.03, 2: -0.025, 3: -0.02, 4: -0.02}  # move since last full check -> check now
LEVEL_NAME = {0: "CALM", 1: "WATCH", 2: "ARMED", 3: "FLUSH", 4: "CAPITULATION"}
# Historical context quoted in alerts (rule L4 on daily closes, 2012-2026; regenerate with research.py)
HIST = ("History (n=16 since 2012): +15% bounce before a further -15% in 13/16; "
        "median extra downside -4% (worst -38%); median 90d return +28%.")
HIST_RB = "History: after a +8% bounce the low was retested within 60d in 7/16 cases."
HIST_BD = "History: 5/16 signals saw >=15% extra downside within 90d (2013 x3, 2018-11, 2022-06)."

UA = {"User-Agent": "btc-capitulation-monitor/1.0"}


# ----------------------------------------------------------------------------- data sources
def _get(url: str, timeout: int = 20):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _binance(host: str, interval: str, limit: int):
    j = _get(f"https://{host}/api/v3/klines?symbol=BTCUSDT&interval={interval}&limit={limit}")
    return [(int(k[0]) // 1000, float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5])) for k in j]


def _kraken(interval: str, limit: int):
    iv = {"1d": 1440, "1h": 60}[interval]
    j = _get(f"https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval={iv}")
    if j.get("error"):
        raise RuntimeError(j["error"])
    rows = next(v for k, v in j["result"].items() if k != "last")
    return [(int(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[6])) for k in rows][-limit:]


def _coinbase(interval: str, limit: int):
    g = {"1d": 86400, "1h": 3600}[interval]
    j = _get(f"https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity={g}")
    rows = sorted(j, key=lambda k: k[0])  # [time, low, high, open, close, volume]
    return [(int(k[0]), float(k[3]), float(k[2]), float(k[1]), float(k[4]), float(k[5])) for k in rows][-limit:]


def _bitstamp(interval: str, limit: int):
    s = {"1d": 86400, "1h": 3600}[interval]
    j = _get(f"https://www.bitstamp.net/api/v2/ohlc/btcusd/?step={s}&limit={min(limit, 1000)}")
    out = []
    for k in j["data"]["ohlc"]:
        if isinstance(k, dict):
            out.append((int(k["timestamp"]), float(k["open"]), float(k["high"]), float(k["low"]),
                        float(k["close"]), float(k["volume"])))
        else:  # [timestamp, open, high, low, close, volume]
            out.append((int(k[0]), *map(float, k[1:6])))
    return sorted(out)


SOURCES = [
    ("binance", lambda iv, n: _binance("api.binance.com", iv, n)),
    ("binance-vision", lambda iv, n: _binance("data-api.binance.vision", iv, n)),
    ("kraken", _kraken),
    ("coinbase", _coinbase),
    ("bitstamp", _bitstamp),
]


def fetch(interval: str, limit: int, prefer: str | None = None):
    """Returns (source_name, candles) with candles = [(ts_sec, o, h, l, c, v)] oldest first."""
    order = sorted(SOURCES, key=lambda s: s[0] != prefer) if prefer else SOURCES
    errs = []
    for name, fn in order:
        try:
            rows = fn(interval, limit)
            if len(rows) >= min(limit, 100 if interval == "1d" else 24):
                return name, rows
            errs.append(f"{name}: only {len(rows)} rows")
        except Exception as e:  # noqa: BLE001
            errs.append(f"{name}: {type(e).__name__}: {e}")
    raise RuntimeError("all sources failed: " + " | ".join(errs))


# ----------------------------------------------------------------------------- features
def wilder_rsi(closes, n=14):
    """Same recursion as pandas ewm(alpha=1/n, adjust=False) used in research (capdetect.rsi_wilder)."""
    au = ad = None
    out = [None] * len(closes)
    cnt = 0
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        u, dn = max(d, 0.0), max(-d, 0.0)
        if au is None:
            au, ad = u, dn
        else:
            au = (1 - 1 / n) * au + u / n
            ad = (1 - 1 / n) * ad + dn / n
        cnt += 1
        if cnt >= n:
            out[i] = 100.0 if ad == 0 else 100 - 100 / (1 + au / ad)
    return out


def features(daily_closes: list) -> dict:
    """daily_closes: completed daily closes followed by ONE provisional value (current price)."""
    c = daily_closes
    t = len(c) - 1
    if t < 30:
        raise ValueError("need >= 31 daily closes")
    hi90 = max(c[max(0, t - 89): t + 1])
    return dict(
        price=c[t], hi90=hi90, dd90=c[t] / hi90 - 1,
        r3=c[t] / c[t - 3] - 1, r7=c[t] / c[t - 7] - 1,
        rsi14=wilder_rsi(c)[t],
    )


def level_of(f: dict) -> int:
    if f["dd90"] <= P["dd_cap"] and f["r3"] <= P["r3_cap"]:
        return 4
    if f["dd90"] <= P["dd_flush"] and f["r7"] <= P["r7_flush"] and f["r3"] <= P["r3_flush"]:
        return 3
    if f["dd90"] <= -0.15 and (f["r3"] <= -0.10 or f["r7"] <= -0.10):
        return 2
    if f["dd90"] <= -0.10 or f["r3"] <= -0.07 or f["r7"] <= -0.10:
        return 1
    return 0


# ----------------------------------------------------------------------------- state machine
def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(s: str | None):
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc) if s else None


def new_state() -> dict:
    return {"level": 0, "next_check": None, "last_check": None, "last_price": None, "episode": None,
            "flush": None, "history": []}


def _closes_since(hourly, t_from: dt.datetime, now: dt.datetime) -> list:
    """Closes of COMPLETED hourly candles that ended after t_from (wicks ignored on purpose:
    an 8% intra-hour wick bounce during a flush is noise, see replay of 2026-12-05 00:00)."""
    a, b = int(t_from.timestamp()), int(now.timestamp())
    return [h[4] for h in hourly if a < h[0] + 3600 <= b]


def evaluate(daily, hourly, state: dict, now: dt.datetime) -> tuple:
    """Pure function used by both the live monitor and the replay.
    daily: [(ts, o,h,l,c,v)] incl. the in-progress day last (appended from hourly if missing).
    hourly: recent hourly candles (intraday lows). Returns (state, alerts, features, level)."""
    alerts = []
    today = now.astimezone(dt.timezone.utc).date()
    day = lambda r: dt.datetime.fromtimestamp(r[0], dt.timezone.utc).date()  # noqa: E731
    rows = [r for r in daily if day(r) <= today]
    price = hourly[-1][4] if hourly else rows[-1][4]
    if day(rows[-1]) < today:
        rows = rows + [(int(now.timestamp()), price, price, price, price, 0.0)]
    closes = [r[4] for r in rows[:-1]] + [price]
    f = features(closes)
    lvl = level_of(f)
    ep, fl = state.get("episode"), state.get("flush")
    last_check = _parse(state.get("last_check"))

    # expire a finished episode before anything else
    if ep and (now - _parse(ep["last_l4"])).days > P["episode_days"]:
        state.setdefault("history", []).append(ep)
        ep = None

    # FLUSH heads-up: level 3 without an active capitulation episode, once per flush window
    if lvl >= 3:
        if lvl == 3 and not ep and (not fl or (now - _parse(fl["last_seen"])).days > P["episode_days"]):
            fl = {"start": _iso(now), "price": price}
            alerts.append(("FLUSH", 4, f"BTC flush in progress: ${price:,.0f} | 90d dd {f['dd90']:.1%} | "
                                       f"3d {f['r3']:.1%} | 7d {f['r7']:.1%} | RSI {f['rsi14']:.0f}. "
                                       f"Capitulation trigger = 3d <= -20% (below ~${closes[-4] * 0.8:,.0f} "
                                       f"today). Checks every 30 min."))
        if fl:
            fl["last_seen"] = _iso(now)

    # CAPITULATION: first L4 reading opens an episode
    if lvl == 4:
        if not ep:
            ep = {"signal_time": _iso(now), "signal_price": price, "signal_day": str(today), "low": price,
                  "low_time": _iso(now), "last_l4": _iso(now), "rebound_sent": False, "breakdown_sent": False,
                  "close_checked": False}
            alerts.append(("CAPITULATION", 5, f"BTC CAPITULATION signal: ${price:,.0f} | 90d dd {f['dd90']:.1%} | "
                                              f"3d {f['r3']:.1%} | RSI {f['rsi14']:.0f}. Intraday trigger; "
                                              f"daily-close check after 00:00 UTC. {HIST}"))
        ep["last_l4"] = _iso(now)

    # episode tracking: post-signal low, close confirmation, rebound, breakdown
    if ep:
        t_from = max(_parse(ep["signal_time"]), last_check) if last_check else _parse(ep["signal_time"])
        new_closes = _closes_since(hourly, t_from, now)
        if new_closes and min(new_closes) < ep["low"]:
            ep["low"], ep["low_time"] = min(new_closes), _iso(now)
        ep["wick_low"] = min([ep.get("wick_low", ep["low"])] + [h[3] for h in hourly if h[0] + 3600 > int(t_from.timestamp())])
        last_close = new_closes[-1] if new_closes else None
        sp = ep["signal_price"]
        if not ep["close_checked"] and str(today) > ep["signal_day"]:
            idx = [i for i, r in enumerate(rows) if str(day(r)) == ep["signal_day"]]
            if idx:
                fc = features([r[4] for r in rows[: idx[0] + 1]])
                ok = level_of(fc) == 4
                alerts.append(("CLOSE-CONFIRMED" if ok else "CLOSE-NOT-CONFIRMED", 3,
                               f"Signal day {ep['signal_day']} closed ${fc['price']:,.0f} (3d {fc['r3']:.1%}, "
                               f"90d dd {fc['dd90']:.1%}): " + (
                                   "capitulation confirmed on the daily close." if ok else
                                   "trigger was intraday only; historical stats are for close signals.")))
            ep["close_checked"] = True
        if last_close and not ep["rebound_sent"] and last_close >= ep["low"] * (1 + P["rebound"]):
            ep["rebound_sent"] = True
            alerts.append(("REBOUND", 4, f"BTC rebound: 1h close ${last_close:,.0f} = +{last_close / ep['low'] - 1:.1%} "
                                         f"off the lowest 1h close ${ep['low']:,.0f} (wick low ${ep['wick_low']:,.0f}); "
                                         f"{last_close / sp - 1:+.1%} vs signal ${sp:,.0f}. {HIST_RB}"))
        if last_close and not ep["breakdown_sent"] and last_close <= sp * (1 + P["breakdown"]):
            ep["breakdown_sent"] = True
            alerts.append(("BREAKDOWN", 5, f"BTC breakdown: 1h close ${last_close:,.0f} is {last_close / sp - 1:.1%} "
                                           f"below the capitulation signal (${sp:,.0f}). {HIST_BD}"))

    # effective cadence: keep 15 min for 24h after a signal, 30 min until 72h
    eff = lvl
    if ep:
        age_h = (now - _parse(ep["signal_time"])).total_seconds() / 3600
        eff = max(lvl, 4 if age_h < 24 else 3 if age_h < 72 else 0)
    state.update(level=lvl, eff_level=eff, last_check=_iso(now), last_price=price, episode=ep, flush=fl,
                 next_check=_iso(now + dt.timedelta(minutes=CADENCE_MIN[eff])), features=f)
    return state, alerts, f, lvl


def tripwire_due(state: dict, price: float) -> bool:
    lp = state.get("last_price")
    if not lp:
        return True
    lvl = state.get("eff_level", state.get("level", 0))
    move = price / lp - 1
    ep = state.get("episode")
    if move <= TRIPWIRE[lvl]:
        return True
    if ep and not ep["rebound_sent"] and price >= ep["low"] * (1 + P["rebound"]):
        return True
    return False


# ----------------------------------------------------------------------------- notify
def notify(kind: str, prio: int, msg: str) -> None:
    print(f"[ALERT {kind}] {msg}", flush=True)
    topic = os.environ.get("NTFY_TOPIC")
    if topic:
        server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
        req = urllib.request.Request(f"{server}/{topic}", data=msg.encode(), method="POST",
                                     headers={**UA, "Title": f"BTC {kind}", "Priority": str(prio),
                                              "Tags": "chart_with_downwards_trend" if kind in (
                                                  "FLUSH", "CAPITULATION", "BREAKDOWN") else "chart_with_upwards_trend"})
        try:
            urllib.request.urlopen(req, timeout=20).read()
        except Exception as e:  # noqa: BLE001
            print(f"ntfy failed: {e}", file=sys.stderr)
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if tok and chat:
        data = urllib.parse.urlencode({"chat_id": chat, "text": f"BTC {kind}\n{msg}"}).encode()
        try:
            urllib.request.urlopen(urllib.request.Request(
                f"https://api.telegram.org/bot{tok}/sendMessage", data=data, headers=UA), timeout=20).read()
        except Exception as e:  # noqa: BLE001
            print(f"telegram failed: {e}", file=sys.stderr)


# ----------------------------------------------------------------------------- runner
def load_state(path: str) -> dict:
    try:
        with open(path) as fh:
            return json.load(fh)
    except FileNotFoundError:
        return new_state()


def save_state(path: str, s: dict) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    s["history"] = s.get("history", [])[-20:]
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(s, fh, indent=1, default=str)
    os.replace(tmp, path)


def run_once(state_path: str, force: bool = False, quiet: bool = False, now: dt.datetime | None = None,
             fetcher=None) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    fetcher = fetcher or fetch
    s = load_state(state_path)
    due = force or not s.get("next_check") or now >= _parse(s["next_check"])
    try:
        src_h, hourly = fetcher("1h", 72, s.get("source"))
    except Exception as e:  # noqa: BLE001  -- never fail silently: alert after ~1h of blindness
        s["fail_count"] = s.get("fail_count", 0) + 1
        print(f"{_iso(now)} data fetch failed ({s['fail_count']}x): {e}", file=sys.stderr)
        if s["fail_count"] == 4:
            notify("MONITOR-DOWN", 4, f"No exchange data for 4 consecutive runs. Last error: {str(e)[:150]}")
        save_state(state_path, s)
        return s
    if s.get("fail_count", 0) >= 4:
        notify("MONITOR-OK", 2, "Exchange data is back; monitoring resumed.")
    s["fail_count"] = 0
    if not due and not tripwire_due(s, hourly[-1][4]):
        if not quiet:
            print(f"{_iso(now)} not due (next {s['next_check']}), price {hourly[-1][4]:,.0f}, level "
                  f"{LEVEL_NAME[s.get('eff_level', 0)]}")
        return s
    src_d, daily = fetcher("1d", 400, src_h)
    s, alerts, f, lvl = evaluate(daily, hourly, s, now)
    s["source"] = src_d
    print(f"{_iso(now)} [{src_d}] ${f['price']:,.0f} dd90 {f['dd90']:.1%} r3 {f['r3']:.1%} r7 {f['r7']:.1%} "
          f"RSI {f['rsi14']:.0f} -> {LEVEL_NAME[lvl]} (cadence {CADENCE_MIN[s['eff_level']]}m, next {s['next_check']})")
    for kind, prio, msg in alerts:
        notify(kind, prio, msg)
    save_state(state_path, s)
    return s


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--state", default="state/monitor_state.json")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--test-alert", action="store_true")
    a = ap.parse_args()
    if a.test_alert:
        notify("TEST", 3, "btc-capitulation-monitor: notifications work.")
        return
    if a.loop:
        while True:
            try:
                s = run_once(a.state, quiet=True)
                lvl = s.get("eff_level", 0)
            except Exception as e:  # noqa: BLE001
                print(f"error: {e}", file=sys.stderr)
                lvl = 0
            time.sleep(min(CADENCE_MIN[lvl] * 60, 15 * 60))  # tripwire at most every 15 min
    run_once(a.state, force=a.force)


if __name__ == "__main__":
    main()
