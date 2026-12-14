"""Windows Task Scheduler tasks for this project (no admin rights needed), each every 15 minutes:

  * "BTC capitulation monitor": runs the monitor on this PC. A backup for the GitHub workflow: never run it
    together with GitHub (every alert would come twice, from two separate states). Removed on 14 Dec 2026;
    `python windows_task.py` reinstalls it.
  * "BTC monitor GitHub clock" (--clock): starts a GitHub run when GitHub's own schedule is not firing
    regularly (see github_clock.py). It checks nothing itself, so it is safe next to GitHub.

  python windows_task.py [--clock]             install or update the task, then run it once now
  python windows_task.py [--clock] --status    last and next run, and the end of the log
  python windows_task.py [--clock] --disable   pause the task (kept installed);  --enable  resumes it
  python windows_task.py [--clock] --remove    delete the task

A task runs pythonw.exe (no console window) as you, only while you are logged in (no stored password). A run
missed while the PC was asleep or off starts as soon as it is back; a task never wakes the PC.
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parent
NAME = "BTC capitulation monitor"
LOG = ROOT / "state" / "monitor.log"
CLOCK_NAME = "BTC monitor GitHub clock"
CLOCK_LOG = ROOT / "state" / "github_clock.log"


def task_xml(python_w: str, root: Path, user: str, minutes: int = 15, day: dt.date | None = None,
             clock: bool = False) -> str:
    """Task Scheduler XML: every `minutes` from midnight, indefinitely; on battery too; missed runs catch up."""
    day = day or dt.date.today()
    if clock:
        args = f'"{root / "github_clock.py"}" --log "{root / "state" / "github_clock.log"}"'
        desc = f"Starts the GitHub BTC monitor when GitHub's own schedule is not firing, every {minutes} minutes."
    else:
        args = f'"{root / "monitor.py"}" --once --log "{root / "state" / "monitor.log"}"'
        desc = f"Runs monitor.py --once every {minutes} minutes ({root})."
    desc += " Made by windows_task.py."
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>{escape(desc)}</Description>
  </RegistrationInfo>
  <Triggers>
    <TimeTrigger>
      <Repetition>
        <Interval>PT{minutes}M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
      <StartBoundary>{day:%Y-%m-%d}T00:00:00</StartBoundary>
      <Enabled>true</Enabled>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{escape(user)}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT10M</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(python_w)}</Command>
      <Arguments>{escape(args)}</Arguments>
      <WorkingDirectory>{escape(str(root))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _schtasks(*args: str, check: bool = True) -> str:
    r = subprocess.run(["schtasks", *args], capture_output=True, text=True, errors="replace")
    if check and r.returncode:
        sys.exit(f"schtasks {args[0]} failed: {(r.stderr or r.stdout).strip()}")
    return r.stdout


def install(minutes: int, clock: bool = False) -> None:
    name, log = (CLOCK_NAME, CLOCK_LOG) if clock else (NAME, LOG)
    pyw = Path(sys.executable).with_name("pythonw.exe")
    if not pyw.exists():
        sys.exit(f"pythonw.exe not found next to {sys.executable}")
    user = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ['USERNAME']}".lstrip("\\")
    xml = task_xml(str(pyw), ROOT, user, minutes, clock=clock)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "task.xml"
        path.write_text(xml, encoding="utf-16")
        _schtasks("/Create", "/TN", name, "/XML", str(path), "/F")
    _schtasks("/Run", "/TN", name)
    what = "github_clock.py" if clock else "monitor.py --once"
    print(f"installed '{name}': {pyw.name} {what} every {minutes} min while you are logged in "
          f"(started one run now). Log: {log}")


def status(clock: bool = False) -> None:
    name, log = (CLOCK_NAME, CLOCK_LOG) if clock else (NAME, LOG)
    out = _schtasks("/Query", "/TN", name, "/V", "/FO", "LIST", check=False)
    if not out.strip():
        print(f"'{name}' is not installed (python windows_task.py{' --clock' if clock else ''} installs it)")
        return
    keys = ("Status:", "Last Run Time:", "Last Result:", "Next Run Time:", "Repeat: Every:")
    for line in out.splitlines():
        if line.strip().startswith(keys):
            print(line.strip())
    if log.exists():
        print(f"--- last lines of {log}")
        print("\n".join(log.read_text(encoding="utf-8", errors="replace").splitlines()[-8:]))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--remove", action="store_true")
    ap.add_argument("--disable", action="store_true", help="pause the task, keep it installed")
    ap.add_argument("--enable", action="store_true", help="resume a paused task")
    ap.add_argument("--minutes", type=int, default=15, help="how often the task starts (default 15)")
    ap.add_argument("--clock", action="store_true", help="the GitHub clock task instead of the local monitor task")
    a = ap.parse_args()
    if os.name != "nt":
        sys.exit("windows_task.py is for Windows; elsewhere use cron or the GitHub workflow")
    name = CLOCK_NAME if a.clock else NAME
    if a.remove:
        _schtasks("/Delete", "/TN", name, "/F")
        print(f"removed '{name}'")
    elif a.disable or a.enable:
        _schtasks("/Change", "/TN", name, "/DISABLE" if a.disable else "/ENABLE")
        print(f"'{name}' {'paused' if a.disable else 'resumed'}")
    elif a.status:
        status(a.clock)
    else:
        install(a.minutes, a.clock)


if __name__ == "__main__":
    main()
