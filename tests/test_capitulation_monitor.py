"""Capitulation monitor (monitor_capitulation.py, live until 8 Dec 2026) tests: source parsers (documented payload
shapes), stale-source fallback, failure counting, and an end-to-end run_once over the Dec 2026 crash (15-minute
invocations, state persisted to disk between runs, alert de-duplication). Uses the chat's frozen data snapshot.

Run: python -m pytest tests -q        (or: python tests/test_capitulation_monitor.py)
"""
import datetime as dt
import json
import os
import sys
import tempfile
import time
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import monitor_capitulation as M  # noqa: E402
from data_io import load_daily, SNAPSHOT  # noqa: E402


def test_parsers(monkeypatch):
    monkeypatch.setattr(M, "_get", lambda url, timeout=20: {"error": [], "result": {"XXBTZUSD": [
        [1796428800, "45500.0", "45938.0", "40833.0", "43079.0", "43000.0", "130652.1", 9],
        [1796515200, "43078.0", "47314.0", "42939.0", "46429.0", "45000.0", "44661.4", 8]], "last": 1796515200}})
    k = M._kraken("1d", 10)
    assert k[0] == (1796428800, 45500.0, 45938.0, 40833.0, 43079.0, 130652.1) and len(k) == 2
    monkeypatch.setattr(M, "_get", lambda url, timeout=20: [[1796515200, 42939.0, 47314.0, 43078.0, 46429.0, 44661.4],
                                                           [1796428800, 40833.0, 45938.0, 45500.0, 43079.0, 130652.1]])
    c = M._coinbase("1d", 10)
    assert c[0] == (1796428800, 45500.0, 45938.0, 40833.0, 43079.0, 130652.1), c  # sorted ascending, mapped
    monkeypatch.setattr(M, "_get", lambda url, timeout=20: {"data": {"pair": "BTC/USD", "ohlc": [
        {"timestamp": "1796428800", "open": "45500", "high": "45938", "low": "40833", "close": "43079",
         "volume": "130652.1"}]}})
    b = M._bitstamp("1d", 10)
    assert b[0] == (1796428800, 45500.0, 45938.0, 40833.0, 43079.0, 130652.1)
    monkeypatch.setattr(M, "_get", lambda url, timeout=20: [[1796428800000, "45500.0", "45938.0", "40833.0", "43079.0",
                                                            "130652.1", 1796515199999, "0", 1, "0", "0", "0"]])
    n = M._binance("api.binance.com", "1d", 10)
    assert n[0] == (1796428800, 45500.0, 45938.0, 40833.0, 43079.0, 130652.1)


def test_stale_source_is_skipped(monkeypatch):
    now = int(time.time())
    stale = [(now - 6 * 3600 - 3600 * i, 1, 1, 1, 1, 1) for i in range(100)][::-1]   # newest candle 6h old
    fresh = [(now - 1800 - 3600 * i, 2, 2, 2, 2, 2) for i in range(100)][::-1]
    monkeypatch.setattr(M, "SOURCES", [("old", lambda iv, n: stale), ("new", lambda iv, n: fresh)])
    name, rows = M.fetch("1h", 72)
    assert name == "new" and rows[-1][4] == 2


def test_failure_counter_persists_and_recovers_once(monkeypatch):
    sent = []
    monkeypatch.setattr(M, "notify", lambda kind, prio, msg: sent.append(kind))
    now = dt.datetime(2026, 12, 7, 12, 0, tzinfo=dt.timezone.utc)
    hourly = [(int(now.timestamp()) - 3600 * (71 - i), 100, 100, 100, 100.0, 1) for i in range(72)]

    def broken(interval, limit, prefer=None):
        raise RuntimeError("no route")

    def ok(interval, limit, prefer=None):
        return "test", hourly

    with tempfile.TemporaryDirectory() as td:
        sp = os.path.join(td, "s.json")
        st = M.new_state()
        st.update(next_check="2026-12-08T00:00:00Z", last_price=100.0, last_check="2026-12-07T11:00:00Z")
        M.save_state(sp, st)
        for _ in range(4):
            M.run_once(sp, quiet=True, now=now, fetcher=broken)
        assert sent == ["MONITOR-DOWN"]
        for _ in range(3):                       # data back, but no full check is due
            M.run_once(sp, quiet=True, now=now, fetcher=ok)
        assert sent == ["MONITOR-DOWN", "MONITOR-OK"], sent    # recovery announced once, not every run
        assert json.load(open(sp))["fail_count"] == 0           # and the reset is saved to disk


def make_fetcher(now):
    daily_df = load_daily(SNAPSHOT)
    h1 = pd.read_csv(SNAPSHOT / "binance_1h.csv")
    h1["ts"] = pd.to_datetime(h1.time, format="%Y-%m-%d %H").dt.tz_localize("UTC")

    def fetcher(interval, limit, prefer=None):
        t = pd.Timestamp(now())
        if interval == "1d":
            d = daily_df.loc[: t.tz_localize(None).normalize() - pd.Timedelta(days=1)].tail(limit)
            return "replay", [(int(pd.Timestamp(i).tz_localize("UTC").timestamp()), r.close, r.close, r.close, r.close, 0.0)
                              for i, r in d.iterrows()]
        x = h1[h1.ts <= t - pd.Timedelta(hours=1)].tail(limit)   # completed candles only
        return "replay", [(int(r.ts.timestamp()), r.open, r.high, r.low, r.close, r.volume) for r in x.itertuples()]
    return fetcher


def test_end_to_end(monkeypatch):
    clock = {"t": dt.datetime(2026, 12, 3, 0, 0, tzinfo=dt.timezone.utc)}
    fetcher = make_fetcher(lambda: clock["t"])
    sent = []
    monkeypatch.setattr(M, "notify", lambda kind, prio, msg: sent.append((clock["t"].strftime("%m-%d %H:%M"), kind, msg)))
    with tempfile.TemporaryDirectory() as td:
        sp = os.path.join(td, "state.json")
        runs = full = 0
        while clock["t"] <= dt.datetime(2026, 12, 7, 18, 0, tzinfo=dt.timezone.utc):
            before = json.load(open(sp))["last_check"] if os.path.exists(sp) else None
            M.run_once(sp, quiet=True, now=clock["t"], fetcher=fetcher)
            after = json.load(open(sp))["last_check"]
            full += before != after
            runs += 1
            clock["t"] += dt.timedelta(minutes=15)
        st = json.load(open(sp))
    kinds = [k for _, k, _ in sent]
    for t, k, m in sent:
        print(f"  {t} {k:<16} {m[:110]}")
    print(f"  invocations {runs}, full checks {full}, final level {M.LEVEL_NAME[st['level']]}, "
          f"episode low {st['episode']['low']:,.0f}")
    assert kinds.count("CAPITULATION") == 1 and kinds.count("FLUSH") == 1 and kinds.count("REBOUND") == 1
    assert "CLOSE-CONFIRMED" in kinds and "BREAKDOWN" not in kinds


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-q", "-s"]))
