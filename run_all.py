"""Run the whole pipeline end to end and print the headline numbers.

  python run_all.py              fetch fresh candles, tests, the live monitor's replay (Dec 2026 crash, Aug-Sep 2026
                                 breakouts), the capitulation research (fresh data + the chat's snapshot) with its
                                 monitor replays, intraday backtest and optimize, and one live monitor check (dry run)
  python run_all.py --offline    use data/ as it is: no fetch, no live check
  python run_all.py --skip-tests

Each step's output goes to out/logs/<step>.log. The live check runs on a copy of state/monitor_state.json
(out/logs/dryrun_state.json) and sends nothing, so it never uses up an alert the deployed monitor should send.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "out"
LOGS = OUT / "logs"
PY = sys.executable
DRY_STATE = LOGS / "dryrun_state.json"


def plan(a) -> list:
    s = []
    if not a.offline:
        s.append(("fetch", "fetch fresh candles", [PY, "fetch_data.py"]))
    if not a.skip_tests:
        s.append(("tests", "test suite", [PY, "-m", "pytest", "tests", "-q", "-p", "no:cacheprovider"]))
    s += [("replay", "live monitor replay, crash + breakouts", [PY, "replay.py"]),
          ("research", "capitulation research, fresh data", [PY, "research.py"]),
          ("research_snapshot", "capitulation research, chat snapshot", [PY, "research.py", "--snapshot"]),
          ("replay_snapshot", "capitulation replay, Dec 2026 snapshot",
           [PY, "replay_capitulation.py", "--snapshot", "--quiet"]),
          ("replay_recent", "capitulation replay, 15 Nov to now", [PY, "replay_capitulation.py", "--quiet"]),
          ("intraday_backtest", "capitulation monitor, every hour since 2017", [PY, "intraday_backtest.py"]),
          ("optimize", "robustness, purged walk-forward", [PY, "optimize.py"])]
    if not a.offline:
        s.append(("monitor_dry_run", "one live check, dry run",
                  [PY, "monitor.py", "--dry-run", "--force", "--state", str(DRY_STATE)]))
    return s


def _load(path: Path):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def _kn(r: dict) -> str:
    return f"{r['k']}/{r['n']}"


def headline() -> list:
    out = []
    R = _load(OUT / "replay_v2_alerts.json")
    if R:
        fmt = lambda xs: ", ".join(f"{k} {t[:16]}" for t, k, _ in xs)  # noqa: E731
        out.append(f"live monitor replay: {fmt(R['crash'])}; {fmt(R['breakout'])}")
    S = _load(OUT / "summary.json")
    if S:
        b, wf = S["ruleB"], S["walk_forward"]
        out.append(f"research {S['data']['start']} to {S['data']['end']}: capitulation rule ({b['label']}) "
                   f"{_kn(b['t15'])} in-sample (+15% before -15%, 60d); walk-forward out of sample "
                   f"{_kn(wf['t15']['oos'])} at +-15%, {_kn(wf['t10']['oos'])} at +-10%")
    intra = _load(OUT / "intraday_summary.json")
    if intra:
        v, c = intra["v2"], intra["chat"]
        n_ep = len(v["daily_close_episodes_in_period"])
        cap15 = v["capitulation_out15"]
        out.append(f"capitulation monitor replayed hourly since 2017: v2 caught "
                   f"{n_ep - len(v['daily_close_episodes_without_alert'])}"
                   f"/{n_ep} daily-close capitulations ({v['alerts'].get('CAPITULATION', 0)} alerts), chat version "
                   f"{n_ep - len(c['daily_close_episodes_without_alert'])}/{n_ep}; entering at the confirmed close: "
                   f"{_kn(cap15['confirmed_entry_at_close_daily_barrier'])} on daily closes, "
                   f"{_kn(cap15['confirmed_entry_at_close'])} on hourly closes (+-15%)")
    O = _load(OUT / "optimize_summary.json")
    if O:
        r = O["robustness"]["t15"]
        oos = ", ".join(f"{m} {_kn(x)}" for m, x in O["walk_forward"]["t15"].items())
        out.append(f"optimize: neighbours of the deployed rule score {r['neighbours']['p_min']:.0%}-"
                   f"{r['neighbours']['p_max']:.0%} in-sample; out of sample (+-15%): {oos}")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--offline", action="store_true", help="no network: skip the fetch and the live check")
    ap.add_argument("--skip-tests", action="store_true")
    a = ap.parse_args()
    LOGS.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    results, t_all = [], time.perf_counter()
    for key, title, cmd in plan(a):
        e = env
        if key == "monitor_dry_run":
            seed = ROOT / "state" / "monitor_state.json"
            if seed.exists():
                shutil.copyfile(seed, DRY_STATE)
            e = {k: v for k, v in env.items() if k not in ("NTFY_TOPIC", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
                                                            "SMTP_USER", "SMTP_PASSWORD")}
        print(f"-> {title} ...", flush=True)
        log, t = LOGS / f"{key}.log", time.perf_counter()
        with open(log, "w", encoding="utf-8") as fh:
            rc = subprocess.run(cmd, cwd=ROOT, stdout=fh, stderr=subprocess.STDOUT, env=e).returncode
        dt = time.perf_counter() - t
        results.append((title, rc, dt))
        print(f"   {'ok' if rc == 0 else 'FAILED (exit %d)' % rc}  {dt:.1f}s  log: {log.relative_to(ROOT)}", flush=True)
        if rc != 0:
            print("   " + "\n   ".join(log.read_text(encoding="utf-8").splitlines()[-25:]))
        elif key in ("tests", "monitor_dry_run"):
            print("   " + "\n   ".join(log.read_text(encoding="utf-8").strip().splitlines()[-6:]))
    print(f"\n{'step':<36} {'status':<8} {'seconds':>7}")
    for title, rc, dt in results:
        print(f"{title:<36} {'ok' if rc == 0 else 'FAILED':<8} {dt:>7.1f}")
    print(f"{'total':<36} {'':<8} {time.perf_counter() - t_all:>7.1f}\n")
    for line in headline():
        print("* " + line)
    return 0 if all(rc == 0 for _, rc, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
