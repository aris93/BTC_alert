"""Live monitor (monitor.py) tests, no network: source parsers, stale-source fallback, failure counting, the
crash -> rebound replay (Dec 2026) and the breakout replay (Dec 2025 - Dec 2026) with state on disk between
15-minute runs, word-for-word regression against the chat's replay, REBOUND-FAILED, BREAKOUT-FAILED, the
tripwire, state migration and the GitHub workflow's settings.

Run: python -m pytest tests -q
"""
import contextlib
import datetime as dt
import io
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import monitor as M  # noqa: E402
import replay as R  # noqa: E402

UTC = dt.timezone.utc
EXP = ROOT / "tests" / "expected"


def _replay(start, end, step_min=15):
    with tempfile.TemporaryDirectory() as td, contextlib.redirect_stdout(io.StringIO()):
        return R.run(start, end, f"{td}/s.json", step_min)


def _hourly(now, closes):
    """1h candles ending with the one in progress at `now` (its open = now's hour)."""
    h0 = int(now.timestamp()) // 3600 * 3600
    return [(h0 - 3600 * (len(closes) - 1 - i), c, c, c, c, 0.0, 0.0) for i, c in enumerate(closes)]


def test_parsers(monkeypatch):
    monkeypatch.setattr(M, "_get", lambda url, timeout=20: {"error": [], "result": {"XXBTZUSD": [
        [1796428800, "45500.0", "45938.0", "40833.0", "43079.0", "43000.0", "10.0", 9]], "last": 1}})
    assert M._kraken("BTC", "1d", 5)[0] == (1796428800, 45500.0, 45938.0, 40833.0, 43079.0, 10.0, 430000.0)
    monkeypatch.setattr(M, "_get", lambda url, timeout=20: [[1796515200, 42939.0, 47314.0, 43078.0, 46429.0, 2.0],
                                                           [1796428800, 40833.0, 45938.0, 45500.0, 43079.0, 1.0]])
    assert M._coinbase("SOL", "1d", 5)[0] == (1796428800, 45500.0, 45938.0, 40833.0, 43079.0, 1.0, 43079.0)
    monkeypatch.setattr(M, "_get", lambda url, timeout=20: {"data": {"pair": "BTC/USD", "ohlc": [
        {"timestamp": "1796428800", "open": "45500", "high": "45938", "low": "40833", "close": "43079",
         "volume": "2"}]}})
    assert M._bitstamp("BTC", "1d", 5)[0] == (1796428800, 45500.0, 45938.0, 40833.0, 43079.0, 2.0, 86158.0)
    monkeypatch.setattr(M, "_get", lambda url, timeout=20: [[1796428800000, "45500.0", "45938.0", "40833.0",
                                                            "43079.0", "130652.1", 1796515199999, "5697921978.4",
                                                            1, "0", "0", "0"]])
    assert M._binance("api.binance.com", "BTC", "1d", 5)[0] == (1796428800, 45500.0, 45938.0, 40833.0, 43079.0,
                                                                130652.1, 5697921978.4)


def test_source_urls(monkeypatch):
    urls = []
    monkeypatch.setattr(M, "_get", lambda url, timeout=20: urls.append(url) or {"error": [], "result": {"X": []}})
    M._kraken("DOGE", "1h", 72)
    M._kraken("BTC", "1d", 400)
    assert urls == ["https://api.kraken.com/0/public/OHLC?pair=XDGUSD&interval=60",
                    "https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval=1440"]


def test_stale_source_is_skipped(monkeypatch):
    now = int(time.time())
    stale = [(now - 6 * 3600 - 3600 * i, 1, 1, 1, 1, 1, 1) for i in range(100)][::-1]   # newest candle 6h old
    fresh = [(now - 1800 - 3600 * i, 2, 2, 2, 2, 2, 2) for i in range(100)][::-1]
    monkeypatch.setattr(M, "SOURCES", [("old", lambda a, iv, n: stale), ("new", lambda a, iv, n: fresh)])
    name, rows = M.fetch("ETH", "1h", 72)
    assert name == "new" and rows[-1][4] == 2


