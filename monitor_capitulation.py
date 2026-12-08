#!/usr/bin/env python3
"""BTC capitulation-dip monitor: the PREVIOUS live monitor, replaced on 8 Dec 2026 by monitor.py (crash-rebound +
breakout alerts). Kept unchanged for replay_capitulation.py, intraday_backtest.py and the tests. Run on its own it
reads and writes state/monitor_state_capitulation.json, never the live monitor's state. Standard library only.

Rules (walk-forward selected on 2012-2025 daily data, see research.py):
  CAPITULATION (L4): 90d drawdown <= -20%  AND  3-day return <= -20%
  FLUSH        (L3): 90d drawdown <= -20%  AND  7-day <= -10%  AND  3-day <= -15%
Cadence: L0 4h | L1 2h | L2 1h | L3 30m | L4 15m. A cheap price tripwire runs on every invocation
so a fast crash between scheduled checks forces an immediate full check.

Alerts (push via ntfy and/or Telegram): FLUSH, CAPITULATION, CLOSE-CONFIRMED / NOT-CONFIRMED,
REBOUND (+8% off post-signal low), BREAKDOWN (-15% below the confirmed close, or the trigger before the close),
MONITOR-DOWN (4 failed fetches).

Usage:
  python monitor.py --once              # cron / GitHub Actions / Windows task: run if due, else tripwire only
  python monitor.py --loop              # daemon with adaptive sleep
  python monitor.py --once --force      # full check now
  python monitor.py --once --force --dry-run   # full check, print alerts, push nothing
  python monitor.py --status            # show the saved state (no network)
  python monitor.py --test-alert        # verify phone notifications
  python monitor.py --once --log state/monitor.log   # append output to a log file (windows_task.py uses this)
Env, or alerts.env next to this file (see alerts.env.example), any of:
  NTFY_TOPIC [NTFY_SERVER=https://ntfy.sh]  |  TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID  |
  SMTP_USER + SMTP_PASSWORD [EMAIL_TO, SMTP_HOST=smtp.gmail.com, SMTP_PORT=465]  (Gmail: an app password)
Each send is tried 3 times; an alert that still fails is kept in the state file and re-sent on later runs
for up to 24h.
"""
from __future__ import annotations

import argparse
import datetime as dt
import getpass
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage

# ----------------------------------------------------------------------------- parameters
P = dict(
    dd_cap=-0.20, r3_cap=-0.20,                   # L4 capitulation
    dd_flush=-0.20, r7_flush=-0.10, r3_flush=-0.15,  # L3 flush in progress
    rebound=0.08,                                 # rebound alert: price >= post-signal low * (1+x)
    breakdown=-0.15,                              # breakdown alert: price <= confirmed close (or trigger) * (1+x)
    episode_days=14,                              # episode ends this long after the last L4 daily close
    retrigger=-0.05,                              # after an unconfirmed trigger: next one needs 24h or a price x lower
)
CADENCE_MIN = {0: 240, 1: 120, 2: 60, 3: 30, 4: 15}
TRIPWIRE = {0: -0.04, 1: -0.03, 2: -0.025, 3: -0.02, 4: -0.02}  # move since last full check -> check now
LEVEL_NAME = {0: "CALM", 1: "WATCH", 2: "ARMED", 3: "FLUSH", 4: "CAPITULATION"}
HERE = os.path.dirname(os.path.abspath(__file__))
# Historical context quoted in alerts (rule L4 on daily closes since 2012). research.py rewrites
# out/monitor_hist.json from the latest data; these constants are the fallback (2026-12-07 data).
HIST = ("History (n=16 since 2012): +15% bounce before a further -15% in 13/16; "
        "median extra downside -4% (worst -38%); median 90d return +29%.")
