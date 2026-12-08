"""Regression: on the chat's frozen inputs, the local pipeline reproduces the chat's published outputs exactly
(research tables + summary, and the Dec 2026 capitulation-monitor replay), and the capitulation monitor v2
(monitor_capitulation.py) sends the same alerts. The current monitor's regression is in tests/test_monitor.py."""
import io
import json
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
EXP = ROOT / "tests" / "expected"


def _same_text(a: Path, b: Path) -> bool:
    return a.read_text().splitlines() == b.read_text().splitlines()


def test_research_snapshot(tmp_path):
    import research
    S = research.run(research.SNAPSHOT, tmp_path, engine="fast", chart=False, quiet=True)
    for name in ("summary.json", "dip_taxonomy.csv", "episodes_ruleA.csv", "episodes_ruleB.csv",
                 "rebound_confirmation_entries.csv", "walkforward_picks_t15.csv", "walkforward_oos_t15.csv",
                 "walkforward_picks_t10.csv", "walkforward_oos_t10.csv"):
        assert _same_text(tmp_path / name, EXP / name), name
    assert S["ruleB"]["t15"]["k"] == 13 and S["ruleB"]["t15"]["n"] == 16
    assert S["walk_forward"]["t15"]["oos"]["k"] == 5 and S["walk_forward"]["t15"]["oos"]["n"] == 8


def _snapshot_replay(mon=None):
    import replay_capitulation as replay
    from data_io import load_daily, SNAPSHOT
    return replay.run_replay(replay.snapshot_bars(), load_daily(SNAPSHOT)["close"], last_in_progress=True, mon=mon)


def _expected_log():
    return pd.read_csv(EXP / "replay_dec2026_log.csv", keep_default_na=False)


def test_replay_snapshot_chat_monitor():
    """The chat's monitor (frozen in legacy/monitor_chat.py) replays the Dec 2026 snapshot exactly:
    alert texts, check log and final episode state."""
    from legacy import load_chat_monitor
    lg, alerts, state = _snapshot_replay(load_chat_monitor())
    expected = json.loads((EXP / "replay_dec2026_alerts.json").read_text())
    assert json.loads(json.dumps(alerts, default=str)) == expected
    seed = json.loads((EXP / "seed_state.json").read_text())
    assert state["episode"] == seed["episode"] and state["flush"] == seed["flush"]
    got_log = pd.read_csv(io.StringIO(lg.drop(columns="ts").to_csv(index=False)), keep_default_na=False)
    pd.testing.assert_frame_equal(got_log, _expected_log())


def test_replay_snapshot_v2_same_alerts():
    """v2 changes how episodes end and re-trigger, not this crash: same alerts at the same times and prices,
    the same checks, and the breakdown level now measured from the confirmed 4 Dec close."""
    lg, alerts, state = _snapshot_replay()
    expected = json.loads((EXP / "replay_dec2026_alerts.json").read_text())

    def key(a):
        return a["time"], a["kind"], a["price"]
    assert [key(a) for a in alerts] == [key(a) for a in expected]
    exp_log = _expected_log()
    assert list(lg.time) == list(exp_log.time) and list(lg.cadence_min) == list(exp_log.cadence_min)
    ep = state["episode"]
    assert ep["confirmed"] and ep["signal_day"] == "2026-12-04" and ep["ref_price"] == 45500.0


def test_fast_engine_matches_original():
    """fastcalib.Engine.table == calib.grid_search on one training window (the slow path takes ~7 s)."""
    import calib
    import fastcalib
    from capdetect import daily_features
    from data_io import load_daily, SNAPSHOT
    df = load_daily(SNAPSHOT)
    f = daily_features(df.close, df.volume_usd)
    fo = calib.precompute(df.close, 0.15, 0.15, 60)
    pd.testing.assert_frame_equal(fastcalib.precompute(df.close, 0.15, 0.15, 60), fo)
    slow = calib.grid_search(f.loc["2012-01-01":"2019-12-31"], df.close, fo)
    fast = fastcalib.Engine(f, "2012-01-01").table(fo, "2019-12-31")
    pd.testing.assert_frame_equal(fast.drop(columns="rule").reset_index(drop=True),
                                  slow.drop(columns="rule").reset_index(drop=True))
    assert list(fast.index) == list(slow.index)
