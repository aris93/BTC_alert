"""Refresh data/ from public endpoints (no API keys, standard library only).

  python fetch_data.py           incremental update (first run downloads full history, ~1-2 min)
  python fetch_data.py --full    re-download everything

Writes (completed candles only, UTC):
  data/binance_1d.csv   BTCUSDT daily  since 2017-08-17   date,open,high,low,close,volume
  data/binance_1h.csv   BTCUSDT hourly since 2017-08-17   time,open,high,low,close,volume  (time = 'YYYY-mm-dd HH')
  data/binance_4h.csv   4h candles aggregated from the hourly file (complete 4-hour groups only)
  data/coinmetrics_btc.csv  Coin Metrics community daily file, replaced only when the remote copy is newer
Binance hosts: api.binance.com, then data-api.binance.vision (market-data mirror).
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
UA = {"User-Agent": "btc-capitulation-research/1.0"}
HOSTS = ("api.binance.com", "data-api.binance.vision")
START_MS = int(dt.datetime(2017, 8, 17, tzinfo=dt.timezone.utc).timestamp() * 1000)
IV_MS = {"1h": 3_600_000, "1d": 86_400_000}
CM_URL = "https://raw.githubusercontent.com/coinmetrics/data/master/csv/btc.csv"
CM_COLS = ("time", "PriceUSD", "volume_reported_spot_usd_1d", "CapMVRVCur")


def _get(url: str, timeout: int = 30, retries: int = 4, method: str = "GET"):
    err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.headers, (r.read() if method == "GET" else b"")
        except urllib.error.HTTPError as e:
            if e.code in (418, 429):                      # rate limited: back off as asked
                time.sleep(int(e.headers.get("Retry-After", "10")))
            elif e.code < 500:
                raise
            err = e
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            err = e
        time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"{url}: {err}")


def klines(interval: str, start_ms: int) -> list:
    """All completed BTCUSDT candles with open time >= start_ms: [(open_ms, o, h, l, c, v)]."""
    out, t = [], start_ms
    now_ms = int(time.time() * 1000)
    while t < now_ms:
        batch, errs = None, []
        for host in HOSTS:
            url = f"https://{host}/api/v3/klines?symbol=BTCUSDT&interval={interval}&startTime={t}&limit=1000"
            try:
                batch = json.loads(_get(url)[1])
                break
            except Exception as e:  # noqa: BLE001
                errs.append(f"{host}: {e}")
        if batch is None:
            raise RuntimeError("binance unreachable: " + " | ".join(errs))
        if not batch:
            break
        out += [(int(k[0]), float(k[1]), float(k[2]), float(k[3]), float(k[4]), float(k[5]))
                for k in batch if int(k[6]) < now_ms]     # close time passed -> candle complete
        t = int(batch[-1][0]) + IV_MS[interval]
        if len(batch) < 1000:
            break
        time.sleep(0.1)
    return out


def _fmt_time(ms: int, interval: str) -> str:
    t = dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc)
    return t.strftime("%Y-%m-%d") if interval == "1d" else t.strftime("%Y-%m-%d %H")


def _parse_time(s: str) -> int:
    fmt = "%Y-%m-%d %H" if " " in s else "%Y-%m-%d"
    return int(dt.datetime.strptime(s, fmt).replace(tzinfo=dt.timezone.utc).timestamp() * 1000)


def _read(path: Path) -> list:
    if not path.exists():
        return []
    with open(path, newline="") as fh:
        r = csv.reader(fh)
        next(r, None)
        return [(_parse_time(row[0]), *map(float, row[1:6])) for row in r if row]


def _write(path: Path, rows: list, interval: str) -> None:
    head = "date" if interval == "1d" else "time"
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", newline="") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow([head, "open", "high", "low", "close", "volume"])
        for ms, o, h, l, c, v in rows:
            w.writerow([_fmt_time(ms, interval), repr(o), repr(h), repr(l), repr(c), repr(round(v, 6))])
    os.replace(tmp, path)


def update(interval: str, full: bool) -> list:
    path = DATA / f"binance_{interval}.csv"
    rows = [] if full else _read(path)
    # partial file (e.g. the chat's short snapshot): backfill. Binance's first 1h candle opens 04:00, so allow a day.
    if rows and rows[0][0] > START_MS + IV_MS["1d"]:
        rows = []
    start = rows[-1][0] + IV_MS[interval] if rows else START_MS
    t0 = time.perf_counter()
    new = klines(interval, start)
    merged = {r[0]: r for r in rows}
    merged.update({r[0]: r for r in new})
    rows = [merged[k] for k in sorted(merged)]
    _write(path, rows, interval)
    gaps = sum(1 for a, b in zip(rows, rows[1:]) if b[0] - a[0] != IV_MS[interval])
    print(f"binance {interval}: {len(new):>6} new, {len(rows):>6} total, "
          f"{_fmt_time(rows[0][0], interval)} -> {_fmt_time(rows[-1][0], interval)}, "
          f"{gaps} gaps, {time.perf_counter() - t0:.1f}s")
    return rows


def write_4h(hourly: list) -> None:
    groups = {}
    for r in hourly:
        groups.setdefault(r[0] - r[0] % 14_400_000, []).append(r)
    rows = []
    for k in sorted(groups):
        g = groups[k]
        if len(g) == 4:
            rows.append((k, g[0][1], max(x[2] for x in g), min(x[3] for x in g), g[-1][4], sum(x[5] for x in g)))
    path = DATA / "binance_4h.csv"
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", newline="") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(["time", "open", "high", "low", "close", "volume"])
        for ms, o, h, l, c, v in rows:
            w.writerow([_fmt_time(ms, "4h"), repr(o), repr(h), repr(l), repr(c), repr(round(v, 6))])
    os.replace(tmp, path)
    print(f"binance 4h: {len(rows)} candles (aggregated)")


def refresh_coinmetrics() -> None:
    local = DATA / "coinmetrics_btc.csv"
    hdr, _ = _get(CM_URL, method="HEAD")
    size = int(hdr.get("Content-Length") or -1)
    if local.exists() and local.stat().st_size == size:
        print(f"coinmetrics: unchanged ({size:,} bytes)")
        return
    _, body = _get(CM_URL, timeout=120)
    text = body.decode()
    rdr = csv.DictReader(io.StringIO(text))
    missing = [c for c in CM_COLS if c not in (rdr.fieldnames or [])]
    if missing:
        print(f"coinmetrics: remote file lacks {missing}; keeping local copy", file=sys.stderr)
        return

    def last_price_day(t):
        days = [row["time"] for row in csv.DictReader(io.StringIO(t)) if row.get("PriceUSD")]
        return max(days) if days else ""

    new_last = last_price_day(text)
    old_last = last_price_day(local.read_text()) if local.exists() else ""
    if new_last > old_last:
        tmp = local.with_suffix(".tmp")
        tmp.write_text(text, newline="")
        os.replace(tmp, local)
        print(f"coinmetrics: updated, PriceUSD now to {new_last} (was {old_last or 'missing'})")
    else:
        print(f"coinmetrics: remote not newer ({new_last}); kept local")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--full", action="store_true", help="re-download all Binance history")
    ap.add_argument("--skip-coinmetrics", action="store_true")
    a = ap.parse_args()
    DATA.mkdir(exist_ok=True)
    update("1d", a.full)
    hourly = update("1h", a.full)
    write_4h(hourly)
    if not a.skip_coinmetrics:
        try:
            refresh_coinmetrics()
        except Exception as e:  # noqa: BLE001 -- the research still runs on the local copy
            print(f"coinmetrics: check failed ({e}); using local copy", file=sys.stderr)


if __name__ == "__main__":
    main()