HIST_RB = "History: after a +8% bounce the low was retested within 60d in 7/16 cases."
HIST_BD = "History: 5/16 signals saw >=15% extra downside within 90d (2013 x3, 2018-11, 2022-06)."
try:
    with open(os.path.join(HERE, "out", "monitor_hist.json")) as _fh:
        _h = json.load(_fh)
    HIST, HIST_RB, HIST_BD = _h["HIST"], _h["HIST_RB"], _h["HIST_BD"]
except (OSError, ValueError, KeyError):
    pass

UA = {"User-Agent": "btc-capitulation-monitor/1.0"}
DRY_RUN = False                                   # --dry-run: print alerts, push nothing
MAX_AGE_S = {"1h": 2.5 * 3600, "1d": 2 * 86400}   # newest candle older than this = stale source
CONFIG = os.path.join(HERE, "alerts.env")         # KEY=VALUE lines for the keys below; the environment wins
CONFIG_KEYS = ("NTFY_TOPIC", "NTFY_SERVER", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
               "SMTP_USER", "SMTP_PASSWORD", "EMAIL_TO", "SMTP_HOST", "SMTP_PORT")
RETRY_S = 3                                       # notify: wait n * RETRY_S seconds before retry n
OUTBOX_H = 24                                     # an alert that failed to send is retried for this long
CA_EXTRA = os.path.join(HERE, "certs", "isrg_roots.pem")  # trusted on top of the system store, see _ctx()
_CTX = None


def _ctx() -> ssl.SSLContext:
    """System trust store plus certs/isrg_roots.pem. Windows installs root certificates only on demand, so a PC
    can lack ISRG Root X2 and then Python rejects Let's Encrypt's newer chains (ntfy.sh since late 2026)."""
    global _CTX
    if _CTX is None:
        _CTX = ssl.create_default_context()
        if os.path.exists(CA_EXTRA):
            _CTX.load_verify_locations(cafile=CA_EXTRA)
    return _CTX


# ----------------------------------------------------------------------------- data sources
def _get(url: str, timeout: int = 20):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout, context=_ctx()) as r:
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
    """Returns (source_name, candles) with candles = [(ts_sec, o, h, l, c, v)] oldest first.
    A source whose newest candle is stale (exchange maintenance, cached response) is skipped."""
    order = sorted(SOURCES, key=lambda s: s[0] != prefer) if prefer else SOURCES
    errs = []
    for name, fn in order:
        try:
            rows = fn(interval, limit)
            if len(rows) < min(limit, 100 if interval == "1d" else 24):
                errs.append(f"{name}: only {len(rows)} rows")
                continue
            age = time.time() - rows[-1][0]
            if age > MAX_AGE_S[interval]:
                errs.append(f"{name}: stale, newest candle {age / 3600:.1f}h old")
                continue
            return name, rows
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


def _new_episode(now: dt.datetime, price: float, signal_day: str, confirmed=None) -> dict:
    return {"signal_time": _iso(now), "signal_price": price, "signal_day": signal_day, "low": price,
            "low_time": _iso(now), "last_l4": _iso(now), "rebound_sent": False, "breakdown_sent": False,
            "close_checked": confirmed is not None, "confirmed": confirmed, "ref_price": price,
            "last_confirmed_day": signal_day if confirmed else None}


def _upgrade(ep: dict) -> dict:
    """Episodes saved by the first version (no confirmation fields) keep working."""
    if "confirmed" not in ep:
        ep["confirmed"] = True if ep.get("close_checked") else None
        ep["ref_price"] = ep["signal_price"]
        ep["last_confirmed_day"] = ep["last_l4"][:10] if ep["confirmed"] else None
    return ep


