"""Laptop clock for the GitHub monitor: start a GitHub run when GitHub's own schedule is not firing regularly.

On 8 Dec 2026 GitHub's scheduler had not started a single run for this new repo in 5 hours, although runs started
by hand or by a push worked. Others report the same in 2026. So the Windows task "BTC monitor GitHub clock"
(python windows_task.py --clock) runs this every 15 minutes:

  * if GitHub's own schedule fires regularly (3+ scheduled runs in the last hour, the newest under 15 minutes old),
    its clock works: do nothing;
  * otherwise start one run of the workflow, exactly like pressing "Run workflow" on the Actions tab.

A stray scheduled run does not count. On 9 Dec GitHub made one at 04:09 and one at 18:02 UTC; the clock used to
stand back for 25 minutes after each of them, which left gaps of 36 and 28 minutes.

The laptop never checks prices itself. Every check, alert and the saved state stay on GitHub, so there are no
double alerts even when both clocks fire. It only runs while the PC is on and you are logged in. It needs GitHub
CLI signed in on this PC (`gh auth login`). Log: state/github_clock.log.

  python github_clock.py             one tick (what the Windows task runs)
  python github_clock.py --dry-run   say what it would do, start nothing
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
GH = r"D:\claude\tools\gh\bin\gh.exe" if os.path.exists(r"D:\claude\tools\gh\bin\gh.exe") else "gh"
REPO = "aris93/BTC_alert"
WORKFLOW = "btc-monitor.yml"
REGULAR_RUNS = 3                                         # GitHub's clock works: this many scheduled runs in an hour,
FRESH_MIN = 15                                           # the newest one younger than one tick
HOUR = dt.timedelta(minutes=60)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)   # pythonw has no console: keep gh from opening one


def gh(*args: str) -> str:
    r = subprocess.run([GH, *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=60, creationflags=NO_WINDOW)
    if r.returncode:
        msg = (r.stderr or r.stdout).strip()
        raise RuntimeError(msg.splitlines()[-1] if msg else f"gh exited with {r.returncode}")
    return r.stdout


def scheduled_runs() -> list[dt.datetime]:
    """Start times of GitHub's newest scheduled runs of the workflow, newest first."""
    runs = json.loads(gh("api", f"repos/{REPO}/actions/workflows/{WORKFLOW}/runs?event=schedule&per_page=5"))
    return [dt.datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")) for r in runs.get("workflow_runs") or []]


def should_start(runs: list[dt.datetime], now: dt.datetime) -> bool:
    """False only while GitHub's own schedule fires regularly. runs: scheduled run start times, newest first."""
    recent = [t for t in runs if now - t <= HOUR]
    return len(recent) < REGULAR_RUNS or now - recent[0] >= dt.timedelta(minutes=FRESH_MIN)


def tick(dry_run: bool = False, now: dt.datetime | None = None) -> str:
    now = now or dt.datetime.now(dt.timezone.utc)
    runs = scheduled_runs()
    n = sum(now - t <= HOUR for t in runs)
    if not should_start(runs, now):
        return f"GitHub's own schedule works ({n} runs in the last hour, last {runs[0]:%H:%M} UTC): nothing to do"
    if not runs:
        why = "GitHub has never started a scheduled run"
    elif n == 0:
        why = f"no scheduled run since {runs[0]:%Y-%m-%d %H:%M} UTC"
    else:
        why = f"GitHub's own schedule is irregular ({n} run{'s' if n != 1 else ''} in the last hour, last {runs[0]:%H:%M} UTC)"
    if dry_run:
        return f"{why}: would start a run (dry run)"
    gh("workflow", "run", WORKFLOW, "-R", REPO)
    return f"{why}: started a run"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="say what it would do, start nothing")
    ap.add_argument("--log", metavar="FILE", help="append the output to FILE (one old copy kept past ~1 MB)")
    a = ap.parse_args()
    if a.log:
        from monitor import _log_to
        _log_to(a.log)
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        print(f"{stamp} {tick(a.dry_run)}", flush=True)
    except Exception as e:  # noqa: BLE001 -- log it; the next tick tries again
        print(f"{stamp} error: {e}", flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
