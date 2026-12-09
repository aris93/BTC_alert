#!/usr/bin/env python3
"""BTC crash-rebound + breakout monitor for short (1-3 day) alt trades. Python standard library only.

CRASH -> REBOUND ("green dot")
  CRASH-SETUP    BTC 3-day return <= -20%  OR  14-day return <= -20%  (last completed 1h close vs daily closes).
                 Low-priority heads-up: do not buy yet.
  REBOUND-BUY    after a setup, on completed 1h closes: BTC >= +3% above its lowest 1h close since the setup
                 AND the median of 7 alts (ETH SOL XRP DOGE ADA LINK AVAX) >= +5% above their own lows.
  REBOUND-FAILED after a BUY, a BTC 1h close below the post-setup low. Exit signal; the setup is not re-armed.
BREAKOUT (checked once per day, on the completed 00:00 UTC daily candle = already confirmed, not intraday)
  BREAKOUT       21-day close range <= 15%, close >= 2% above that range's high, quote volume >= 1.5x the
                 20-day average, close above the 200-day average.
  BREAKOUT-FAILED a daily close back below the old range high within 3 days.
MONITOR-DOWN / MONITOR-OK   no exchange answered for 4 runs in a row / data is back.

Cadence 4h/2h/1h/30m/15m by crash proximity; 15 min while waiting for the rebound; 30 min for 72 h after a BUY;
always a full check on the first run after 00:00 UTC (breakout check); a price tripwire on every run. A run up to
5 min before a check is due does it (runs come every 15 min, a few seconds early or late).
Research behind every threshold and quoted statistic: README.md, research_alts.js.

Usage:
  python monitor.py --once              # GitHub Actions / cron: full check if due, else the price tripwire only
  python monitor.py --loop              # daemon with adaptive sleep
  python monitor.py --once --force      # full check now
  python monitor.py --once --force --dry-run   # full check, print alerts, send nothing
  python monitor.py --status            # the saved state and where alerts go (no network)
  python monitor.py --test-alert        # send a test alert on every configured channel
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
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage

# ----------------------------------------------------------------------------- parameters
P = dict(
    crash_r3=-0.20, crash_r14=-0.20,       # crash setup
    rb_btc=0.03, rb_alts=0.05, min_alts=3,  # rebound confirmation
    confirm_days=14, quiet_days=7, hold_hours=72,
    bo_N=21, bo_W=0.15, bo_m=0.02, bo_vol=1.5, bo_sma=200, bo_fail_days=3, bo_gap_days=7,
)
ALTS = ("ETH", "SOL", "XRP", "DOGE", "ADA", "LINK", "AVAX")
CADENCE_MIN = {0: 240, 1: 120, 2: 60, 3: 30, 4: 15}
EARLY_MIN = 5   # runs come every 15 min, a few seconds early or late: one this close before next_check does the check
TRIPWIRE = {0: -0.04, 1: -0.03, 2: -0.025, 3: -0.02, 4: -0.02}  # move since last full check -> check now
LEVEL_NAME = {0: "CALM", 1: "WATCH", 2: "ARMED", 3: "NEAR-CRASH", 4: "CRASH"}
# statistics quoted in alerts (Binance 2017-08 -> 2026-12; see README)
H_BUY = ("History (23 crashes since 2017, 7 alts, 1h data): alts touched +5% within 3 days 78%, +5% before -5% "
         "68%, typical worst dip -5%. Buying at the crash itself instead: 59% / 10% / -12%.")
H_FAIL = ("History: BTC made a new low within 7 days after 13/23 BUY signals; re-entering after such a failure "
          "did poorly (+5% before -5% 40%, typical dip -14%), so this crash gets no second BUY.")
H_BO = ("History: alts +5% within 3 days after 72% of these breakouts (in-sample, 20 since 2019); a year-by-year "
        "out-of-sample test gave ~55% vs 45% on a random day. Typical dip -3%.")

HERE = os.path.dirname(os.path.abspath(__file__))
UA = {"User-Agent": "btc-crash-breakout-monitor/2.1"}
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
# candle = (open_ts_sec, open, high, low, close, base_volume, quote_volume)
def _get(url: str, timeout: int = 20):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout, context=_ctx()) as r:
        return json.loads(r.read().decode())


def _binance(host: str, asset: str, interval: str, limit: int):
    j = _get(f"https://{host}/api/v3/klines?symbol={asset}USDT&interval={interval}&limit={limit}")
    return [(int(k[0]) // 1000, float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5]), float(k[7]))
            for k in j]


def _kraken(asset: str, interval: str, limit: int):
    pair = {"BTC": "XBTUSD", "DOGE": "XDGUSD"}.get(asset, f"{asset}USD")
    j = _get(f"https://api.kraken.com/0/public/OHLC?pair={pair}&interval={ {'1d': 1440, '1h': 60}[interval] }")
    if j.get("error"):
        raise RuntimeError(j["error"])
    rows = next(v for k, v in j["result"].items() if k != "last")
    return [(int(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[6]), float(k[6]) * float(k[5]))
            for k in rows][-limit:]


def _coinbase(asset: str, interval: str, limit: int):
    g = {"1d": 86400, "1h": 3600}[interval]
    j = _get(f"https://api.exchange.coinbase.com/products/{asset}-USD/candles?granularity={g}")
    rows = sorted(j, key=lambda k: k[0])  # [time, low, high, open, close, volume]
    return [(int(k[0]), float(k[3]), float(k[2]), float(k[1]), float(k[4]), float(k[5]), float(k[5]) * float(k[4]))
            for k in rows][-limit:]


def _bitstamp(asset: str, interval: str, limit: int):
    s = {"1d": 86400, "1h": 3600}[interval]
    j = _get(f"https://www.bitstamp.net/api/v2/ohlc/{asset.lower()}usd/?step={s}&limit={min(limit, 1000)}")
    out = []
    for k in j["data"]["ohlc"]:
        if isinstance(k, dict):
            k = [k["timestamp"], k["open"], k["high"], k["low"], k["close"], k["volume"]]
        ts, o, h, lo, c, v = int(k[0]), *map(float, k[1:6])
        out.append((ts, o, h, lo, c, v, v * c))
    return sorted(out)


SOURCES = [
    ("binance", lambda a, iv, n: _binance("api.binance.com", a, iv, n)),
    ("binance-vision", lambda a, iv, n: _binance("data-api.binance.vision", a, iv, n)),
    ("kraken", _kraken), ("coinbase", _coinbase), ("bitstamp", _bitstamp),
]


def fetch(asset: str, interval: str, limit: int, prefer: str | None = None):
    """(source, candles oldest-first). Tries the preferred source first, then the rest.
    A source whose newest candle is stale (exchange maintenance, cached response) is skipped."""
    order = sorted(SOURCES, key=lambda s: s[0] != prefer) if prefer else SOURCES
    errs = []
    for name, fn in order:
        try:
            rows = fn(asset, interval, limit)
            if len(rows) < min(limit, 210 if interval == "1d" else 24):
                errs.append(f"{name}: only {len(rows)} rows")
                continue
            age = time.time() - rows[-1][0]
            if age > MAX_AGE_S[interval]:
                errs.append(f"{name}: stale, newest candle {age / 3600:.1f}h old")
                continue
            return name, rows
        except Exception as e:  # noqa: BLE001
            errs.append(f"{name}: {type(e).__name__}: {e}")
    raise RuntimeError(f"{asset} {interval}: all sources failed: " + " | ".join(errs))


def fetch_alts(prefer: str | None = None) -> dict:
    out = {}
    for a in ALTS:
        try:
            out[a] = fetch(a, "1h", 72, prefer)[1]
        except Exception as e:  # noqa: BLE001
            print(f"alt {a} unavailable: {e}", file=sys.stderr)
    return out


# ----------------------------------------------------------------------------- features & rules
def wilder_rsi(closes, n=14):
    au = ad = None
    out = [None] * len(closes)
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        u, dn = max(d, 0.0), max(-d, 0.0)
        au, ad = (u, dn) if au is None else ((1 - 1 / n) * au + u / n, (1 - 1 / n) * ad + dn / n)
        if i >= n:
            out[i] = 100.0 if ad == 0 else 100 - 100 / (1 + au / ad)
    return out


def features(closes: list) -> dict:
    """closes = completed daily closes + one provisional value (current price) last."""
    c, t = closes, len(closes) - 1
    hi90 = max(c[max(0, t - 89): t + 1])
    return dict(price=c[t], r3=c[t] / c[t - 3] - 1, r7=c[t] / c[t - 7] - 1, r14=c[t] / c[t - 14] - 1,
                dd90=c[t] / hi90 - 1, rsi14=wilder_rsi(c)[t])


def crash_now(f: dict) -> bool:
    return f["r3"] <= P["crash_r3"] or f["r14"] <= P["crash_r14"]


def level_of(f: dict, ep: dict | None = None) -> int:
    if crash_now(f) or (ep and ep.get("phase") == "waiting"):
        return 4
    if f["r3"] <= -0.15 or f["r14"] <= -0.15:
        return 3
    if f["r3"] <= -0.10 or f["r14"] <= -0.12:
        return 2
    if f["r3"] <= -0.06 or f["r14"] <= -0.08 or f["dd90"] <= -0.10:
        return 1
    return 0


def breakout_at(closes: list, qvols: list, i: int):
    """Breakout rule on COMPLETED daily candle i. Returns details or None."""
    N, W, m, S = P["bo_N"], P["bo_W"], P["bo_m"], P["bo_sma"]
    if i < S or i >= len(closes):
        return None
    w = closes[i - N:i]
    hi, lo = max(w), min(w)
    if hi / lo - 1 > W or closes[i] <= hi * (1 + m):
        return None
    vavg = sum(qvols[i - 20:i]) / 20
    if vavg <= 0 or qvols[i] < P["bo_vol"] * vavg:
        return None
    sma = sum(closes[i - S + 1:i + 1]) / S
    if closes[i] <= sma:
        return None
    return dict(close=closes[i], hi=hi, lo=lo, width=hi / lo - 1, vol_x=qvols[i] / vavg, sma=sma)


# ----------------------------------------------------------------------------- state machine
def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(s: str | None):
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc) if s else None


def _day(ts: int) -> dt.date:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).date()


def new_state() -> dict:
    return {"level": 0, "eff_level": 0, "next_check": None, "last_check": None, "last_price": None,
            "episode": None, "breakout": None, "bo_last_cond": None, "day": None, "history": []}


def _completed(bars, now: dt.datetime):
    n = int(now.timestamp())
    return [b for b in bars if b[0] + 3600 <= n]


def evaluate(daily, hourly_btc, state: dict, now: dt.datetime, get_alts=None) -> tuple:
    """Pure decision step shared by the live monitor, the replay and the tests.
    daily: BTC daily candles (in-progress day may be last); hourly_btc: recent BTC 1h candles;
    get_alts(): -> {asset: recent 1h candles}, called only when a crash episode needs it."""
    alerts = []
    today = now.astimezone(dt.timezone.utc).date()
    done_d = [r for r in daily if _day(r[0]) < today]                       # completed daily candles
    hb = _completed(hourly_btc, now) or hourly_btc
    price = hb[-1][4]                                                      # last completed 1h close
    f = features([r[4] for r in done_d] + [price])
    last_check = _parse(state.get("last_check"))

    # ---- daily rollover: breakout check on the just-completed candle
    if state.get("day") != str(today) and done_d:
        closes, qv = [r[4] for r in done_d], [r[6] for r in done_d]
        i = len(done_d) - 1
        d_str = str(_day(done_d[i][0]))
        bo = breakout_at(closes, qv, i)
        if bo:
            prev = state.get("bo_last_cond")
            if not prev or (dt.date.fromisoformat(d_str) - dt.date.fromisoformat(prev)).days > P["bo_gap_days"]:
                alerts.append(("BREAKOUT", 4, f"BTC breakout confirmed on the {d_str} daily close: ${bo['close']:,.0f}, "
                                              f"{bo['close'] / bo['hi'] - 1:.1%} above the 21-day range high "
                                              f"${bo['hi']:,.0f} (range {bo['width']:.0%}), volume {bo['vol_x']:.1f}x "
                                              f"its 20-day average, above the 200-day average. {H_BO}"))
                state["breakout"] = {"day": d_str, "hi": bo["hi"], "close": bo["close"], "failed": False}
            state["bo_last_cond"] = d_str
        b = state.get("breakout")
        if b and not b["failed"] and d_str > b["day"]:
            age = (dt.date.fromisoformat(d_str) - dt.date.fromisoformat(b["day"])).days
            if age <= P["bo_fail_days"] and closes[i] < b["hi"]:
                b["failed"] = True
                alerts.append(("BREAKOUT-FAILED", 4, f"Breakout failed: BTC closed ${closes[i]:,.0f} on {d_str}, back "
                                                     f"below the old range high ${b['hi']:,.0f}. Happened after 1 of 20 "
                                                     f"breakouts since 2019 (that one gave alts only +2%)."))
            if age > P["bo_fail_days"]:
                state["breakout"] = None
        state["day"] = str(today)

    # ---- crash episode
    ep = state.get("episode")
    is_crash = crash_now(f)
    if is_crash:
        state["last_crash"] = _iso(now)
    if ep or is_crash:
        alts = get_alts() if get_alts else {}
        alt_c = {a: _completed(b, now) for a, b in alts.items() if b}
        alt_c = {a: b for a, b in alt_c.items() if b}
        if not ep:
            ep = {"start": _iso(now), "phase": "waiting", "btc_low": price,
                  "alt_lows": {a: b[-1][4] for a, b in alt_c.items()}, "buy": None}
            alerts.append(("CRASH-SETUP", 2, f"BTC crash setup at ${price:,.0f} (3d {f['r3']:.1%}, 14d {f['r14']:.1%}). "
                                             f"Do not buy yet: the BUY alert comes when BTC is +3% and the alt basket "
                                             f"+5% off their lows (typically ~16 h later)."))
        if is_crash:
            ep["last_crash"] = _iso(now)
        t_from = max(_parse(ep["start"]), last_check) if last_check else _parse(ep["start"])
        a_ts = int(t_from.timestamp())
        new_btc = [b[4] for b in hb if b[0] + 3600 > a_ts]
        if new_btc:
            ep["btc_low"] = min([ep["btc_low"]] + new_btc)
        for a, bars in alt_c.items():
            nc = [b[4] for b in bars if b[0] + 3600 > a_ts]
            if a not in ep["alt_lows"]:
                ep["alt_lows"][a] = bars[-1][4]
            if nc:
                ep["alt_lows"][a] = min([ep["alt_lows"][a]] + nc)
        btc_last = hb[-1][4]
        bounces = {a: alt_c[a][-1][4] / ep["alt_lows"][a] - 1 for a in alt_c if a in ep["alt_lows"]}
        if ep["phase"] == "waiting":
            if now - _parse(ep["start"]) > dt.timedelta(days=P["confirm_days"]):
                ep["phase"] = "expired"
            elif (btc_last / ep["btc_low"] - 1 >= P["rb_btc"] and len(bounces) >= P["min_alts"]
                  and statistics.median(bounces.values()) >= P["rb_alts"]):
                ep["phase"] = "bought"
                ep["buy"] = {"time": _iso(now), "btc": btc_last, "btc_low": ep["btc_low"],
                             "alts": {a: alt_c[a][-1][4] for a in bounces}}
                top = ", ".join(f"{a} +{x:.0%}" for a, x in sorted(bounces.items(), key=lambda kv: -kv[1]))
                alerts.append(("REBOUND-BUY", 5, f"Rebound confirmed: BTC ${btc_last:,.0f}, +{btc_last / ep['btc_low'] - 1:.1%} "
                                                 f"off its low ${ep['btc_low']:,.0f}; alts median "
                                                 f"+{statistics.median(bounces.values()):.1%} off lows ({top}). "
                                                 f"Plan: target +5%, stop -5%; exit if BTC closes an hour below "
                                                 f"${ep['btc_low']:,.0f}. {H_BUY}"))
        elif ep["phase"] == "bought" and btc_last < ep["buy"]["btc_low"]:
            ep["phase"] = "failed"
            alerts.append(("REBOUND-FAILED", 4, f"Rebound failed: BTC 1h close ${btc_last:,.0f} is below the post-crash "
                                                f"low ${ep['buy']['btc_low']:,.0f}. {H_FAIL}"))
        quiet = now - _parse(ep.get("last_crash", ep["start"])) > dt.timedelta(days=P["quiet_days"])
        held = ep["phase"] != "bought" or now - _parse(ep["buy"]["time"]) > dt.timedelta(hours=P["hold_hours"])
        if ep["phase"] != "waiting" and quiet and held:
            state.setdefault("history", []).append(ep)
            ep = None

    lvl = level_of(f, ep)
    eff = lvl
    if ep and ep["phase"] == "bought" and now - _parse(ep["buy"]["time"]) < dt.timedelta(hours=P["hold_hours"]):
        eff = max(lvl, 3)
    state.update(level=lvl, eff_level=eff, last_check=_iso(now), last_price=hourly_btc[-1][4], episode=ep,
                 features=f, next_check=_iso(now + dt.timedelta(minutes=CADENCE_MIN[eff])))
    return state, alerts, f, lvl


def tripwire_due(state: dict, price: float, now: dt.datetime) -> bool:
    lp = state.get("last_price")
    if not lp or state.get("day") != str(now.astimezone(dt.timezone.utc).date()):
        return True                                             # first run or a new UTC day
    return price / lp - 1 <= TRIPWIRE[state.get("eff_level", 0)]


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
    host, port = os.environ.get("SMTP_HOST") or "smtp.gmail.com", int(os.environ.get("SMTP_PORT") or "465")
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = user, os.environ.get("EMAIL_TO") or user, f"BTC {kind}"
    if prio >= 4:
        m["X-Priority"] = "1"                            # high importance in most mail apps
    m.set_content(f"{msg}\n\n-- btc-crash-breakout-monitor")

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


TAGS = {"CRASH-SETUP": "warning", "REBOUND-BUY": "green_circle", "REBOUND-FAILED": "red_circle",
        "BREAKOUT": "rocket", "BREAKOUT-FAILED": "red_circle", "MONITOR-DOWN": "warning",
        "MONITOR-OK": "white_check_mark", "TEST": "white_check_mark"}


LAST_SEND: dict = {}       # channel -> None (sent) or its error, for the latest notify() call


def notify(kind: str, prio: int, msg: str) -> bool:
    """Push to every configured channel. False if a configured channel still failed after retries."""
    print(f"[ALERT {kind}] {msg}", flush=True)
    LAST_SEND.clear()
    if DRY_RUN:
        return True
    if not channels():               # nowhere to send it (e.g. secrets not set yet): keep it for later runs
        print("no alert channel configured: alert not sent yet, kept for up to 24 h", file=sys.stderr)
        return False
    topic = os.environ.get("NTFY_TOPIC")
    if topic:
        server = (os.environ.get("NTFY_SERVER") or "https://ntfy.sh").rstrip("/")
        LAST_SEND["ntfy"] = _post(f"{server}/{topic}", msg.encode(),
                                  {**UA, "Title": f"BTC {kind}", "Priority": str(prio),
                                   "Tags": TAGS.get(kind, "warning")})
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
            s = json.load(fh)
    except FileNotFoundError:
        return new_state()
    if "breakout" in s:
        return s
    # a state file of the earlier capitulation monitor: start fresh, keep its history and any unsent alerts
    return {**new_state(), "history": s.get("history", []), **({"outbox": s["outbox"]} if s.get("outbox") else {})}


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
             fetcher=None, alt_fetcher=None) -> dict:
    now = now or dt.datetime.now(dt.timezone.utc)
    fetcher, alt_fetcher = fetcher or fetch, alt_fetcher or fetch_alts
    s = load_state(state_path)
    # without EARLY_MIN, a run that started 1-10 s before next_check skipped the check: on 9 Dec 2026 a third of
    # the due checks came one run (15 min) late
    due = force or not s.get("next_check") or now >= _parse(s["next_check"]) - dt.timedelta(minutes=EARLY_MIN)
    try:
        src_h, hourly = fetcher("BTC", "1h", 72, s.get("source"))
    except Exception as e:  # noqa: BLE001
        return _fetch_failed(state_path, s, now, e)
    resent = _flush_outbox(s, now)                       # online again: retry alerts that failed to send
    if not due and not tripwire_due(s, hourly[-1][4], now):
        if s.get("fail_count", 0) >= 4:
            notify("MONITOR-OK", 2, "Exchange data is back; monitoring resumed.")
        if s.get("fail_count") or resent:
            s["fail_count"] = 0
            save_state(state_path, s)
        if not quiet:
            print(f"{_iso(now)} not due (next {s['next_check']}), ${hourly[-1][4]:,.0f}, "
                  f"{LEVEL_NAME[s.get('eff_level', 0)]}")
        return s
    try:
        src_d, daily = fetcher("BTC", "1d", 400, src_h)
    except Exception as e:  # noqa: BLE001
        return _fetch_failed(state_path, s, now, e)
    if s.get("fail_count", 0) >= 4:
        notify("MONITOR-OK", 2, "Exchange data is back; monitoring resumed.")
    s["fail_count"] = 0
    s, alerts, f, lvl = evaluate(daily, hourly, s, now, get_alts=lambda: alt_fetcher(src_h))
    s["source"] = src_d
    ep = s.get("episode")
    print(f"{_iso(now)} [{src_d}] ${f['price']:,.0f} 3d {f['r3']:.1%} 14d {f['r14']:.1%} dd90 {f['dd90']:.1%} -> "
          f"{LEVEL_NAME[lvl]}{' / crash episode: ' + ep['phase'] if ep else ''} "
          f"(every {CADENCE_MIN[s['eff_level']]}m, next {s['next_check']})")
    _deliver(s, alerts, now)
    save_state(state_path, s)
    return s


def print_status(state_path: str) -> None:
    s = load_state(state_path)
    f = s.get("features") or {}
    print(f"state file : {os.path.abspath(state_path)}")
    print(f"last check : {s.get('last_check')}  price ${s.get('last_price') or 0:,.0f}  source {s.get('source', '-')}")
    if f:
        print(f"features   : 3d {f['r3']:.1%}  14d {f['r14']:.1%}  dd90 {f['dd90']:.1%}   "
              f"(crash setup when 3d or 14d <= {P['crash_r3']:.0%})")
    print(f"level      : {LEVEL_NAME[s.get('level', 0)]}, checks every {CADENCE_MIN[s.get('eff_level', 0)]} min, "
          f"next {s.get('next_check')}")
    ep = s.get("episode")
    if ep:
        line = f"crash      : setup {ep['start']}, phase {ep['phase']}, lowest BTC 1h close ${ep['btc_low']:,.0f}"
        b = ep.get("buy")
        if ep["phase"] == "waiting":
            line += (f"; REBOUND-BUY when BTC >= ${ep['btc_low'] * (1 + P['rb_btc']):,.0f} and the alts' median "
                     f">= +{P['rb_alts']:.0%} off their lows")
        if b:
            line += f"; BUY sent {b['time']} at ${b['btc']:,.0f}"
            if ep["phase"] == "bought":
                line += f"; REBOUND-FAILED if a 1h close < ${b['btc_low']:,.0f}"
        print(line)
    else:
        print("crash      : no episode")
    b = s.get("breakout")
    if b:
        print(f"breakout   : {b['day']} close ${b['close']:,.0f} above the range high ${b['hi']:,.0f}"
              + (" (failed)" if b["failed"] else
                 f"; BREAKOUT-FAILED if a close within {P['bo_fail_days']} days is below ${b['hi']:,.0f}"))
    else:
        print("breakout   : none active")
    if s.get("outbox"):
        print(f"unsent     : {len(s['outbox'])} alert(s) waiting to be re-sent")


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
    ap.add_argument("--state", default=os.path.join(HERE, "state", "monitor_state.json"))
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
        print(f"alerts     : {', '.join(channels()) or 'none configured'}")
        return
    if a.test_alert:
        ch = channels()
        if not ch:
            sys.exit(f"no alert channel: set NTFY_TOPIC, SMTP_USER + SMTP_PASSWORD or Telegram (in {CONFIG} "
                     f"or the environment)")
        where = " on GitHub Actions" if os.environ.get("GITHUB_ACTIONS") == "true" else ""
        ok = notify("TEST", 3, f"Test from btc-crash-breakout-monitor{where}: alerts work.")
        print("dry run: nothing sent" if DRY_RUN else
              "  ".join(f"{c}: {'sent' if LAST_SEND.get(c) is None else 'FAILED'}" for c in ch))
        sys.exit(0 if ok else 1)
    if not DRY_RUN and not channels():
        print(f"warning: no alert channel configured (set one in {CONFIG} or the GitHub secrets); "
              f"alerts wait up to 24 h in the state's outbox", file=sys.stderr)
    if a.loop:
        while True:
            try:
                lvl = run_once(a.state, quiet=True).get("eff_level", 0)
            except Exception as e:  # noqa: BLE001
                print(f"error: {e}", file=sys.stderr)
                lvl = 0
            time.sleep(min(CADENCE_MIN[lvl] * 60, 15 * 60))  # tripwire at most every 15 min
    run_once(a.state, force=a.force)


if __name__ == "__main__":
    main()