def evaluate(daily, hourly, state: dict, now: dt.datetime) -> tuple:
    """Pure function used by both the live monitor and the replay.
    daily: [(ts, o,h,l,c,v)] incl. the in-progress day last (appended from hourly if missing).
    hourly: recent hourly candles (intraday lows). Returns (state, alerts, features, level).

    Episodes follow the research definition (capdetect.episodes on daily closes): an episode is opened by
    the first L4 reading (intraday preview or a daily close), kept alive only by L4 *daily closes*, and
    ends episode_days after the last one. An intraday trigger that the daily close does not confirm ends
    at that close check, so the next capitulation leg alerts again instead of being absorbed."""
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
    ep = _upgrade(ep) if ep else None
    last_check = _parse(state.get("last_check"))
    hist = state.setdefault("history", [])

    # daily-close view: the level of the last completed day on its close
    done = rows[:-1]
    yday = str(day(done[-1])) if done else ""
    fy = features([r[4] for r in done]) if len(done) > 31 else None
    y_l4 = fy is not None and level_of(fy) == 4

    # 1) close check of an intraday trigger (first check after its day closed)
    if ep and not ep["close_checked"] and str(today) > ep["signal_day"]:
        idx = [i for i, r in enumerate(rows) if str(day(r)) == ep["signal_day"]]
        if idx:
            fc = features([r[4] for r in rows[: idx[0] + 1]])
            ok = level_of(fc) == 4
            ep["close_checked"], ep["confirmed"] = True, ok
            if ok:
                ep["ref_price"], ep["last_confirmed_day"] = fc["price"], ep["signal_day"]
            alerts.append(("CLOSE-CONFIRMED" if ok else "CLOSE-NOT-CONFIRMED", 5 if ok else 3,
                           f"Signal day {ep['signal_day']} closed ${fc['price']:,.0f} (3d {fc['r3']:.1%}, "
                           f"90d dd {fc['dd90']:.1%}): " + (
                               f"capitulation confirmed on the daily close (the entry the history above measures). "
                               f"Breakdown alert now below ${fc['price'] * (1 + P['breakdown']):,.0f}." if ok else
                               "trigger was intraday only and is closed; a new trigger will alert again.")))
            if not ok:
                ep["end"] = "not confirmed on the daily close"
                hist.append(ep)
                ep = None
        elif (today - dt.date.fromisoformat(ep["signal_day"])).days > 2:     # close never became available
            ep["end"] = "daily close unavailable"
            hist.append(ep)
            ep = None

    # 2) a confirmed episode lives while L4 closes keep coming within episode_days of each other
    if y_l4 and ep and ep["confirmed"] and yday > (ep["last_confirmed_day"] or ""):
        ep["last_confirmed_day"] = yday
    if ep and ep["confirmed"] and (today - dt.date.fromisoformat(ep["last_confirmed_day"])).days > P["episode_days"]:
        ep["end"] = "expired"
        hist.append(ep)
        ep = None

    # 3) an L4 daily close that no intraday check caught opens a confirmed episode now
    if y_l4 and not ep and yday > state.get("last_l4_close", ""):
        ep = _new_episode(now, fy["price"], yday, confirmed=True)
        ep["low"] = min(fy["price"], price)
        alerts.append(("CAPITULATION", 5, f"BTC CAPITULATION on the daily close: {yday} closed ${fy['price']:,.0f} | "
                                          f"90d dd {fy['dd90']:.1%} | 3d {fy['r3']:.1%} | RSI {fy['rsi14']:.0f}. "
                                          f"Now ${price:,.0f}. {HIST}"))
    if y_l4:
        state["last_l4_close"] = max(state.get("last_l4_close", ""), yday)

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

    # 4) CAPITULATION preview: first intraday L4 reading opens an episode. Right after a trigger the close
    #    did not confirm, wait 24h unless the price is clearly lower (the next UTC day re-bases r3).
    prev = hist[-1] if hist else None
    allow = not (prev and prev.get("end") == "not confirmed on the daily close"
                 and (now - _parse(prev["signal_time"])).total_seconds() < 24 * 3600
                 and price > prev["signal_price"] * (1 + P["retrigger"]))
    if lvl == 4 and not ep and allow:
        ep = _new_episode(now, price, str(today))
        alerts.append(("CAPITULATION", 5, f"BTC CAPITULATION signal: ${price:,.0f} | 90d dd {f['dd90']:.1%} | "
                                          f"3d {f['r3']:.1%} | RSI {f['rsi14']:.0f}. Intraday trigger; "
                                          f"daily-close check after 00:00 UTC. {HIST}"))
    if lvl == 4 and ep:
        ep["last_l4"] = _iso(now)

    # 5) episode tracking: post-signal low, rebound, breakdown
    if ep:
        t_from = max(_parse(ep["signal_time"]), last_check) if last_check else _parse(ep["signal_time"])
        new_closes = _closes_since(hourly, t_from, now)
        if new_closes and min(new_closes) < ep["low"]:
            ep["low"], ep["low_time"] = min(new_closes), _iso(now)
        ep["wick_low"] = min([ep.get("wick_low", ep["low"])] + [h[3] for h in hourly if h[0] + 3600 > int(t_from.timestamp())])
        last_close = new_closes[-1] if new_closes else None
        sp, ref = ep["signal_price"], ep["ref_price"]
        if last_close and not ep["rebound_sent"] and last_close >= ep["low"] * (1 + P["rebound"]):
            ep["rebound_sent"] = True
            alerts.append(("REBOUND", 4, f"BTC rebound: 1h close ${last_close:,.0f} = +{last_close / ep['low'] - 1:.1%} "
                                         f"off the lowest 1h close ${ep['low']:,.0f} (wick low ${ep['wick_low']:,.0f}); "
                                         f"{last_close / sp - 1:+.1%} vs signal ${sp:,.0f}. {HIST_RB}"))
        if last_close and not ep["breakdown_sent"] and last_close <= ref * (1 + P["breakdown"]):
            ep["breakdown_sent"] = True
            what = "confirmed capitulation close" if ep["confirmed"] else "capitulation trigger"
            alerts.append(("BREAKDOWN", 5, f"BTC breakdown: 1h close ${last_close:,.0f} is {last_close / ref - 1:.1%} "
                                           f"below the {what} (${ref:,.0f}). {HIST_BD}"))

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
def load_config(path: str = CONFIG, env=os.environ) -> list:
    """Read KEY=VALUE lines (# comments) into env, never overriding a value already set. Returns the keys set."""
    try:
        with open(path, encoding="utf-8-sig") as fh:
            lines = fh.read().splitlines()
    except FileNotFoundError:
        return []
    keys = []
    for line in lines:
        k, sep, v = line.strip().partition("=")
        k, v = k.strip(), v.strip().strip("'\"")
        if sep and k in CONFIG_KEYS and v and not env.get(k):
            env[k] = v
            keys.append(k)
    return keys