def test_failure_counter_persists_and_recovers_once(monkeypatch, tmp_path):
    sent = []
    monkeypatch.setattr(M, "notify", lambda kind, prio, msg: sent.append(kind))
    now = dt.datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    hourly = _hourly(now, [100.0] * 72)

    def broken(asset, interval, limit, prefer=None):
        raise RuntimeError("no route")

    def ok(asset, interval, limit, prefer=None):
        return "test", hourly

    sp = str(tmp_path / "s.json")
    st = M.new_state()
    st.update(next_check="2026-12-08T00:00:00Z", last_price=100.0, last_check="2026-12-07T11:00:00Z",
              day="2026-12-07")
    M.save_state(sp, st)
    with contextlib.redirect_stderr(io.StringIO()):
        for _ in range(4):
            M.run_once(sp, quiet=True, now=now, fetcher=broken)
    assert sent == ["MONITOR-DOWN"]
    for _ in range(3):                       # data back, but no full check is due
        M.run_once(sp, quiet=True, now=now, fetcher=ok)
    assert sent == ["MONITOR-DOWN", "MONITOR-OK"], sent    # recovery announced once, not every run
    assert json.load(open(sp))["fail_count"] == 0           # and the reset is saved to disk


def test_monitor_down_when_nothing_answers(monkeypatch, tmp_path):
    calls = []

    def bad(*a, **k):
        raise RuntimeError("blocked")
    monkeypatch.setattr(M, "notify", lambda kind, prio, msg: calls.append(kind))
    with contextlib.redirect_stderr(io.StringIO()):
        for _ in range(6):
            M.run_once(str(tmp_path / "s.json"), quiet=True, fetcher=bad)
    assert calls == ["MONITOR-DOWN"]


def test_crash_rebound_replay():
    sent = _replay(dt.datetime(2026, 12, 3, 0, 15, tzinfo=UTC), dt.datetime(2026, 12, 8, 12, 0, tzinfo=UTC))
    assert [k for _, k, _ in sent] == ["CRASH-SETUP", "REBOUND-BUY"]
    assert sent[0][0] == "2026-12-04 23:00 UTC" and "$46,019" in sent[0][2]
    assert sent[1][0] == "2026-12-05 18:00 UTC" and "$44,411" in sent[1][2]   # = research_alts.js confirm bar 17:00


def test_breakout_replay():
    sent = _replay(dt.datetime(2025, 12, 20, tzinfo=UTC), dt.datetime(2026, 12, 8, tzinfo=UTC), 360)
    bo = [(t, k) for t, k, _ in sent if k.startswith("BREAKOUT")]
    assert bo == [("2026-08-20 00:00 UTC", "BREAKOUT"), ("2026-09-22 00:00 UTC", "BREAKOUT")], bo


def test_same_alerts_as_the_chat_version():
    """monitor.py = the chat's monitor v2 rules + this project's alert delivery. Its replay sends the chat's alerts
    word for word (tests/expected/replay_v2_alerts.json is the chat's out/replay_v2_alerts.json) and ends in the
    chat's seeded state (tests/expected/seed_state_v2.json)."""
    with tempfile.TemporaryDirectory() as td, contextlib.redirect_stdout(io.StringIO()):
        bo = R.run(dt.datetime(2026, 8, 15, tzinfo=UTC), dt.datetime(2026, 9, 30, tzinfo=UTC), f"{td}/bo.json", 360)
        cr = R.run(dt.datetime(2026, 12, 3, 0, 15, tzinfo=UTC), dt.datetime(2026, 12, 8, 12, 0, tzinfo=UTC),
                   f"{td}/cr.json")
        st = json.load(open(f"{td}/cr.json"))
    assert json.loads(json.dumps({"breakout": bo, "crash": cr})) == json.loads((EXP / "replay_v2_alerts.json").read_text())
    assert st == json.loads((EXP / "seed_state_v2.json").read_text())


def _flat_daily(now, close=50_000.0, days=400):
    """Completed daily candles up to yesterday plus today's, all at `close`."""
    d0 = int(dt.datetime.combine(now.date(), dt.time(), UTC).timestamp()) - 86400 * days
    return [(d0 + 86400 * k, close, close, close, close, 1.0, 1e9) for k in range(days + 1)]


def test_rebound_failed_fires_once():
    s = json.loads((EXP / "seed_state_v2.json").read_text())          # BUY sent 5 Dec, post-crash low $41,328
    now = dt.datetime(2026, 12, 9, 10, 5, tzinfo=UTC)
    hourly = _hourly(now, [45_000.0] * 70 + [41_000.0, 41_100.0])    # last completed 1h close below the low
    s, alerts, _, _ = M.evaluate(_flat_daily(now), hourly, s, now)
    assert [k for k, _, _ in alerts] == ["REBOUND-FAILED"]
    assert "$41,000" in alerts[0][2] and "$41,328" in alerts[0][2] and s["episode"]["phase"] == "failed"
    s, alerts, _, _ = M.evaluate(_flat_daily(now), hourly, s, now + dt.timedelta(minutes=15))
    assert alerts == []