def set_config_value(key: str, value: str, path: str = CONFIG) -> None:
    """Write KEY=value into the config file, replacing that key's line (or its commented-out line)."""
    try:
        with open(path, encoding="utf-8-sig") as fh:
            lines = fh.read().splitlines()
    except FileNotFoundError:
        lines = []
    pat = re.compile(rf"^\s*#?\s*{re.escape(key)}\s*=")
    for i, line in enumerate(lines):
        if pat.match(line):
            lines[i] = f"{key}={value}"
            break
    else:
        lines.append(f"{key}={value}")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines) + "\n")
    os.replace(tmp, path)


def channels() -> list:
    out = ["ntfy"] if os.environ.get("NTFY_TOPIC") else []
    if os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"):
        out.append("telegram")
    if os.environ.get("SMTP_USER") and os.environ.get("SMTP_PASSWORD"):
        out.append("email")
    return out


def _retry(send, fatal, tries: int = 3):
    """Call send() up to `tries` times. Returns None when it worked, else the last error.
    fatal(error) -> True stops at once (wrong topic, token or password: a retry will not help)."""
    err = None
    for i in range(tries):
        try:
            send()
            return None
        except Exception as e:  # noqa: BLE001
            err = e
            if fatal(e):
                break
        if i + 1 < tries:
            time.sleep(RETRY_S * (i + 1))
    return err


def _post(url: str, data: bytes, headers: dict):
    """POST with retries. Returns None when delivered, else the last error."""
    return _retry(lambda: urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers,
                                                                        method="POST"),
                                                 timeout=20, context=_ctx()).read(),
                  lambda e: isinstance(e, urllib.error.HTTPError) and 400 <= e.code < 500 and e.code != 429)


def _email(kind: str, prio: int, msg: str):
    """Mail the alert through SMTP (Gmail by default: SMTP_USER + an app password). None when delivered."""
    user, pw = os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"].replace(" ", "")
    host, port = os.environ.get("SMTP_HOST", "smtp.gmail.com"), int(os.environ.get("SMTP_PORT", "465"))
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = user, os.environ.get("EMAIL_TO") or user, f"BTC {kind}"
    if prio >= 4:
        m["X-Priority"] = "1"                            # high importance in most mail apps
    m.set_content(f"{msg}\n\n-- btc-capitulation-monitor")

    def send():
        with (smtplib.SMTP_SSL(host, port, context=_ctx(), timeout=20) if port == 465
              else smtplib.SMTP(host, port, timeout=20)) as s:
            if port != 465:
                s.starttls(context=_ctx())
            s.ehlo()
            if "PLAIN" in s.esmtp_features.get("auth", "").upper().split():
                # one attempt only: Gmail hangs up after a refused login, and smtplib's retry with AUTH LOGIN
                # would then hide Gmail's reason behind "Connection unexpectedly closed"
                s.esmtp_features["auth"] = "PLAIN"
            s.login(user, pw)
            s.send_message(m)
    err = _retry(send, lambda e: isinstance(e, smtplib.SMTPAuthenticationError))
    if isinstance(err, smtplib.SMTPAuthenticationError):
        reply = err.smtp_error.decode(errors="replace").split("\n")[0]
        hint = (" SMTP_PASSWORD must be a 16-letter app password from https://myaccount.google.com/apppasswords,"
                " not your normal password." if host == "smtp.gmail.com" else "")
        return RuntimeError(f"login refused ({err.smtp_code} {reply}).{hint}")
    return err


TAGS = {"FLUSH": "chart_with_downwards_trend", "CAPITULATION": "chart_with_downwards_trend",
        "BREAKDOWN": "chart_with_downwards_trend", "MONITOR-DOWN": "warning", "MONITOR-OK": "white_check_mark",
        "TEST": "white_check_mark"}


LAST_SEND: dict = {}       # channel -> None (sent) or its error, for the latest notify() call


def notify(kind: str, prio: int, msg: str) -> bool:
    """Push to every configured channel. False if a configured channel still failed after retries."""
    print(f"[ALERT {kind}] {msg}", flush=True)
    LAST_SEND.clear()
    if DRY_RUN:
        return True
    topic = os.environ.get("NTFY_TOPIC")
    if topic:
        server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
        LAST_SEND["ntfy"] = _post(f"{server}/{topic}", msg.encode(),
                                  {**UA, "Title": f"BTC {kind}", "Priority": str(prio),
                                   "Tags": TAGS.get(kind, "chart_with_upwards_trend")})
    tok, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if tok and chat:
        data = urllib.parse.urlencode({"chat_id": chat, "text": f"BTC {kind}\n{msg}"}).encode()
        LAST_SEND["telegram"] = _post(f"https://api.telegram.org/bot{tok}/sendMessage", data, UA)
    if os.environ.get("SMTP_USER") and os.environ.get("SMTP_PASSWORD"):
        LAST_SEND["email"] = _email(kind, prio, msg)
    for ch, err in LAST_SEND.items():
        if err:
            print(f"{ch} failed: {err}", file=sys.stderr)
    return not any(LAST_SEND.values())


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