def test_breakout_then_breakout_failed():
    base = dt.datetime(2026, 1, 1, tzinfo=UTC)
    closes = [80 + 0.05 * k for k in range(280)] + [100.0] * 21 + [104.0, 99.0]   # flat 21 days, +4% on volume
    qv = [1e9] * 301 + [3e9, 1e9]
    daily = [(int((base + dt.timedelta(days=k)).timestamp()), c, c, c, c, 0.0, q)
             for k, (c, q) in enumerate(zip(closes, qv))]
    s, kinds = M.new_state(), []
    for day in (302, 303):          # first run after the breakout candle closed, then after the next one
        now = base + dt.timedelta(days=day, minutes=5)
        done = [r for r in daily if r[0] + 86400 <= int(now.timestamp())]
        s, alerts, _, _ = M.evaluate(done, _hourly(now, [closes[day - 1]] * 72), s, now)
        kinds += [k for k, _, _ in alerts]
    assert kinds == ["BREAKOUT", "BREAKOUT-FAILED"]


def test_tripwire_and_new_day():
    s = {"last_price": 100.0, "eff_level": 0, "day": "2026-12-08"}
    t = dt.datetime(2026, 12, 8, 15, tzinfo=UTC)
    assert not M.tripwire_due(s, 97.0, t) and M.tripwire_due(s, 95.9, t)            # -4% when CALM
    assert M.tripwire_due(s, 100.0, dt.datetime(2026, 12, 9, 0, 5, tzinfo=UTC))    # first run of a UTC day


def test_a_run_a_few_seconds_early_still_checks(tmp_path):
    """Runs come every 15 min and start a few seconds early or late. Before this fix a run 1-10 s before next_check
    skipped the check, so on 9 Dec 2026 a third of the checks came one run (15 min) late."""
    due = dt.datetime(2026, 12, 9, 20, 30, 19, tzinfo=UTC)
    for early, checked in ((dt.timedelta(seconds=5), True), (dt.timedelta(minutes=4), True),
                           (dt.timedelta(minutes=15), False)):         # the run between two 30-min checks
        now = due - early
        daily, hourly = _flat_daily(now), _hourly(now, [50_000.0] * 72)
        sp = str(tmp_path / "s.json")
        st = M.new_state()
        st.update(next_check=M._iso(due), last_check="2026-12-09T20:00:19Z", last_price=50_000.0,
                  day=str(now.date()), eff_level=3)
        M.save_state(sp, st)
        with contextlib.redirect_stdout(io.StringIO()):
            s = M.run_once(sp, quiet=True, now=now, alt_fetcher=lambda prefer=None: {},
                           fetcher=lambda a, iv, n, prefer=None: ("test", daily if iv == "1d" else hourly))
        assert (s["last_check"] == M._iso(now)) is checked, early


def test_capitulation_monitor_state_starts_fresh(tmp_path):
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"level": 2, "episode": {"signal_time": "2026-12-04T23:00:00Z"}, "flush": None,
                             "history": [{"end": "expired"}],
                             "outbox": [{"time": "2026-12-08T12:00:00Z", "kind": "X", "prio": 3, "msg": "m"}]}))
    s = M.load_state(str(p))
    assert s["episode"] is None and s["breakout"] is None and s["history"] == [{"end": "expired"}]
    assert len(s["outbox"]) == 1                                       # unsent alerts survive the switch


def test_status_shows_the_episode(capsys):
    M.print_status(str(EXP / "seed_state_v2.json"))
    out = capsys.readouterr().out
    assert "phase bought" in out and "REBOUND-FAILED if a 1h close < $41,328" in out


def test_workflow_passes_every_alert_setting():
    wf = (ROOT / ".github" / "workflows" / "btc-monitor.yml").read_text()
    for k in ("NTFY_TOPIC", "SMTP_USER", "SMTP_PASSWORD", "EMAIL_TO", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        assert f"{k}: ${{{{ secrets.{k} }}}}" in wf, k
    assert "python3 monitor.py --once" in wf and '"4,19,34,49 * * * *"' in wf
    assert "ref: main" in wf                       # a queued run must start from the previous run's saved state
    assert 'paths-ignore: ["state/**"]' in wf      # state commits must never start another run