def _deliver(s: dict, alerts, now: dt.datetime) -> None:
    """Push alerts. One that a channel still refuses after retries waits in s['outbox'] for the next runs."""
    for kind, prio, msg in alerts:
        if notify(kind, prio, msg) is False:              # None (a test stub) counts as sent
            s.setdefault("outbox", []).append({"time": _iso(now), "kind": kind, "prio": prio, "msg": msg})


def _flush_outbox(s: dict, now: dt.datetime) -> bool:
    """Re-send queued alerts for up to OUTBOX_H hours. True if there was anything queued (state changed)."""
    box = s.pop("outbox", None)
    if not box:
        return False
    keep = []
    for a in box:
        if (now - _parse(a["time"])).total_seconds() > OUTBOX_H * 3600:
            print(f"{_iso(now)} gave up re-sending the {a['kind']} alert from {a['time']}", file=sys.stderr)
        elif notify(a["kind"], a["prio"],
                    f"(delayed: alert from {a['time'][:16].replace('T', ' ')} UTC) {a['msg']}") is False:
            keep.append(a)
    if keep:
        s["outbox"] = keep
    return True


def _fetch_failed(state_path: str, s: dict, now: dt.datetime, e: Exception) -> dict:
    """Never fail silently: count consecutive failed runs and alert after ~1h of blindness."""
    s["fail_count"] = s.get("fail_count", 0) + 1
    print(f"{_iso(now)} data fetch failed ({s['fail_count']}x): {e}", file=sys.stderr)
    if s["fail_count"] == 4:
        notify("MONITOR-DOWN", 4, f"No exchange data for 4 consecutive runs. Last error: {str(e)[:150]}")
    save_state(state_path, s)
    return s


def run_once(state_path: str, force: bool = False, quiet: bool = False, now: dt.datetime | None = None,
             fetcher=None) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    fetcher = fetcher or fetch
    s = load_state(state_path)
    due = force or not s.get("next_check") or now >= _parse(s["next_check"])
    try:
        src_h, hourly = fetcher("1h", 72, s.get("source"))
    except Exception as e:  # noqa: BLE001
        return _fetch_failed(state_path, s, now, e)
    resent = _flush_outbox(s, now)                       # online again: retry alerts that failed to send
    if not due and not tripwire_due(s, hourly[-1][4]):
        if s.get("fail_count", 0) >= 4:
            notify("MONITOR-OK", 2, "Exchange data is back; monitoring resumed.")
        if s.get("fail_count") or resent:
            s["fail_count"] = 0
            save_state(state_path, s)
        if not quiet:
            print(f"{_iso(now)} not due (next {s['next_check']}), price {hourly[-1][4]:,.0f}, level "
                  f"{LEVEL_NAME[s.get('eff_level', 0)]}")
        return s
    try:
        src_d, daily = fetcher("1d", 400, src_h)
    except Exception as e:  # noqa: BLE001
        return _fetch_failed(state_path, s, now, e)
    if s.get("fail_count", 0) >= 4:
        notify("MONITOR-OK", 2, "Exchange data is back; monitoring resumed.")
    s["fail_count"] = 0
    s, alerts, f, lvl = evaluate(daily, hourly, s, now)
    s["source"] = src_d
    print(f"{_iso(now)} [{src_d}] ${f['price']:,.0f} dd90 {f['dd90']:.1%} r3 {f['r3']:.1%} r7 {f['r7']:.1%} "
          f"RSI {f['rsi14']:.0f} -> {LEVEL_NAME[lvl]} (cadence {CADENCE_MIN[s['eff_level']]}m, next {s['next_check']})")
    _deliver(s, alerts, now)
    save_state(state_path, s)
    return s


def print_status(state_path: str) -> None:
    s = load_state(state_path)
    f = s.get("features") or {}
    print(f"state file : {os.path.abspath(state_path)}")
    print(f"last check : {s.get('last_check')}  price ${s.get('last_price') or 0:,.0f}  source {s.get('source', '-')}")
    if f:
        print(f"features   : dd90 {f['dd90']:.1%}  r3 {f['r3']:.1%}  r7 {f['r7']:.1%}  RSI {f['rsi14']:.0f}")
    print(f"level      : {LEVEL_NAME[s.get('level', 0)]} (cadence level {LEVEL_NAME[s.get('eff_level', 0)]}, "
          f"every {CADENCE_MIN[s.get('eff_level', 0)]} min)  next check {s.get('next_check')}")
    ep = s.get("episode")
    if ep:
        ep = _upgrade(dict(ep))
        status = {True: "confirmed on the daily close", False: "not confirmed", None: "awaiting daily close"}
        until = (f"ends {P['episode_days']}d after the last L4 daily close ({ep['last_confirmed_day']}) unless "
                 f"another one comes" if ep["confirmed"] else "checked at the next 00:00 UTC close")
        print(f"episode    : signal {ep['signal_time']} at ${ep['signal_price']:,.0f} ({status[ep['confirmed']]}); "
              f"lowest 1h close ${ep['low']:,.0f}; rebound sent {ep['rebound_sent']}")
        print(f"             breakdown alert below ${ep['ref_price'] * (1 + P['breakdown']):,.0f} "
              f"(sent {ep['breakdown_sent']}); {until}")
    else:
        print("episode    : none")


def _log_to(path: str, max_bytes: int = 1_000_000) -> None:
    """Send stdout and stderr to a log file (pythonw.exe has no console). Keeps one old copy as FILE.1."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    try:
        if os.path.getsize(path) > max_bytes:
            os.replace(path, path + ".1")
    except OSError:
        pass
    sys.stdout = sys.stderr = open(path, "a", encoding="utf-8", buffering=1)


def main():
    global DRY_RUN
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--state", default=os.path.join(HERE, "state", "monitor_state_capitulation.json"))
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="print alerts only, send no notifications")
    ap.add_argument("--status", action="store_true", help="print the saved state and exit")
    ap.add_argument("--test-alert", action="store_true", help="send one test notification and exit")
    ap.add_argument("--log", metavar="FILE", help="append all output to FILE (one old copy kept past ~1 MB)")
    ap.add_argument("--set", metavar="KEY", choices=CONFIG_KEYS,
                    help="ask for a value and save it in alerts.env (typing is hidden for passwords and tokens)")
    a = ap.parse_args()
    DRY_RUN = a.dry_run
    if a.set:
        hidden = a.set in ("SMTP_PASSWORD", "TELEGRAM_BOT_TOKEN")
        value = (getpass.getpass if hidden else input)(
            f"{a.set} ({'typing is hidden; ' if hidden else ''}paste, then press Enter): ").strip()
        if not value:
            sys.exit("nothing entered; alerts.env unchanged")
        set_config_value(a.set, value)
        print(f"saved {a.set} in {CONFIG}")
        return
    if a.log:
        _log_to(a.log)
    load_config()
    if a.status:
        print_status(a.state)
        print(f"alerts     : {', '.join(channels()) or 'none configured'}"
              + (f" (ntfy topic {os.environ['NTFY_TOPIC']})" if os.environ.get("NTFY_TOPIC") else ""))
        return
    if a.test_alert:
        ch = channels()
        if not ch:
            sys.exit(f"no alert channel: set NTFY_TOPIC (or TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID) in {CONFIG}")
        ok = notify("TEST", 3, "Test from btc-capitulation-monitor: alerts work.")
        print("dry run: nothing sent" if DRY_RUN else
              "  ".join(f"{c}: {'sent' if LAST_SEND.get(c) is None else 'FAILED'}" for c in ch))
        sys.exit(0 if ok else 1)
    if not DRY_RUN and not channels():
        print(f"warning: no alert channel configured (see {CONFIG}); alerts are only printed", file=sys.stderr)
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
